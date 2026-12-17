"""Block 5 fixes of Calidad de datos (B5-46..58). The counting is a pure function over the
normaliser's proposals; what needs the database is scoped to an institution or to its own rows."""

import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from sqlalchemy import delete, insert, select

from app.agents.normalizer import config
from app.agents.normalizer.agent import AGENTE
from app.core.config import settings
from app.core.db import SessionLocal
from app.integrations.abc import cliente
from app.models import (
    Auditoria,
    Caso,
    ConsultaIntegracion,
    Demanda,
    Propuesta,
    Proyecto,
    StagingSimatCaso,
    StagingSimatSeguimiento,
    SyncSimat,
)
from app.models.base import Alcance, Calidad, Origen, Rol
from app.models.caso import TipoOrigen
from app.models.propuesta import EstadoPropuesta
from app.models.sync import EstadoSync
from app.services import calidad
from tests.conftest import codigo_caso, login


@pytest.fixture(autouse=True)
async def _sin_rastro():
    """The staging rows and proposals these tests add leave with them: other tests count the
    whole staging (test_normalizer_flow)."""
    yield
    async with SessionLocal() as s:
        for model in (StagingSimatCaso, StagingSimatSeguimiento):
            ids = select(model.id).where(model.archivo == "b5")
            await s.execute(delete(Propuesta).where(Propuesta.objeto_id.in_(ids)))
            await s.execute(delete(model).where(model.archivo == "b5"))
        await s.commit()


def _p(tipo="staging_simat_seguimiento", estado="pendiente", **contenido):
    return SimpleNamespace(
        id=uuid.uuid4(),
        objeto_tipo=tipo,
        objeto_id=uuid.uuid4(),
        estado=EstadoPropuesta(estado),
        justificacion="Cambios: x (1).",
        contenido={"limpio": {}, "cambios": [], "revision": [], **contenido},
    )


def _cambio(regla):
    return {"campo": "x", "antes": "a", "despues": "b", "regla": regla}


# --- B5-46: before and after per kind of problem -------------------------------------------


def test_what_the_normaliser_resolved_is_not_left_to_review():
    hecho = _p(cambios=[_cambio("ubicacion_ine"), _cambio("contacto_omitido"), _cambio("mojibake")])
    abierto = _p(
        estado="requiere_revision",
        cambios=[_cambio("municipio_no_reconocido"), _cambio("valor_vacio")],
        revision=["municipio_no_reconocido", "fase_sin_mapeo"],
    )
    visto = _p(
        estado="corregida",
        cambios=[_cambio("municipio_no_reconocido")],
        revision=["municipio_no_reconocido"],
    )
    problemas = {x["regla"]: x for x in calidad.contar([hecho, abierto, visto])["problemas"]}
    for regla in ("ubicacion_ine", "contacto_omitido", "valor_vacio"):
        assert problemas[regla] == problemas[regla] | {"antes": 1, "despues": 0, "tipo": "resuelto"}
    assert problemas["mojibake"] == problemas["mojibake"] | {"despues": 0, "tipo": "corregido"}
    municipio = problemas["municipio_no_reconocido"]
    assert (municipio["antes"], municipio["despues"], municipio["tipo"]) == (2, 1, "por_revisar")
    # a catalogue value without match was never counted: it is what really waits for a person
    fase = problemas["fase_sin_mapeo"]
    assert (fase["antes"], fase["despues"], fase["tipo"]) == (1, 1, "por_revisar")
    assert "catálogo" in fase["descripcion"]
    assert sum(x["despues"] for x in problemas.values()) == 2
    assert all(x["despues"] is not None for x in problemas.values())


def test_a_problem_the_normaliser_left_in_the_text_still_counts_after():
    sucio = _p(cambios=[_cambio("mojibake")], limpio={"descripcion": "ReuniÃ³n"})
    problemas = {x["regla"]: x for x in calidad.contar([sucio])["problemas"]}
    assert (problemas["mojibake"]["antes"], problemas["mojibake"]["despues"]) == (1, 1)


# --- B5-47 / B5-50: excluded is not pending; old «posible persona» only while open ----------


def test_excluded_test_records_go_to_the_excluded_list_not_to_pending():
    prueba = _p("staging_simat_caso", excluir=True, motivo_exclusion="valor de prueba en x: FASD")
    prueba_rev = _p("staging_simat_caso", "requiere_revision", excluir=True, motivo_exclusion="m")
    revisar = _p(estado="requiere_revision", revision=["municipio_ambiguo"])
    limpio = _p()
    c = calidad.contar([prueba, prueba_rev, revisar, limpio])
    assert [p.id for p in c["pendientes"]] == [revisar.id]
    assert {p.id for p in c["excluidos"]} == {prueba.id, prueba_rev.id}


def test_possible_persons_only_count_while_open():
    c = calidad.contar(
        [
            _p("actor_posible_persona", "pendiente"),
            _p("actor_posible_persona", "requiere_revision"),
            _p("actor_posible_persona", "aprobada"),
            _p("actor_posible_persona", "rechazada"),
            _p("organizacion", "aprobada", alias=["a", "b"]),
        ]
    )
    assert c["organizaciones"] == {"variantes": 3, "organizaciones": 1, "posibles_personas": 2}


# --- B5-49: which record, in plain words, and the rest of the list --------------------------


def test_motives_read_in_plain_words():
    excluido = _p(excluir=True, motivo_exclusion="valor de prueba en descripcion: FASDFASDFASD")
    assert calidad.motivo(excluido) == "Valor de prueba en «Descripción»: FASDFASDFASD"
    revisar = _p(estado="requiere_revision", revision=["municipio_ambiguo", "fase_sin_mapeo"])
    dicho = calidad.motivo(revisar)
    assert "Municipio ambiguo" in dicho and "Fase sin equivalente en el catálogo" in dicho
    assert "_" not in dicho
    organizacion = _p("organizacion", "requiere_revision")
    assert calidad.motivo(organizacion) == "Cambios: x (1)."  # nothing better known: as written


async def _staging_con_propuesta(estado, **contenido) -> tuple[int, Propuesta]:
    simat_id = uuid.uuid4().int % 10**8
    async with SessionLocal() as s:
        caso = StagingSimatCaso(
            archivo="b5",
            id_fuente=str(simat_id),
            payload={"id": simat_id, "institucion": settings.simat_institucion_propia},
            hash_registro="h",
        )
        seg = StagingSimatSeguimiento(
            archivo="b5",
            id_fuente=str(simat_id + 1),
            payload={"id": simat_id + 1, "idprincipal": simat_id},
            hash_registro="h",
        )
        s.add_all([caso, seg])
        await s.flush()
        p = Propuesta(
            agente=AGENTE,
            version_prompt=config.VERSION,
            objeto_tipo="staging_simat_seguimiento",
            objeto_id=seg.id,
            contenido={"limpio": {}, "cambios": [], "revision": [], **contenido},
            justificacion="x",
            estado=EstadoPropuesta(estado),
        )
        s.add(p)
        await s.commit()
        return simat_id, p


async def test_pending_rows_say_which_simat_record_they_are():
    simat_id, p = await _staging_con_propuesta("requiere_revision", revision=["municipio_ambiguo"])
    async with SessionLocal() as s:
        r = await calidad.resumen(s, limite_pendientes=100_000)
    mia = next(x for x in r["pendientes"] if x["id"] == str(p.id))
    assert mia["simat_id"] == simat_id + 1 and mia["caso_simat_id"] == simat_id
    assert mia["motivo"] == "Revisar: Municipio ambiguo."


async def test_excluded_rows_say_which_simat_record_they_are():
    simat_id, p = await _staging_con_propuesta(
        "pendiente", excluir=True, motivo_exclusion="valor de prueba en descripcion: ASFD"
    )
    async with SessionLocal() as s:
        r = await calidad.resumen(s, limite_pendientes=0)
    mio = next(x for x in r["excluidos"] if x["simat_id"] == simat_id + 1)
    assert mio["caso_simat_id"] == simat_id and mio["tabla"] == "seguimientos"
    assert mio["motivo"] == "Valor de prueba en «Descripción»: ASFD"
    assert str(p.id) not in {x["id"] for x in r["pendientes"]}


async def test_the_rest_of_the_pending_list_can_be_asked_for(
    client, make_user, institucion, monkeypatch
):
    for _ in range(3):
        await _staging_con_propuesta("requiere_revision", revision=["municipio_ambiguo"])
    async with SessionLocal() as s:
        todo = await calidad.resumen(s, limite_pendientes=100_000)
        pagina = await calidad.resumen(s, limite_pendientes=2, pendientes_desde=1)
    assert [x["id"] for x in pagina["pendientes"]] == [x["id"] for x in todo["pendientes"][1:3]]
    assert pagina["pendientes_total"] == todo["pendientes_total"] >= 3
    monkeypatch.setattr(settings, "admin_institucion", institucion.nombre)
    await login(client, (await make_user(Rol.analista)).email)
    r = await client.get("/api/calidad/resumen", params={"pendientes_desde": 1})
    assert r.status_code == 200
    assert r.json()["pendientes"][0]["id"] == todo["pendientes"][1]["id"]
    assert (await client.get("/api/calidad/resumen?pendientes_desde=-1")).status_code == 422


# --- B5-48: the summary belongs to the institution that owns the SIMAT ----------------------


async def test_summary_is_only_for_the_institution_that_owns_the_simat(
    client, make_user, institucion, monkeypatch
):
    analista = await make_user(Rol.analista)
    await login(client, analista.email)
    monkeypatch.setattr(settings, "admin_institucion", "Otra institución")
    assert (await client.get("/api/calidad/resumen")).status_code == 404
    monkeypatch.setattr(settings, "admin_institucion", institucion.nombre)
    assert (await client.get("/api/calidad/resumen")).status_code == 200
    await login(client, (await make_user(Rol.consulta)).email)
    assert (await client.get("/api/calidad/resumen")).status_code == 403


# --- B5-52: a new normaliser version does not empty the report ------------------------------


async def test_a_new_version_without_a_run_shows_the_last_one_and_says_so(monkeypatch):
    await _staging_con_propuesta("pendiente")
    async with SessionLocal() as s:
        antes = await calidad.resumen(s, limite_pendientes=0)
    assert antes["version"] == antes["version_actual"] == config.VERSION
    monkeypatch.setattr(config, "VERSION", "reglas_v999_sin_correr")
    async with SessionLocal() as s:
        r = await calidad.resumen(s, limite_pendientes=0)
    assert r["version_actual"] == "reglas_v999_sin_correr"
    assert r["version"] == antes["version"]
    assert r["propuestas"]["total"] == antes["propuestas"]["total"] > 0


# --- B5-53: SIGC ↔ SIMAT says whether it ran --------------------------------------------------


async def _envio_simat(ok: bool, hace: timedelta = timedelta(0)) -> None:
    """A row of the measured SIMAT connection, as a send (not a comparison) leaves it."""
    c = ConsultaIntegracion
    async with SessionLocal() as s:
        await s.execute(
            insert(c).values(
                sistema="simat_envio",
                at=datetime.now(UTC) - hace,
                ok=ok,
                latencia_ms=5,
                error=None if ok else "OperationalError: (2003)",
            )
        )
        await s.commit()


async def _comparacion(accion: str, hace: timedelta = timedelta(0)) -> None:
    async with SessionLocal() as s:
        s.add(
            Auditoria(
                objeto_tipo="simat_diferencia",
                objeto_id=str(uuid.uuid4()),
                accion=accion,
                fecha=datetime.now(UTC) - hace,
            )
        )
        await s.commit()


async def _sin_comparaciones() -> None:
    async with SessionLocal() as s:
        await s.execute(delete(Auditoria).where(Auditoria.objeto_tipo == "simat_diferencia"))
        await s.execute(
            delete(ConsultaIntegracion).where(ConsultaIntegracion.sistema == "simat_envio")
        )
        await s.commit()


async def _estado_comparacion(user) -> dict:
    async with SessionLocal() as s:
        return await calidad.diferencias_simat(s, user)


async def test_simat_comparison_says_why_there_is_none(make_user, institucion, monkeypatch):
    await _sin_comparaciones()
    user = await make_user(Rol.analista)
    monkeypatch.setattr(settings, "simat_escritura_host", None)
    assert (await _estado_comparacion(user))["comparacion"] == "sin_configurar"
    monkeypatch.setattr(settings, "simat_escritura_host", "simat.test")
    assert (await _estado_comparacion(user))["comparacion"] == "nunca"
    await _comparacion("conciliar_fallida")
    d = await _estado_comparacion(user)
    assert d["comparacion"] == "fallida" and d["ultimo_intento_at"] is not None


async def test_simat_comparison_says_when_the_result_is_old(make_user, institucion, monkeypatch):
    await _sin_comparaciones()
    user = await make_user(Rol.analista)
    monkeypatch.setattr(settings, "simat_escritura_host", "simat.test")
    await _comparacion("conciliar", hace=timedelta(hours=2))
    assert (await _estado_comparacion(user))["comparacion"] == "al_dia"
    await _comparacion("conciliar_fallida")  # the SIMAT did not answer after that comparison
    assert (await _estado_comparacion(user))["comparacion"] == "fallida"
    await _sin_comparaciones()
    await _comparacion("conciliar", hace=timedelta(days=3))
    assert (await _estado_comparacion(user))["comparacion"] == "atrasada"


async def test_a_send_does_not_pass_for_the_comparison(make_user, institucion, monkeypatch):
    """Sends and the comparison open the SIMAT through the same measured connection: the card
    reads the comparison's own trace, not the last row of that connection."""
    await _sin_comparaciones()
    user = await make_user(Rol.analista)
    monkeypatch.setattr(settings, "simat_escritura_host", "simat.test")
    await _comparacion("conciliar_fallida", hace=timedelta(minutes=10))  # 05:30, no answer
    await _envio_simat(ok=True)  # 05:35, a send that worked
    assert (await _estado_comparacion(user))["comparacion"] == "fallida"
    await _sin_comparaciones()
    await _comparacion("conciliar", hace=timedelta(hours=4))  # 05:30, compared
    await _envio_simat(ok=False)  # 09:05, a send that failed
    d = await _estado_comparacion(user)
    assert d["comparacion"] == "al_dia" and d["ultimo_intento_at"] is None


async def test_a_comparison_without_answer_leaves_its_own_trace():
    import pymysql

    from app.services.simat_conciliacion import conciliar, ultimo_fallo_comparacion

    def no_responde():
        raise pymysql.err.OperationalError(2003, "Can't connect")

    async with SessionLocal() as s:
        antes = await ultimo_fallo_comparacion(s)
        assert await conciliar(s, conexion_factory=no_responde) == {"omitido": 1}
        despues = await ultimo_fallo_comparacion(s)
    assert despues is not None and (antes is None or despues > antes)


async def test_the_send_queue_is_counted_live_for_its_owner(make_user, institucion, monkeypatch):
    user = await make_user(Rol.analista)
    async with SessionLocal() as s:
        s.add(
            SyncSimat(
                objeto_tipo="prueba_b5", objeto_id=uuid.uuid4(), operacion="insert", payload={},
                estado=EstadoSync.pendiente,
            )
        )  # fmt: skip
        await s.commit()
    try:
        monkeypatch.setattr(settings, "admin_institucion", "Otra institución")
        async with SessionLocal() as s:
            assert (await calidad.diferencias_simat(s, user))["en_cola"] is None
        monkeypatch.setattr(settings, "admin_institucion", institucion.nombre)
        async with SessionLocal() as s:
            assert (await calidad.diferencias_simat(s, user))["en_cola"] >= 1
    finally:
        async with SessionLocal() as s:
            await s.execute(delete(SyncSimat).where(SyncSimat.objeto_tipo == "prueba_b5"))
            await s.commit()


def test_cut_values_are_marked():
    assert calidad.cortado("x" * 200) is True
    assert calidad.cortado("corto") is False and calidad.cortado(None) is False


# --- B5-55: off is off, and opening the screen calls nobody ---------------------------------


async def test_medios_card_says_when_the_monitor_is_off(
    client, make_user, institucion, monkeypatch
):
    monkeypatch.setattr(settings, "admin_institucion", institucion.nombre)
    await login(client, (await make_user(Rol.analista)).email)
    monkeypatch.setattr(settings, "medios_activo", False)
    assert (await client.get("/api/calidad/medios")).json()["activo"] is False
    monkeypatch.setattr(settings, "medios_activo", True)
    assert (await client.get("/api/calidad/medios")).json()["activo"] is True


async def _abc_filas(*filas) -> None:
    c = ConsultaIntegracion
    async with SessionLocal() as s:
        await s.execute(delete(c).where(c.sistema == "abc"))
        for ok, hace, error in filas:
            await s.execute(
                insert(c).values(
                    sistema="abc", at=datetime.now(UTC) - hace, ok=ok, latencia_ms=3, error=error
                )
            )
        await s.commit()


async def test_abc_card_reads_the_last_run_and_calls_nobody(client, make_user, monkeypatch):
    def nadie(*a, **k):
        raise AssertionError("Calidad de datos no debe llamar a la ABC")

    monkeypatch.setattr(cliente, "abrir", nadie)
    monkeypatch.setattr(settings, "abc_api_url", "http://abc.test")
    monkeypatch.setattr(settings, "abc_activo", True)
    await login(client, (await make_user(Rol.analista)).email)

    await _abc_filas()
    d = (await client.get("/api/calidad/abc")).json()
    assert d["configurada"] is True and d["estado"] == "sin_consultar"

    await _abc_filas((True, timedelta(minutes=4), None))
    d = (await client.get("/api/calidad/abc")).json()
    assert d["estado"] == "arriba" and d["sesion_valida"] is True and d["error"] is None
    assert 200 <= d["antiguedad_s"] <= 300  # since the last good reading

    await _abc_filas(
        (True, timedelta(minutes=30), None),
        (
            False,
            timedelta(minutes=2),
            "La ABC respondió con la sesión inválida: la lectura se descartó.",
        ),
    )
    d = (await client.get("/api/calidad/abc")).json()
    assert d["sesion_valida"] is False and d["estado"] == "con_error"
    assert 1700 <= d["antiguedad_s"] <= 1900  # the last good one, not the failed attempt

    await _abc_filas((False, timedelta(minutes=2), "AbcError: ABC respondió 502 en /api/status"))
    d = (await client.get("/api/calidad/abc")).json()
    assert d["sesion_valida"] is None and d["error"] == "El servicio respondió con un error (502)."

    monkeypatch.setattr(settings, "abc_activo", False)
    d = (await client.get("/api/calidad/abc")).json()
    assert d["estado"] == "apagada" and d["activo"] is False and d["error"] is None

    monkeypatch.setattr(settings, "abc_api_url", "")
    d = (await client.get("/api/calidad/abc")).json()
    assert d["configurada"] is False and d["estado"] == "apagada"


# --- B5-57: records by quality and by origin (rule 7), of the user's institution -------------


async def test_records_by_quality_and_origin_of_the_institution(client, make_user, institucion):
    async with SessionLocal() as s:
        casos = []
        for origen, cal in (
            (Origen.simat, Calidad.original),
            (Origen.simat, Calidad.validado),
            (Origen.codice, Calidad.corregido_ia),
            (Origen.codice, Calidad.corregido_ia),
            (Origen.manual, Calidad.validado),
        ):
            c = Caso(
                id=uuid.uuid4(), codigo=codigo_caso(), tipo_origen=TipoOrigen.conflicto,
                titulo="Caso b5", estado="en_atencion", alcance=Alcance.nacional,
                institucion_propietaria_id=institucion.id, origen=origen, calidad=cal,
            )  # fmt: skip
            casos.append(c)
            s.add(c)
        await s.flush()
        s.add(
            Demanda(
                caso_id=casos[0].id, numero=1, texto="Punto", origen=Origen.ia,
                calidad=Calidad.corregido_ia,
            )
        )  # fmt: skip
        await s.commit()
    await login(client, (await make_user(Rol.analista)).email)
    r = await client.get("/api/calidad/registros")
    assert r.status_code == 200
    d = r.json()
    assert d["casos"]["total"] == 5
    assert d["casos"]["por_calidad"] == {"original": 1, "corregido_ia": 2, "validado": 2}
    assert d["casos"]["por_origen"] == {"simat": 2, "codice": 2, "manual": 1}
    assert d["puntos"]["total"] == 1
    assert d["puntos"]["por_calidad"] == {"original": 0, "corregido_ia": 1, "validado": 0}
    assert d["puntos"]["por_origen"] == {"ia": 1}
    await login(client, (await make_user(Rol.consulta)).email)
    assert (await client.get("/api/calidad/registros")).status_code == 403


# --- B5-54: PRISMA counts projects, not marks ------------------------------------------------


async def test_prisma_counts_projects_with_warnings_not_marks():
    ids = [uuid.uuid4().int % 10**9 for _ in range(2)]
    async with SessionLocal() as s:
        antes = await calidad._prisma(s)
        s.add(
            Proyecto(
                prisma_id=ids[0], nombre="Obra b5", origen=Origen.prisma, calidad=Calidad.original,
                flags_calidad={"sin_estado": True, "fecha_inicio_1900": True,
                               "avance_fisico_mayor_100": True},
            )
        )  # fmt: skip
        s.add(
            Proyecto(
                prisma_id=ids[1], nombre="Obra b5", origen=Origen.prisma, calidad=Calidad.original,
                flags_calidad={"ausente_en_prisma": True, "sin_estado": True},
            )
        )  # fmt: skip
        await s.commit()
    try:
        async with SessionLocal() as s:
            r = await calidad._prisma(s)
        assert r["total"] == antes["total"] + 1  # the one PRISMA no longer has is not a project
        assert r["ausentes"] == antes["ausentes"] + 1
        assert r["con_avisos"] == antes["con_avisos"] + 1  # three marks, one project
        assert r["flags"]["sin_estado"] == antes["flags"]["sin_estado"] + 1
        assert "ausente_en_prisma" not in r["flags"]
    finally:
        async with SessionLocal() as s:
            await s.execute(delete(Proyecto).where(Proyecto.prisma_id.in_(ids)))
            await s.commit()


# --- B5-56 / B5-58: progress of the migration ----------------------------------------------


async def test_migration_progress_says_how_many_cases_are_in_the_sigc(institucion):
    simat_id, _ = await _staging_con_propuesta("pendiente")
    async with SessionLocal() as s:
        antes = (await calidad.resumen(s, limite_pendientes=0))["migracion"]
        s.add(
            Caso(
                id=uuid.uuid4(), codigo=codigo_caso(), tipo_origen=TipoOrigen.conflicto,
                titulo="Caso migrado b5", estado="en_atencion", alcance=Alcance.nacional,
                institucion_propietaria_id=institucion.id, origen=Origen.simat, simat_id=simat_id,
            )
        )  # fmt: skip
        await s.commit()
        r = (await calidad.resumen(s, limite_pendientes=0))["migracion"]
    assert r["en_sigc"] == antes["en_sigc"] + 1
    assert r["esperan"] == antes["esperan"] - 1
    assert r["casos"] == antes["casos"] >= 1
    partes = ("en_sigc", "excluidos", "no_migran", "ausentes", "esperan")
    assert r["casos"] == sum(r[k] for k in partes)


# --- B5-04 / B5-06 as Calidad shows them (helpers of the Proyectos lane) ---------------------


async def _carga_prisma(**despues) -> int:
    async with SessionLocal() as s:
        fila = Auditoria(objeto_tipo="proyecto", accion="carga", despues=despues)
        s.add(fila)
        await s.commit()
        return fila.id


async def _borrar_carga(fila_id: int) -> None:
    async with SessionLocal() as s:
        await s.execute(delete(Auditoria).where(Auditoria.id == fila_id))
        await s.commit()


async def test_prisma_card_says_when_the_last_load_was_incomplete():
    aviso = "Carga incompleta: 50 de 69; no se marcó ningún ausente."
    fila_id = await _carga_prisma(incompleta=True, leidos=50, vigentes=69, faltan=19, aviso=aviso)
    try:
        async with SessionLocal() as s:
            r = await calidad._prisma(s)
        assert r["incompleta"] is True and r["aviso"] == aviso
        assert (r["leidos"], r["vigentes"]) == (50, 69) and r["ultima_carga"] is not None
    finally:
        await _borrar_carga(fila_id)
    fila_id = await _carga_prisma(leidos=69, vigentes=69, ausentes=0)
    try:
        async with SessionLocal() as s:
            r = await calidad._prisma(s)
        assert r["incompleta"] is False and r["aviso"] is None
    finally:
        await _borrar_carga(fila_id)


async def test_prisma_counts_works_past_their_date_without_a_state():
    ids = [uuid.uuid4().int % 10**9 for _ in range(3)]
    ayer = datetime.now(UTC).date() - timedelta(days=30)
    async with SessionLocal() as s:
        antes = (await calidad._prisma(s))["plazo_sin_estado"]
        for prisma_id, estado, flags in (
            (ids[0], None, {"sin_estado": True}),
            (ids[1], "ejecucion", {}),  # late, with a state: not bad data
            (ids[2], None, {"sin_estado": True, "ausente_en_prisma": True}),  # no longer there
        ):
            s.add(
                Proyecto(
                    prisma_id=prisma_id, nombre="Obra b5", origen=Origen.prisma,
                    calidad=Calidad.original, estado=estado, fecha_conclusion=ayer,
                    flags_calidad=flags,
                )
            )  # fmt: skip
        await s.commit()
    try:
        async with SessionLocal() as s:
            assert (await calidad._prisma(s))["plazo_sin_estado"] == antes + 1
    finally:
        async with SessionLocal() as s:
            await s.execute(delete(Proyecto).where(Proyecto.prisma_id.in_(ids)))
            await s.commit()


# --- B5-26: the SIMAT figures follow the own-institution rule of the Histórico ---------------


async def _caso_simat(institucion, **extra) -> StagingSimatCaso:
    simat_id = uuid.uuid4().int % 10**8
    async with SessionLocal() as s:
        fila = StagingSimatCaso(
            archivo="b5",
            id_fuente=str(simat_id),
            payload={"id": simat_id, "institucion": institucion},
            hash_registro="h",
            **extra,
        )
        s.add(fila)
        await s.flush()
        s.add(
            StagingSimatSeguimiento(
                archivo="b5",
                id_fuente=str(simat_id + 1),
                payload={"id": simat_id + 1, "idprincipal": simat_id},
                hash_registro="h",
            )
        )
        await s.commit()
        return fila


async def test_simat_counts_are_the_ones_of_the_historico():
    from app.services.carga_simat import casos_historico

    async with SessionLocal() as s:
        antes = (await calidad.resumen(s, limite_pendientes=0))["staging"]
    await _caso_simat(settings.simat_institucion_propia)
    await _caso_simat(f"{settings.simat_institucion_propia} - VDAYA")
    await _caso_simat("TODAS")
    await _caso_simat("Ministerio de Otra Cosa")  # another ministry's: not in the history
    async with SessionLocal() as s:
        r = (await calidad.resumen(s, limite_pendientes=0))["staging"]
        assert r["casos"] == len(await casos_historico(s)) == antes["casos"] + 3
    assert r["seguimientos"] == antes["seguimientos"] + 3  # children follow their case


async def test_migration_progress_tells_every_case_once(institucion):
    from app.models import SimatVinculo

    async with SessionLocal() as s:
        antes = (await calidad.resumen(s, limite_pendientes=0))["migracion"]
    propia = settings.simat_institucion_propia
    migrado, vinculado = await _caso_simat(propia), await _caso_simat(propia)
    await _caso_simat(propia)  # waits
    await _caso_simat("TODAS")  # in the history, never migrated
    await _caso_simat(propia, ausente_desde=datetime.now(UTC))  # the SIMAT no longer has it
    excluido = await _caso_simat(propia)
    async with SessionLocal() as s:
        casos = []
        for _ in range(2):
            c = Caso(
                id=uuid.uuid4(), codigo=codigo_caso(), tipo_origen=TipoOrigen.conflicto,
                titulo="Caso b5", estado="en_atencion", alcance=Alcance.nacional,
                institucion_propietaria_id=institucion.id, origen=Origen.simat,
            )  # fmt: skip
            casos.append(c)
            s.add(c)
        casos[0].simat_id = migrado.payload["id"]
        await s.flush()
        # B5-18: written by the SIGC and linked, without `caso.simat_id`
        s.add(
            SimatVinculo(
                caso_id=casos[1].id, objeto_tipo="caso", tabla="principal",
                simat_id=vinculado.payload["id"], simat_tipo="CONFLICTO", origen="sigc",
            )
        )  # fmt: skip
        s.add(
            Propuesta(
                agente=AGENTE, version_prompt=config.VERSION, objeto_tipo="staging_simat_caso",
                objeto_id=excluido.id, justificacion="x", estado=EstadoPropuesta.pendiente,
                contenido={"limpio": {}, "cambios": [], "revision": [], "excluir": True,
                           "motivo_exclusion": "valor de prueba en descripcion: X"},
            )
        )  # fmt: skip
        await s.commit()
    try:
        async with SessionLocal() as s:
            r = (await calidad.resumen(s, limite_pendientes=0))["migracion"]
        delta = {k: r[k] - antes[k] for k in r}
        assert delta == {
            "casos": 6, "en_sigc": 2, "excluidos": 1, "no_migran": 1, "ausentes": 1, "esperan": 1,
        }  # fmt: skip
    finally:
        async with SessionLocal() as s:
            await s.execute(delete(SimatVinculo).where(SimatVinculo.caso_id == casos[1].id))
            await s.commit()


# --- review of B5-31..58, point 5: each date rule has its own «after» -------------------------


def test_each_date_rule_counts_its_own_after():
    def con_fecha(regla, limpia):
        return _p(
            "staging_simat_caso", "aprobada", cambios=[_cambio(regla)], limpio={"fecha": limpia}
        )

    props = [
        con_fecha("fecha_cero", "31/31/2020"),  # still unreadable after cleaning
        con_fecha("fecha_cero", "xx"),
        con_fecha("fecha_cero", "2024-05-10"),  # fixed
        con_fecha("fecha_anterior_2000", "2024-05-10"),  # fixed
        _p("staging_simat_caso", "aprobada", limpio={"fecha": "yy"}),  # nobody had flagged it
    ]
    c = calidad.contar(props)
    p = {x["regla"]: (x["antes"], x["despues"]) for x in c["problemas"]}
    assert p["fecha_cero"] == (3, 2)
    assert p["fecha_anterior_2000"] == (1, 0)
    assert p["fecha_ilegible"] == (1, 1)  # the one left unreadable that no rule had named
    assert all(x["despues"] <= x["antes"] for x in c["problemas"])
    assert c["por_revisar"] == 3
