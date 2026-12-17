import itertools
import random
from datetime import date

import pymysql
import pytest
from sqlalchemy import select, update

from app.core.config import settings
from app.core.db import SessionLocal
from app.integrations.simat.escritura import connect_escritura
from app.models import Caso, Demanda, Respuesta, Seguimiento, SimatVinculo, SyncSimat
from app.models.base import Calidad, Origen
from app.models.sync import EstadoSync, SyncSimatEnvio
from app.services.simat_envio import enviar, enviar_pendientes, reintentar_errores
from app.services.sync_simat import _foto
from tests.test_asignacion import _caso

DB = "prevmujerch_test"
_bases = itertools.count(random.randint(1, 1000) * 1_000_000, 10_000)  # noqa: S311
_TABLAS_PK = (
    "principal",
    "demandapunto",
    "demandaseguimiento",
    "seguimiento",
    "conveniopunto",
    "convenioseguimiento",
)


@pytest.fixture
def simat(simat_db):
    """The SIMAT copy is recreated per test, so its ids restart: start them where no other test's
    SIGC links (unique per table and SIMAT id) can collide."""
    base = next(_bases)
    with simat_db.cursor() as cur:
        for tabla in _TABLAS_PK:
            cur.execute(f"ALTER TABLE `{tabla}` AUTO_INCREMENT = {base}")
    simat_db.commit()
    return simat_db


def _q(conn, sql, *args):
    conn.rollback()  # fresh snapshot: the writer committed on another connection
    with conn.cursor() as cur:
        cur.execute(sql, args)
        return cur.fetchall()


async def _fila(caso_id, operacion="crear"):
    async with SessionLocal() as s:
        foto = await _foto(s, await s.get(Caso, caso_id))
        fila = SyncSimat(objeto_tipo="caso", objeto_id=caso_id, operacion=operacion, payload=foto)
        s.add(fila)
        await s.commit()
        return fila.id


async def _enviar(fila_id, conexion=None):
    conexion = conexion or connect_escritura(DB)
    try:
        async with SessionLocal() as s:
            return await enviar(s, await s.get(SyncSimat, fila_id), conexion)
    finally:
        conexion.close()


async def _completo(institucion):
    """Demand with a reply, agreement with a commitment and its reply, a phased follow-up."""
    caso, demanda, compromiso = await _caso(institucion, codice_expediente="fx:NUR-9")
    async with SessionLocal() as s:
        s.add_all(
            [
                Seguimiento(
                    caso_id=caso.id, fecha=date(2026, 10, 2), situacion="Bloqueo",
                    fase="manifiesta", tendencia="crece", fuente="Prensa",
                    origen=Origen.manual,
                ),
                Respuesta(
                    demanda_id=demanda.id, fecha=date(2026, 10, 3), cite="CITE-1",
                    origen=Origen.manual,
                ),
                Respuesta(
                    compromiso_id=compromiso.id, fecha=date(2026, 10, 4), cite="CITE-2",
                    origen=Origen.manual,
                ),
            ]
        )  # fmt: skip
        await s.commit()
    return caso, demanda


async def _vinculos(caso_id):
    async with SessionLocal() as s:
        return list(await s.scalars(select(SimatVinculo).where(SimatVinculo.caso_id == caso_id)))


async def _envios(fila_id):
    async with SessionLocal() as s:
        return list(
            await s.scalars(select(SyncSimatEnvio).where(SyncSimatEnvio.sync_id == fila_id))
        )


async def _get(modelo, id_):
    async with SessionLocal() as s:
        return await s.get(modelo, id_)


def _contar(conn):
    return {
        t: _q(conn, f"SELECT COUNT(*) n FROM `{t}`")[0]["n"]  # noqa: S608
        for t in (*_TABLAS_PK, "demanda", "convenio")
    }


async def test_new_case_writes_three_records_and_children(institucion, simat):
    caso, demanda = await _completo(institucion)
    fila_id = await _fila(caso.id)
    assert await _enviar(fila_id) == "ok"

    p = {r["tipo"]: r for r in _q(simat, "SELECT * FROM principal")}
    assert set(p) == {"DEMANDA", "ACUERDO", "CONFLICTO"}
    for tipo, r in p.items():
        assert r["detallecda"] == caso.codigo and r["identificadorcda"].startswith(tipo[0])
        assert r["idusuario"] == settings.simat_usuario_id
    d, a, c = (p[t]["idprincipal"] for t in ("DEMANDA", "ACUERDO", "CONFLICTO"))
    (dem,) = _q(simat, "SELECT * FROM demanda")
    assert (dem["idprincipal"], dem["citehrfechadoc"]) == (d, "NUR-9")
    (punto,) = _q(simat, "SELECT * FROM demandapunto")
    assert punto["idprincipal"] == d
    (dseg,) = _q(simat, "SELECT * FROM demandaseguimiento")
    assert dseg["iddemandapto"] == punto["iddemandapunto"]
    (conv,) = _q(simat, "SELECT * FROM convenio")
    (cpunto,) = _q(simat, "SELECT * FROM conveniopunto")
    (cseg,) = _q(simat, "SELECT * FROM convenioseguimiento")
    assert conv["idprincipal"] == cpunto["idprincipal"] == a
    assert cseg["idconveniopunto"] == cpunto["idconveniopunto"]
    (seg,) = _q(simat, "SELECT * FROM seguimiento")
    assert (seg["idprincipal"], seg["fase"]) == (c, "Manifiesta")

    v = {(x.tabla, x.simat_tipo): x for x in await _vinculos(caso.id)}
    assert {v[("principal", t)].simat_id for t in ("DEMANDA", "ACUERDO", "CONFLICTO")} == {
        d,
        a,
        c,
    }
    assert v[("demandapunto", None)].objeto_id == demanda.id
    assert v[("demandapunto", None)].simat_id == punto["iddemandapunto"]
    assert all(x.origen == "sigc" for x in v.values())
    assert (await _get(Caso, caso.id)).simat_id == d
    fila = await _get(SyncSimat, fila_id)
    assert fila.estado == EstadoSync.enviado and fila.simat_id == d
    assert [e.resultado for e in await _envios(fila_id)] == ["ok"]

    antes = _contar(simat)
    assert await _enviar(await _fila(caso.id, "actualizar")) == "ok"
    assert _contar(simat) == antes  # a resend updates, never duplicates


class _Cursor:
    def __init__(self, cur, tabla, error):
        self.cur, self.tabla, self.error = cur, tabla, error

    def execute(self, sql, args=None):
        if f"INSERT INTO `{self.tabla}`" in sql:
            raise self.error
        return self.cur.execute(sql, args)

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.cur.close()

    def __getattr__(self, nombre):
        return getattr(self.cur, nombre)


class _Conexion:
    """A real connection that can fail inserts into one table and counts its commits."""

    def __init__(self, conn, falla=None, error=None):
        self.conn, self.falla, self.commits = conn, falla, 0
        self.error = error or pymysql.err.IntegrityError(1048, "Column cannot be null")

    def cursor(self):
        cur = self.conn.cursor()
        return _Cursor(cur, self.falla, self.error) if self.falla else cur

    def commit(self):
        self.conn.commit()
        self.commits += 1

    def __getattr__(self, nombre):
        return getattr(self.conn, nombre)


async def test_failure_mid_case_writes_nothing(institucion, simat):
    caso, _ = await _completo(institucion)
    fila_id = await _fila(caso.id)
    assert await _enviar(fila_id, _Conexion(connect_escritura(DB), "demandapunto")) == "error"
    assert all(n == 0 for n in _contar(simat).values())
    assert [x.simat_id for x in await _vinculos(caso.id) if x.simat_id] == []
    fila = await _get(SyncSimat, fila_id)
    assert fila.estado == EstadoSync.error and "Column cannot be null" in str(
        fila.ultima_respuesta["error"]
    )
    assert [e.resultado for e in await _envios(fila_id)] == ["error"]
    assert (await _get(Caso, caso.id)).simat_id is None


async def test_retry_after_lost_mapping_does_not_duplicate(institucion, simat):
    caso, _ = await _completo(institucion)
    fila_id = await _fila(caso.id)
    conexion = _Conexion(connect_escritura(DB))
    try:
        async with SessionLocal() as s:
            commit = s.commit

            async def caida():
                if conexion.commits:  # the SIMAT already committed: lose the SIGC side
                    raise RuntimeError("SIGC caído tras escribir en el SIMAT")
                await commit()

            s.commit = caida
            with pytest.raises(RuntimeError):
                await enviar(s, await s.get(SyncSimat, fila_id), conexion)
    finally:
        conexion.close()
    escrito = _contar(simat)
    assert escrito["principal"] == 3
    assert [x.simat_id for x in await _vinculos(caso.id) if x.simat_id] == []

    assert await _enviar(fila_id) == "ok"
    assert _contar(simat) == escrito  # children recovered too, not inserted again
    tipos = [r["tipo"] for r in _q(simat, "SELECT tipo FROM principal")]
    assert sorted(tipos) == ["ACUERDO", "CONFLICTO", "DEMANDA"]
    vinc = await _vinculos(caso.id)
    assert len(vinc) == 3 + 5 and all(x.simat_id for x in vinc)


async def _migrado(institucion, simat, estado="atendida", tipo="DEMANDA"):
    """A migrated case: SIMAT record p with point q and one follow-up, linked in the SIGC."""
    with simat.cursor() as cur:
        cur.execute(
            "INSERT INTO principal (tipo, fecha, Actor, descripcion, activo, idusuario,"
            " alarmstate, porquealarm, identificadorcda, detallecda)"
            " VALUES ('DEMANDA', '2025-01-01', 'Original', 'Hecho a mano', 'activo', 3,"
            " '', '', 'D2025111', 'SIMAT')"
        )
        p = cur.lastrowid
        cur.execute(
            "INSERT INTO demandapunto (idprincipal, puntonro, descripcionpto, resultadopto,"
            " fechaplazo, responsabledemandante, responsabledemandado)"
            " VALUES (%s, '1', 'Punto original', '', '2025-02-01', '', '')",
            (p,),
        )
        q = cur.lastrowid
        cur.execute(
            "INSERT INTO demandaseguimiento (iddemandapto, fechasegdem, estado, seguimiento,"
            " observaciones) VALUES (%s, '2025-01-05', 'EN PROCESO', 'x', '')",
            (q,),
        )
    simat.commit()
    # Migrated DEMANDA case whose agreement was born in the SIGC afterwards.
    caso, demanda, _ = await _caso(institucion)
    async with SessionLocal() as s:
        await s.execute(
            update(Caso)
            .where(Caso.id == caso.id)
            .values(origen=Origen.simat, calidad=Calidad.validado, simat_id=p, estado="cerrado")
        )
        await s.execute(
            update(Demanda)
            .where(Demanda.id == demanda.id)
            .values(origen=Origen.simat, simat_punto_id=q, estado=estado)
        )
        s.add_all(
            [
                SimatVinculo(
                    caso_id=caso.id, objeto_tipo="caso", objeto_id=caso.id, tabla="principal",
                    simat_tipo=tipo, simat_id=p, origen="simat",
                ),
                SimatVinculo(
                    caso_id=caso.id, objeto_tipo="demanda", objeto_id=demanda.id,
                    tabla="demandapunto", simat_id=q, origen="simat",
                ),
            ]
        )  # fmt: skip
        await s.commit()
    return caso, demanda, p


async def test_migrated_case_gets_only_new_agreement_record(institucion, simat):
    caso, _, p = await _migrado(institucion, simat)
    for _ in range(2):  # the second send changes nothing
        assert await _enviar(await _fila(caso.id, "actualizar")) == "ok"
        principales = {r["idprincipal"]: r for r in _q(simat, "SELECT * FROM principal")}
        assert len(principales) == 2
        orig = principales.pop(p)
        assert (orig["Actor"], orig["descripcion"], orig["idusuario"]) == (
            "Original",
            "Hecho a mano",
            3,
        )
        assert orig["activo"] == "atendido"
        (nuevo,) = principales.values()
        assert nuevo["tipo"] == "ACUERDO"
        (punto,) = _q(simat, "SELECT * FROM demandapunto")
        assert punto["descripcionpto"] == "Punto original"
        segs = _q(simat, "SELECT * FROM demandaseguimiento ORDER BY iddemandaseguimiento")
        assert [x["estado"] for x in segs] == ["EN PROCESO", "CONCLUIDO"]
        assert (segs[1]["fuente"], segs[1]["seguimiento"]) == (
            "SIGC",
            "Estado actualizado por el SIGC",
        )
        assert _q(simat, "SELECT * FROM demanda") == ()  # the migrated record is not touched
        assert [r["idprincipal"] for r in _q(simat, "SELECT * FROM convenio")] == [
            nuevo["idprincipal"]
        ]
    assert (await _get(Caso, caso.id)).simat_id == p


async def test_simat_down_keeps_pending_and_counts_attempt(institucion, simat, monkeypatch):
    monkeypatch.setattr(settings, "simat_envio_activo", True)
    monkeypatch.setattr(settings, "simat_envio_desde", date(2020, 1, 1))
    caso, _ = await _completo(institucion)
    fila_id = await _fila(caso.id)

    def caido(database=None):
        raise pymysql.err.OperationalError(2003, "Can't connect to MySQL server")

    async with SessionLocal() as s:
        cuenta = await enviar_pendientes(s, conexion_factory=caido, limite=100_000)
    assert cuenta["reintento"] >= 1
    fila = await _get(SyncSimat, fila_id)
    assert (fila.estado, fila.intentos) == (EstadoSync.pendiente, 1)
    assert [e.resultado for e in await _envios(fila_id)] == ["reintento"]
    async with SessionLocal() as s:  # backoff: not due again yet
        await enviar_pendientes(s, conexion_factory=caido, limite=100_000)
    assert (await _get(SyncSimat, fila_id)).intentos == 1
    assert _contar(simat)["principal"] == 0


async def test_switch_off_sends_nothing(institucion, simat, monkeypatch):
    monkeypatch.setattr(settings, "simat_envio_activo", False)
    caso, _ = await _completo(institucion)
    fila_id = await _fila(caso.id)

    def nunca(database=None):
        raise AssertionError("no debe conectarse")

    async with SessionLocal() as s:
        assert await enviar_pendientes(s, conexion_factory=nunca) == {"apagado": 1}
    assert (await _get(SyncSimat, fila_id)).estado == EstadoSync.pendiente
    assert await _envios(fila_id) == []
    assert _contar(simat)["principal"] == 0


async def test_switched_on_without_a_cut_off_sends_nothing(institucion, simat, monkeypatch):
    """B5-20: rows queued before the fix (demo data) must not leave the day it is switched on."""
    monkeypatch.setattr(settings, "simat_envio_activo", True)
    monkeypatch.setattr(settings, "simat_envio_desde", None)
    caso, _ = await _completo(institucion)
    fila_id = await _fila(caso.id)

    def nunca(database=None):
        raise AssertionError("no debe conectarse")

    async with SessionLocal() as s:
        assert await enviar_pendientes(s, conexion_factory=nunca) == {"sin_corte": 1}
    assert (await _get(SyncSimat, fila_id)).estado == EstadoSync.pendiente


async def test_a_pending_row_of_a_case_before_the_cut_off_is_not_sent(
    institucion, simat, monkeypatch
):
    """B5-20: the cut-off also holds for what was already in the queue."""
    monkeypatch.setattr(settings, "simat_envio_activo", True)
    monkeypatch.setattr(settings, "simat_envio_desde", date(2999, 1, 1))
    caso, _ = await _completo(institucion)
    fila_id = await _fila(caso.id)
    async with SessionLocal() as s:
        await enviar_pendientes(s, conexion_factory=lambda: connect_escritura(DB), limite=100_000)
    fila = await _get(SyncSimat, fila_id)
    assert (fila.estado, fila.intentos) == (EstadoSync.pendiente, 0)
    assert await _envios(fila_id) == []


async def test_update_does_not_touch_idusuario(institucion, simat, monkeypatch):
    monkeypatch.setattr(settings, "simat_usuario_id", 11)
    caso, _ = await _completo(institucion)
    assert await _enviar(await _fila(caso.id)) == "ok"
    monkeypatch.setattr(settings, "simat_usuario_id", 22)
    async with SessionLocal() as s:
        await s.execute(update(Caso).where(Caso.id == caso.id).values(titulo="Nuevo título"))
        await s.commit()
    assert await _enviar(await _fila(caso.id, "actualizar")) == "ok"
    filas = _q(simat, "SELECT * FROM principal")
    assert len(filas) == 3 and {r["idusuario"] for r in filas} == {11}
    assert all("Nuevo título" in r["descripcion"] for r in filas)
    assert [r["idusuario"] for r in _q(simat, "SELECT idusuario FROM seguimiento")] == [11]


async def test_reintentar_errores_requeues_latest_error_only(institucion):
    caso, _ = await _completo(institucion)
    vieja, nueva = await _fila(caso.id), await _fila(caso.id)
    async with SessionLocal() as s:
        await s.execute(
            update(SyncSimat)
            .where(SyncSimat.id.in_([vieja, nueva]))
            .values(estado=EstadoSync.error, intentos=4)
        )
        await s.commit()
    async with SessionLocal() as s:
        assert await reintentar_errores(s) >= 1
    assert (await _get(SyncSimat, vieja)).estado == EstadoSync.error  # superseded
    fila = await _get(SyncSimat, nueva)
    assert (fila.estado, fila.intentos) == (EstadoSync.pendiente, 0)


async def test_case_migrated_after_seeding_is_linked_not_duplicated(
    institucion, simat, monkeypatch
):
    from app.models import StagingSimatCaso

    monkeypatch.setattr(settings, "simat_envio_activo", True)
    monkeypatch.setattr(settings, "simat_envio_desde", date(2020, 1, 1))
    with simat.cursor() as cur:
        cur.execute(
            "INSERT INTO principal (tipo, fecha, descripcion, alarmstate, porquealarm,"
            " detallecda) VALUES ('DEMANDA', '2025-01-01', 'Hecho a mano', '', '', 'SIMAT')"
        )
        p = cur.lastrowid
    simat.commit()
    caso, demanda, _ = await _caso(institucion)
    async with SessionLocal() as s:  # loaded by carga_simat after migration 0042: no link yet
        await s.execute(
            update(Caso).where(Caso.id == caso.id).values(origen=Origen.simat, simat_id=p)
        )
        await s.execute(update(Demanda).where(Demanda.id == demanda.id).values(origen="simat"))
        s.add(
            StagingSimatCaso(
                archivo="t", id_fuente=str(p), hash_registro="x",
                payload={"id": str(p), "tipo": "Demanda"},
            )
        )  # fmt: skip
        await s.commit()
    fila_id = await _fila(caso.id, "actualizar")
    async with SessionLocal() as s:
        await enviar_pendientes(s, conexion_factory=lambda: connect_escritura(DB), limite=100_000)
    assert (await _get(SyncSimat, fila_id)).estado == EstadoSync.enviado
    tipos = _q(simat, "SELECT tipo FROM principal WHERE idprincipal = %s OR detallecda = %s",
               p, caso.codigo)  # fmt: skip
    assert sorted(r["tipo"] for r in tipos) == ["ACUERDO", "DEMANDA"]


@pytest.mark.parametrize(
    ("errno", "resultado"),
    [
        (1364, "error"),
        (1292, "error"),
        (1054, "error"),
        (2013, "reintento"),
        (1205, "reintento"),
        (4025, "error"),
        (1053, "reintento"),
    ],
)
async def test_server_errno_decides_retry_or_error(institucion, simat, errno, resultado):
    caso, _ = await _completo(institucion)
    fila_id = await _fila(caso.id)
    falla = pymysql.err.OperationalError(errno, "fallo")
    conexion = _Conexion(connect_escritura(DB), "demandapunto", falla)
    assert await _enviar(fila_id, conexion) == resultado
    assert all(n == 0 for n in _contar(simat).values())
    fila = await _get(SyncSimat, fila_id)
    esperado = EstadoSync.error if resultado == "error" else EstadoSync.pendiente
    assert (fila.estado, fila.intentos) == (esperado, 1)


async def _perder_commit_sigc(fila_id):
    """Send, let the SIMAT commit, then fail the SIGC commit that saves the links."""
    conexion = _Conexion(connect_escritura(DB))
    try:
        async with SessionLocal() as s:
            commit = s.commit

            async def caida():
                if conexion.commits:
                    raise RuntimeError("SIGC caído tras escribir en el SIMAT")
                await commit()

            s.commit = caida
            with pytest.raises(RuntimeError):
                await enviar(s, await s.get(SyncSimat, fila_id), conexion)
    finally:
        conexion.close()


async def test_lost_commit_under_linked_parent_does_not_duplicate_children(institucion, simat):
    caso, demanda, _ = await _migrado(institucion, simat, estado="pendiente")
    async with SessionLocal() as s:  # a reply born in the SIGC under the migrated point
        s.add(
            Respuesta(
                demanda_id=demanda.id, fecha=date(2026, 10, 5), cite="CITE-9",
                origen=Origen.manual,
            )
        )  # fmt: skip
        await s.commit()
    fila_id = await _fila(caso.id, "actualizar")
    await _perder_commit_sigc(fila_id)
    escrito = _contar(simat)
    assert escrito["demandaseguimiento"] == 2
    assert await _enviar(fila_id) == "ok"
    assert _contar(simat) == escrito
    segs = _q(simat, "SELECT seguimiento FROM demandaseguimiento ORDER BY 1")
    assert [r["seguimiento"] for r in segs] == ["CITE-9", "x"]
    (v,) = [x for x in await _vinculos(caso.id) if x.tabla == "demandaseguimiento"]
    assert v.simat_id and v.origen == "sigc"
    assert "marcas" not in (await _get(SyncSimat, fila_id)).ultima_respuesta


async def test_migrated_case_with_unknown_type_is_not_sent(institucion, simat):
    caso, _, _ = await _migrado(institucion, simat, tipo=None)
    fila_id = await _fila(caso.id, "actualizar")
    assert await _enviar(fila_id) == "error"
    fila = await _get(SyncSimat, fila_id)
    assert fila.estado == EstadoSync.error
    assert fila.ultima_respuesta == {
        "error": "Tipo SIMAT desconocido del caso migrado; revíselo a mano."
    }
    assert _contar(simat)["principal"] == 1  # only the migrated one


def test_write_connection_has_read_and_write_timeouts(simat):
    conexion = connect_escritura(DB)
    try:
        assert (conexion._read_timeout, conexion._write_timeout) == (30, 30)
    finally:
        conexion.close()


async def test_send_waits_while_the_queue_lock_is_held(institucion, simat, monkeypatch):
    from sqlalchemy import text

    from app.core.db import engine
    from app.services.sync_simat import LOCK_KEY

    monkeypatch.setattr(settings, "simat_envio_activo", True)
    monkeypatch.setattr(settings, "simat_envio_desde", date(2020, 1, 1))
    caso, _ = await _completo(institucion)
    fila_id = await _fila(caso.id)

    def nunca(database=None):
        raise AssertionError("no debe conectarse")

    async with engine.connect() as otra:
        await otra.scalar(text("SELECT pg_advisory_lock(:k)"), {"k": LOCK_KEY})
        try:
            async with SessionLocal() as s:
                assert await enviar_pendientes(s, conexion_factory=nunca) == {"omitido": 1}
        finally:
            await otra.scalar(text("SELECT pg_advisory_unlock(:k)"), {"k": LOCK_KEY})
    assert (await _get(SyncSimat, fila_id)).estado == EstadoSync.pendiente


async def test_old_shape_payload_fails_that_row_only(institucion, simat):
    caso, _ = await _completo(institucion)
    fila_id = await _fila(caso.id)
    async with SessionLocal() as s:
        fila = await s.get(SyncSimat, fila_id)
        foto = {**fila.payload, "demandas": [{"numero": 1}]}  # a demanda without "id"
        fila.payload = foto
        await s.commit()
    assert await _enviar(fila_id) == "error"
    fila = await _get(SyncSimat, fila_id)
    assert fila.estado == EstadoSync.error and "marcas" not in fila.ultima_respuesta
    assert all(n == 0 for n in _contar(simat).values())


async def test_data_error_drops_the_watermarks(institucion, simat):
    caso, _ = await _completo(institucion)
    fila_id = await _fila(caso.id)
    falla = pymysql.err.OperationalError(1364, "sin default")
    assert (
        await _enviar(fila_id, _Conexion(connect_escritura(DB), "demandapunto", falla)) == "error"
    )
    assert "marcas" not in (await _get(SyncSimat, fila_id)).ultima_respuesta
    # a retryable failure keeps them
    caso2, _ = await _completo(institucion)
    fila2 = await _fila(caso2.id)
    falla = pymysql.err.OperationalError(2013, "perdida")
    assert (
        await _enviar(fila2, _Conexion(connect_escritura(DB), "demandapunto", falla)) == "reintento"
    )
    assert "marcas" in (await _get(SyncSimat, fila2)).ultima_respuesta
