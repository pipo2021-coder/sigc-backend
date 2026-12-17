"""Block 5 review, Histórico SIMAT lane: what the migration takes (B5-18, B5-26)."""

import uuid

import pytest
from sqlalchemy import delete, func, select

from app.agents import llm
from app.agents.classifier.agent import run as classify
from app.agents.normalizer.agent import AGENTE as NORMALIZER
from app.core import dates
from app.core.config import settings
from app.core.db import SessionLocal
from app.integrations.simat import extract
from app.integrations.simat.extract import load_mysql
from app.models import (
    Auditoria,
    Propuesta,
    SimatVinculo,
    StagingSimatCaso,
    StagingSimatSeguimiento,
)
from app.models.base import Rol
from app.services.carga_simat import del_ministerio_simat, en_historico_simat
from tests.conftest import login
from tests.test_asignacion import _caso
from tests.test_classifier import normalize_only
from tests.test_propuestas import _preparar
from tests.test_simat_mysql import FakeConn


@pytest.fixture
def duena(institucion, monkeypatch):
    monkeypatch.setattr(settings, "admin_institucion", institucion.nombre)
    return institucion


def test_the_own_institution_rule_follows_the_simat():
    """B5-26: the SIMAT matches by "contains"; "TODAS" is everybody's, so it is history only."""
    propia = settings.simat_institucion_propia
    assert del_ministerio_simat(propia) and del_ministerio_simat(f"{propia.upper()} - VDAYA")
    assert not del_ministerio_simat("TODAS") and not del_ministerio_simat("Ministerio de Salud")
    assert not del_ministerio_simat(None)
    assert en_historico_simat("todas") and en_historico_simat(f"{propia} - VDAYA")
    assert not en_historico_simat("Ministerio de Salud") and not en_historico_simat("")


def _principal(n: int, institucion: str) -> dict:
    return {
        "idprincipal": n,
        "tipo": "DEMANDA",
        "fecha": "2025-04-01",
        "Actor": "JUNTA VECINAL ZONA NORTE",
        "descripcion": f"Pliego {n}",
        "institucion": institucion,
    }


@pytest.mark.usefixtures("sin_aplicacion_automatica")
async def test_classifier_takes_the_viceministry_case_and_skips_what_the_sigc_wrote(duena):
    """B5-26: "… - VDAYA" is the ministry's. B5-18: a `principal` the SIGC itself wrote comes
    back with the next extraction; it is linked in `simat_vinculo`, never proposed again."""
    propia = settings.simat_institucion_propia
    filas = {
        "simat:principal": [
            _principal(85101, f"{propia} - VDAYA"),
            _principal(85102, "TODAS"),
            _principal(85103, propia),
            _principal(85104, propia),  # deleted in the SIMAT since (B5-17)
        ]
    }
    caso, _, _ = await _caso(duena, estado="en_atencion")

    async def completar(sistema, texto, esquema, *, contexto):
        return llm.Resultado(None, 2, 240, "no validó")

    async with SessionLocal() as s:
        await load_mysql(s, FakeConn(filas))
        await normalize_only(s, ["85101", "85102", "85103", "85104"])
        borrado = await s.scalar(
            select(StagingSimatCaso).where(StagingSimatCaso.id_fuente == "85104")
        )
        borrado.ausente_desde = dates.ahora()
        s.add(SimatVinculo(caso_id=caso.id, objeto_tipo="caso", objeto_id=caso.id,
                           tabla="principal", simat_tipo="DEMANDA", simat_id=85103,
                           origen="sigc"))  # fmt: skip
        await s.commit()
        await classify(s, completar)
        ids = {
            int(r.id_fuente): r.id
            for r in await s.scalars(
                select(StagingSimatCaso).where(StagingSimatCaso.id_fuente.like("8510%"))
            )
        }
        propuestos = set(
            await s.scalars(
                select(Propuesta.objeto_id).where(
                    Propuesta.agente == "classifier", Propuesta.objeto_id.in_(ids.values())
                )
            )
        )
    assert propuestos == {ids[85101]}


async def _institucion_limpia(clasificacion_id, institucion: str) -> None:
    async with SessionLocal() as s:
        staging_id = (await s.get(Propuesta, clasificacion_id)).objeto_id
        norm = await s.scalar(
            select(Propuesta).where(
                Propuesta.agente == NORMALIZER, Propuesta.objeto_id == staging_id
            )
        )
        limpio = {**norm.contenido["limpio"], "institucion": institucion}
        norm.contenido = {**norm.contenido, "limpio": limpio}
        await s.commit()


async def test_a_viceministry_case_can_be_migrated(client, make_user, duena):
    """B5-26: the migration uses the same rule as the history, not exact equality."""
    clasificacion_id, _ = await _preparar(desplazamiento=51_000)
    await _institucion_limpia(clasificacion_id, f"{settings.simat_institucion_propia} - VDAYA")
    await login(client, (await make_user(Rol.analista)).email)
    r = await client.post(f"/api/propuestas/{clasificacion_id}/aprobar")
    assert r.status_code == 200, r.text


async def test_a_principal_the_sigc_wrote_cannot_be_migrated_again(client, make_user, duena):
    """B5-18: the load's brake looks at `simat_vinculo` too, not only at `caso.simat_id`."""
    clasificacion_id, _ = await _preparar(desplazamiento=51_100)
    caso, _, _ = await _caso(duena, estado="en_atencion")
    async with SessionLocal() as s:
        s.add(SimatVinculo(caso_id=caso.id, objeto_tipo="caso", objeto_id=caso.id,
                           tabla="principal", simat_tipo="ACUERDO", simat_id=8301 + 51_100,
                           origen="sigc"))  # fmt: skip
        await s.commit()
    await login(client, (await make_user(Rol.analista)).email)
    r = await client.post(f"/api/propuestas/{clasificacion_id}/aprobar")
    assert r.status_code == 409 and "ya fue cargado" in r.json()["detail"]


class _Conn:
    """A pymysql stand-in that answers each query with the rows it holds at that moment."""

    def __init__(self, filas: dict[str, list[dict]]):
        self.filas = filas

    def cursor(self):
        return self

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def execute(self, query):
        self.query = query

    def fetchall(self):
        return list(self.filas.get(self.query, []))

    def close(self):
        pass


@pytest.fixture
async def archivo(monkeypatch):
    """A SIMAT "file" of this test alone: other tests' rows are never marked, and its rows are
    removed afterwards (test_normalizer_flow counts every staging row left without normalizing)."""
    nombre = f"simat:prueba-{uuid.uuid4().hex[:8]}"
    monkeypatch.setattr(extract, "MYSQL", {nombre: (StagingSimatSeguimiento, "Q", {})})
    yield nombre
    async with SessionLocal() as s:
        await s.execute(
            delete(StagingSimatSeguimiento).where(StagingSimatSeguimiento.archivo == nombre)
        )
        await s.commit()


async def _ausentes(archivo: str) -> dict[str, bool]:
    async with SessionLocal() as s:
        filas = await s.scalars(
            select(StagingSimatSeguimiento).where(StagingSimatSeguimiento.archivo == archivo)
        )
        return {f.id_fuente: f.ausente_desde is not None for f in filas}


async def test_a_whole_read_marks_what_the_simat_no_longer_has(archivo):
    """B5-17 (ruling 7): a row deleted in the SIMAT stays, marked; one that comes back loses the
    mark; an empty read is a broken source, never a mass deletion."""
    conn = _Conn({"Q": [{"id": 1, "idprincipal": 1}, {"id": 2, "idprincipal": 1}]})

    async def leer():
        async with SessionLocal() as s:
            await extract.load_mysql(s, conn, completa=True)
        return await _ausentes(archivo)

    assert await leer() == {"1": False, "2": False}
    conn.filas["Q"] = [{"id": 1, "idprincipal": 1}]
    assert await leer() == {"1": False, "2": True}
    conn.filas["Q"] = []
    assert await leer() == {"1": False, "2": True}
    conn.filas["Q"] = [{"id": 1, "idprincipal": 1}, {"id": 2, "idprincipal": 1}]
    assert await leer() == {"1": False, "2": False}


async def test_a_partial_load_marks_nothing(archivo):
    conn = _Conn({"Q": [{"id": 1}, {"id": 2}]})
    async with SessionLocal() as s:
        await extract.load_mysql(s, conn)
        conn.filas["Q"] = [{"id": 1}]
        await extract.load_mysql(s, conn)
    assert await _ausentes(archivo) == {"1": False, "2": False}


async def _cargas(accion: str) -> int:
    async with SessionLocal() as s:
        return await s.scalar(
            select(func.count())
            .select_from(Auditoria)
            .where(Auditoria.objeto_tipo == "staging_simat_caso", Auditoria.accion == accion)
        )


async def test_a_failed_read_keeps_the_data_and_is_dated(archivo):
    """B5-23 (ruling 7): where the SIMAT is unreachable the nightly task fails cleanly."""
    async with SessionLocal() as s:
        await extract.load_mysql(s, _Conn({"Q": [{"id": 1}]}), completa=True)
    antes = await _cargas(extract.CARGA_FALLIDA)

    def caido():
        raise OSError("timed out")

    async with SessionLocal() as s:
        assert await extract.extraer(s, conectar=caido) == {"fallo": 1}
    assert await _cargas(extract.CARGA_FALLIDA) == antes + 1
    assert await _ausentes(archivo) == {"1": False}


async def test_the_nightly_read_is_scheduled():
    from app.workers import sync_tasks  # noqa: F401 (registers the task)
    from app.workers.celery_app import celery_app

    assert celery_app.conf.beat_schedule["simat-extraer"]["task"] == "simat.extraer"
    assert "simat.extraer" in celery_app.tasks


async def test_a_case_deleted_in_the_simat_is_not_migrated(client, make_user, duena):
    """B5-17: it stays in the history, marked; the migration no longer takes it."""
    clasificacion_id, _ = await _preparar(desplazamiento=51_200)
    async with SessionLocal() as s:
        staging = await s.get(
            StagingSimatCaso, (await s.get(Propuesta, clasificacion_id)).objeto_id
        )
        staging.ausente_desde = dates.ahora()
        await s.commit()
    await login(client, (await make_user(Rol.analista)).email)
    r = await client.post(f"/api/propuestas/{clasificacion_id}/aprobar")
    assert r.status_code == 409 and "ya no está en el SIMAT" in r.json()["detail"]


def test_a_blank_cut_off_is_no_cut_off():
    """`SIMAT_ENVIO_DESDE=` left empty in the env file must not stop the application."""
    from app.core.config import Settings

    assert Settings(simat_envio_desde="").simat_envio_desde is None
    assert Settings(simat_envio_desde="2026-12-01").simat_envio_desde.isoformat() == "2026-12-01"


# --- Review round (12/11/2026) ---


def test_an_empty_own_name_makes_nobody_own(monkeypatch):
    """Item 6: a blank SIMAT_INSTITUCION_PROPIA must not let every institution in."""
    monkeypatch.setattr(settings, "simat_institucion_propia", " - ")
    assert not del_ministerio_simat("Ministerio de Salud") and not del_ministerio_simat("")
    assert not en_historico_simat("Ministerio de Salud") and en_historico_simat("TODAS")


async def _ultima_fallida() -> dict:
    async with SessionLocal() as s:
        return await s.scalar(
            select(Auditoria.despues)
            .where(Auditoria.objeto_tipo == "staging_simat_caso")
            .where(Auditoria.accion == extract.CARGA_FALLIDA)
            .order_by(Auditoria.fecha.desc())
            .limit(1)
        )


async def test_a_read_without_cases_is_a_failed_read(monkeypatch):
    """Item 2: a wrong or empty database answers with no `principal` rows; that is not a good
    read with today's date."""
    monkeypatch.setattr(extract, "MYSQL", {"simat:principal": (StagingSimatCaso, "Q", {})})
    buenas, fallidas = await _cargas("carga"), await _cargas(extract.CARGA_FALLIDA)
    async with SessionLocal() as s:
        assert await extract.extraer(s, conectar=lambda: _Conn({"Q": []})) == {"fallo": 1}
    assert await _cargas("carga") == buenas
    assert await _cargas(extract.CARGA_FALLIDA) == fallidas + 1
    assert (await _ultima_fallida())["motivo"] == "el SIMAT no devolvió ningún caso"


class _SeCorta(_Conn):
    """Answers the first query and breaks on the second, like a dropped connection."""

    def execute(self, query):
        if query != "Q":
            raise OSError("server has gone away")
        super().execute(query)


async def test_a_read_that_breaks_half_way_keeps_the_whole_copy(archivo, monkeypatch):
    """Item 8: nothing of a read that fails after its first table is kept."""
    tablas = {archivo: (StagingSimatSeguimiento, "Q", {}),
              f"{archivo}-b": (StagingSimatSeguimiento, "Q2", {})}  # fmt: skip
    monkeypatch.setattr(extract, "MYSQL", tablas)
    async with SessionLocal() as s:
        await extract.load_mysql(s, _Conn({"Q": [{"id": 1}, {"id": 2}]}), completa=True)
    async with SessionLocal() as s:
        r = await extract.extraer(s, conectar=lambda: _SeCorta({"Q": [{"id": 1}, {"id": 3}]}))
    assert r == {"fallo": 1}
    assert await _ausentes(archivo) == {"1": False, "2": False}  # 2 not marked, 3 not loaded
    assert (await _ultima_fallida())["motivo"] == "el SIMAT no respondió"


async def test_the_health_measure_covers_the_whole_read(archivo, monkeypatch):
    """Item 5: Integraciones must not say «arriba» when the connection opened and the read
    then failed."""
    from app.services import salud

    medidas = []

    class _Medida:
        def __init__(self, sistema):
            self.sistema = sistema

        def __enter__(self):
            return self

        def __exit__(self, tipo, *_):
            medidas.append((self.sistema, tipo is None))
            return False

    monkeypatch.setattr(salud, "medir", lambda sistema, *a, **k: _Medida(sistema))

    def se_cae_al_leer():
        conn = _Conn({})
        conn.execute = lambda q: (_ for _ in ()).throw(OSError("read timed out"))
        return conn

    async with SessionLocal() as s:
        assert await extract.extraer(s, conectar=se_cae_al_leer) == {"fallo": 1}
    assert medidas == [("simat_lectura", False)]


async def test_a_failure_on_the_sigc_side_is_not_a_failed_simat_read(archivo, monkeypatch):
    """Item 5: the SIMAT answered; what broke is our own database. No «no se pudo leer el
    SIMAT» for that: the task fails loudly."""
    fallidas = await _cargas(extract.CARGA_FALLIDA)

    async def roto(*a, **k):
        raise RuntimeError("postgres dijo que no")

    monkeypatch.setattr(extract, "upsert_staging", roto)
    async with SessionLocal() as s:
        with pytest.raises(RuntimeError):
            await extract.extraer(s, conectar=lambda: _Conn({"Q": [{"id": 1}]}))
    assert await _cargas(extract.CARGA_FALLIDA) == fallidas


async def test_two_reads_do_not_overlap(archivo):
    """Item 4: `make extract` by hand on top of the 04:00 run is skipped, not deadlocked."""
    from sqlalchemy import text

    from app.core.db import engine

    async with engine.connect() as otra:
        await otra.scalar(text("SELECT pg_advisory_lock(:k)"), {"k": extract.LOCK_KEY})
        try:
            async with SessionLocal() as s:
                r = await extract.extraer(s, conectar=lambda: _Conn({"Q": [{"id": 1}]}))
            assert r == {"omitido": 1}
        finally:
            await otra.scalar(text("SELECT pg_advisory_unlock(:k)"), {"k": extract.LOCK_KEY})
    assert await _ausentes(archivo) == {}


def test_the_simat_connection_cannot_hang_forever(monkeypatch):
    """Item 4: a read that never answers must end by itself."""
    import pymysql

    visto = {}

    class _Cursor:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def execute(self, q):
            pass

    def conectar(**kw):
        visto.update(kw)
        return type("C", (), {"cursor": lambda self: _Cursor()})()

    monkeypatch.setattr(pymysql, "connect", conectar)
    extract.conectar_simat()
    assert visto["connect_timeout"] <= 10 and 0 < visto["read_timeout"] <= 300


async def test_the_lock_key_of_the_read_is_its_own():
    """Item 4: no other job of the system shares the advisory key."""
    import re
    from pathlib import Path

    claves = re.findall(r"= (4_2\d\d_\d+)", "\n".join(
        p.read_text() for p in Path("app").rglob("*.py") if "simat/extract" not in str(p)
    ))  # fmt: skip
    assert f"{extract.LOCK_KEY:_}" not in claves


async def test_the_nightly_read_runs_at_four_la_paz_time():
    """Item 8: the hour and the zone, not only the task name."""
    from app.workers.celery_app import celery_app

    horario = celery_app.conf.beat_schedule["simat-extraer"]["schedule"]
    assert (horario.hour, horario.minute) == ({4}, {0})
    assert celery_app.conf.timezone == "America/La_Paz"
