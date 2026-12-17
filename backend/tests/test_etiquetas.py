import uuid
from datetime import UTC, date, datetime, timedelta

from sqlalchemy import select, update

from app.core.db import SessionLocal
from app.models import Auditoria, Caso, CasoHdr, Entidad, Etiqueta, Propuesta
from app.models.aprendizaje import FuenteEtiqueta
from app.models.base import Alcance, Origen
from app.models.caso import TipoOrigen
from app.models.evento import EstadoEvento, Evento
from app.models.propuesta import EstadoPropuesta
from app.models.staging import StagingCodiceDocumento
from app.services import etiquetas, reproponer
from app.services.etiquetas import etiquetar_analista, etiquetar_riesgo, falsos_negativos
from tests.conftest import codigo_caso


def hace(dias):
    return datetime.now(UTC) - timedelta(days=dias)


async def _caso(institucion, origen=Origen.manual, estado="acuerdo", nur=None, fuente="codice2"):
    async with SessionLocal() as s:
        c = Caso(
            id=uuid.uuid4(), codigo=codigo_caso(), tipo_origen=TipoOrigen.pliego, titulo="x",
            estado=estado, alcance=Alcance.departamental, origen=origen,
            institucion_propietaria_id=institucion.id,
        )  # fmt: skip
        s.add(c)
        await s.flush()
        if nur:
            s.add(CasoHdr(caso_id=c.id, fuente=fuente, nur=nur, origen="manual"))
        await s.commit()
        return c


async def _bloqueo(caso_id, inicio):
    async with SessionLocal() as s:
        s.add(Evento(caso_id=caso_id, tipo_evento_id="bloqueo", estado=EstadoEvento.levantado,
                     inicio=inicio, origen=Origen.manual))  # fmt: skip
        await s.commit()


async def _cierre(caso_id, fecha, estado="cerrado"):
    """The audit row the app writes when a case changes state (rule 5)."""
    async with SessionLocal() as s:
        s.add(
            Auditoria(
                accion="actualizar", objeto_tipo="caso", objeto_id=str(caso_id),
                antes={"estado": "acuerdo"}, despues={"estado": estado}, fecha=fecha,
            )
        )  # fmt: skip
        await s.commit()


async def _prop(caso_id, nivel="bajo", estado=EstadoPropuesta.pendiente, dias=0, **extra):
    async with SessionLocal() as s:
        p = Propuesta(
            agente="riesgo", objeto_tipo="riesgo_caso", objeto_id=caso_id, estado=estado,
            contenido={"calculo": {"nivel": nivel}}, **extra,
        )  # fmt: skip
        s.add(p)
        await s.flush()
        if dias:  # created_at is a server default
            antes = Propuesta.created_at - timedelta(days=dias)
            await s.execute(update(Propuesta).where(Propuesta.id == p.id).values(created_at=antes))
        await s.commit()
        return await s.get(Propuesta, p.id, populate_existing=True)


async def _riesgo(p, **kw):
    async with SessionLocal() as s:
        e = await etiquetar_riesgo(s, p, **kw)
        await s.commit()
        return e


async def test_low_risk_then_blockade_in_window_is_wrong(institucion):
    caso = await _caso(institucion)
    p = await _prop(caso.id, "bajo", dias=10)
    await _bloqueo(caso.id, hace(3))
    e = await _riesgo(p)
    assert e.correcta is False and e.fuente == "desenlace"


async def test_blockade_before_proposal_does_not_count(institucion):
    caso = await _caso(institucion)
    await _bloqueo(caso.id, hace(100))
    assert await _riesgo(await _prop(caso.id, "bajo", dias=5)) is None  # window still open
    e = await _riesgo(await _prop(caso.id, "bajo", dias=60))
    assert e.correcta is True


async def test_undated_measure_is_not_in_window(institucion):
    caso = await _caso(institucion)
    await _bloqueo(caso.id, None)
    assert await _riesgo(await _prop(caso.id, "bajo", dias=5)) is None


async def test_blockade_in_window_then_closed_is_still_wrong(institucion):
    caso = await _caso(institucion, estado="cerrado")
    p = await _prop(caso.id, "medio", dias=10)
    await _bloqueo(caso.id, hace(5))
    await _cierre(caso.id, hace(2))
    assert (await _riesgo(p)).correcta is False


async def test_critical_then_resolved_without_measures_is_wrong(institucion):
    caso = await _caso(institucion, estado="cerrado")
    await _cierre(caso.id, hace(1))
    assert (await _riesgo(await _prop(caso.id, "critico", dias=3))).correcta is False


async def test_critico_closed_after_window_by_audit_is_none_or_correct_per_rule(institucion):
    caso = await _caso(institucion, estado="cerrado")
    await _cierre(caso.id, hace(2))  # closed after the 42-day window of a 60-day-old proposal
    assert (await _riesgo(await _prop(caso.id, "critico", dias=60))).correcta is True
    # a younger proposal on the same case: closed inside its window and no measures
    assert (await _riesgo(await _prop(caso.id, "critico", dias=5))).correcta is False


async def test_closed_without_audit_row_gives_no_label(institucion):
    caso = await _caso(institucion, estado="cerrado")  # imported closed: no state change audited
    assert await _riesgo(await _prop(caso.id, "critico", dias=3)) is None
    assert await _riesgo(await _prop(caso.id, "critico", dias=60)) is None


async def test_critical_with_measures_is_right_even_if_closed(institucion):
    caso = await _caso(institucion, estado="cerrado")
    p = await _prop(caso.id, "critico", dias=10)
    await _bloqueo(caso.id, hace(5))
    await _cierre(caso.id, hace(1))
    assert (await _riesgo(p)).correcta is True


async def test_critical_still_open_waits_then_is_right(institucion):
    caso = await _caso(institucion)
    assert await _riesgo(await _prop(caso.id, "critico", dias=5)) is None
    assert (await _riesgo(await _prop(caso.id, "critico", dias=60))).correcta is True


async def test_open_inside_window_not_labelled(institucion):
    caso = await _caso(institucion)
    assert await _riesgo(await _prop(caso.id, "bajo")) is None


async def test_desenlace_label_is_not_overwritten(institucion):
    caso = await _caso(institucion)
    p = await _prop(caso.id, "bajo", dias=60)
    assert (await _riesgo(p)).correcta is True
    await _bloqueo(caso.id, hace(30))  # later events must not flip a settled label
    e = await _riesgo(p)
    assert e.correcta is True


async def test_historical_proposal_anchored_on_case_date(institucion):
    caso = await _caso(institucion)
    async with SessionLocal() as s:
        await s.execute(
            update(Caso).where(Caso.id == caso.id).values(fecha_inicio=date(2025, 1, 1))
        )
        await s.commit()
    p = await _prop(caso.id, "bajo", historica=True)  # created_at is the batch time: today
    await _bloqueo(caso.id, datetime(2025, 1, 20, tzinfo=UTC))
    assert (await _riesgo(p)).correcta is False


async def test_codice_label_beats_analyst(institucion):
    p = await _prop((await _caso(institucion)).id, estado=EstadoPropuesta.rechazada)
    async with SessionLocal() as s:
        s.add(Etiqueta(propuesta_id=p.id, fuente=FuenteEtiqueta.codice, correcta=True))
        await s.commit()
        e = await etiquetar_analista(s, p)
    assert e.fuente == "codice" and e.correcta is True


async def test_desenlace_replaces_analyst_label_in_place(institucion):
    caso = await _caso(institucion)
    p = await _prop(caso.id, "bajo", estado=EstadoPropuesta.aprobada, dias=10)
    await _bloqueo(caso.id, hace(3))
    async with SessionLocal() as s:
        assert (await etiquetar_analista(s, p)).fuente == "analista"
        e = await etiquetar_riesgo(s, p)
        assert e.fuente == "desenlace" and e.correcta is False
        filas = await s.scalars(select(Etiqueta).where(Etiqueta.propuesta_id == p.id))
        assert len(filas.all()) == 1


async def test_system_approved_is_not_an_analyst_label(institucion):
    caso = await _caso(institucion)
    p = await _prop(caso.id, estado=EstadoPropuesta.aprobada, aprobada_por_sistema=True)
    async with SessionLocal() as s:
        assert await etiquetar_analista(s, p) is None


async def test_retired_by_a_prompt_change_is_not_an_ai_error():
    """B5-60: `reproponer.retirar` closes it with no reviewer: a technical step, not a verdict.
    A label the daily run wrote before this rule goes on the next run."""
    async with SessionLocal() as s:
        p = Propuesta(
            agente="detector", objeto_tipo="caso_codice", objeto_id=uuid.uuid4(),
            version_prompt="prompt_b560", contenido={},
        )  # fmt: skip
        s.add(p)
        await s.commit()
        assert await reproponer.retirar(s, "prompt_b560") == 1
        p = await s.get(Propuesta, p.id, populate_existing=True)
        assert p.estado == EstadoPropuesta.rechazada and p.revisor_id is None
        assert await etiquetar_analista(s, p) is None
        s.add(Etiqueta(propuesta_id=p.id, fuente=FuenteEtiqueta.analista, correcta=False))
        await s.commit()
        assert await etiquetar_analista(s, p) is None
        await s.commit()
        assert await s.scalar(select(Etiqueta.id).where(Etiqueta.propuesta_id == p.id)) is None
        borrada = await s.scalar(  # rule 5: the removal is audited
            select(Auditoria).where(
                Auditoria.objeto_tipo == "etiqueta",
                Auditoria.accion == "eliminar",
                Auditoria.antes["propuesta_id"].astext == str(p.id),
            )
        )
        assert borrada is not None and borrada.antes["correcta"] is False
        await s.delete(p)  # an unlabelled detector row would still sit in other tests' counts
        await s.commit()


async def test_person_rejecting_is_still_an_ai_error(institucion, make_user):
    p = await _prop((await _caso(institucion)).id, estado=EstadoPropuesta.rechazada)
    async with SessionLocal() as s:
        p = await s.get(Propuesta, p.id)
        p.revisor_id, p.motivo = (await make_user()).id, reproponer.MOTIVO_REEMPLAZO  # typed it
        await s.commit()
        assert (await etiquetar_analista(s, p)).correcta is False


async def test_label_carries_the_date_of_the_verdict_in_force(institucion):
    """Review of B5-70: approved on day A, reverted on day B: the trend and «lo corrigió el…»
    read day B. Writing the same verdict again (the daily run) keeps its date."""
    p = await _prop((await _caso(institucion)).id, estado=EstadoPropuesta.aprobada)
    dia_a = hace(10)
    async with SessionLocal() as s:
        e = await etiquetas._guardar(s, p, FuenteEtiqueta.analista, True, {})
        e.created_at = dia_a
        await s.commit()
        e = await etiquetas._guardar(s, p, FuenteEtiqueta.analista, True, {"otra": "vez"})
        await s.commit()
        assert e.created_at == dia_a
        e = await etiquetas._guardar(s, p, FuenteEtiqueta.analista, False, {"revertida": True})
        await s.commit()
        await s.refresh(e)
        assert e.created_at > hace(1)


async def _staging(nur, referencia, archivo="codice2"):
    async with SessionLocal() as s:
        payload = {"nur": nur, "referencia": referencia}
        s.add(StagingCodiceDocumento(archivo=archivo, id_fuente=uuid.uuid4().hex, hash_registro="h",
                                     payload=payload))  # fmt: skip
        await s.commit()


async def test_manual_case_filtered_out_is_false_negative(institucion):
    nur = f"NUR-{uuid.uuid4().hex[:8]}"
    caso = await _caso(institucion, nur=nur)
    await _staging(nur, "Invitacion a cena")
    async with SessionLocal() as s:
        fn = [x for x in await falsos_negativos(s, institucion.id) if x["nur"] == nur]
    # referencia is the first document's: arbitrary when the nur has several
    assert fn == [{"caso_id": caso.id, "nur": nur, "referencia": "Invitacion a cena"}]


async def test_false_negative_excludes_passing_keyword_other_institution_and_other_source(
    institucion,
):
    ok, otra, fuente = (f"NUR-{uuid.uuid4().hex[:8]}" for _ in range(3))
    await _caso(institucion, nur=ok)
    await _staging(ok, "Invitacion a cena")
    await _staging(ok, "Pliego petitorio bloqueo")  # passes the filter: the detector saw it
    async with SessionLocal() as s:
        ajena = Entidad(nombre="Otra", nivel=Alcance.nacional, origen=Origen.manual)
        s.add(ajena)
        await s.commit()
    outro = await _caso(ajena, nur=otra)
    await _staging(otra, "Invitacion a cena")
    await _caso(institucion, nur=fuente, fuente="codice_emapa")
    await _staging(fuente, "Invitacion a cena", archivo="codice2")  # same nur, other source
    async with SessionLocal() as s:
        nurs = {x["nur"] for x in await falsos_negativos(s, institucion.id)}
        assert not nurs & {ok, otra, fuente}
        assert otra in {x["nur"] for x in await falsos_negativos(s, ajena.id)}
    assert outro


async def test_todo_counts_and_second_run_is_stable(institucion, monkeypatch):
    monkeypatch.setattr(etiquetas, "fuentes_activas", lambda: [])
    caso = await _caso(institucion)
    a = await _prop(caso.id, estado=EstadoPropuesta.aprobada)
    async with SessionLocal() as s:
        primera = await etiquetas.etiquetar_todo(s)
        await s.commit()
        segunda = await etiquetas.etiquetar_todo(s)
        await s.commit()
        assert (await s.scalar(select(Etiqueta).where(Etiqueta.propuesta_id == a.id))).fuente == (
            "analista"
        )
    assert primera["analista"] >= 1 and segunda["analista"] == 0


async def test_todo_survives_codice_failing_mid_run(institucion, monkeypatch):
    monkeypatch.setattr(etiquetas, "fuentes_activas", lambda: ["a", "b"])

    class Conn:
        def __enter__(self):
            return self

        def __exit__(self, *e):
            pass

    def conectar(f):
        if f == "a":
            raise ConnectionError
        return Conn()

    def derivar(*a, **k):
        raise RuntimeError("boom")

    monkeypatch.setattr(etiquetas, "connect_codice", conectar)
    monkeypatch.setattr(etiquetas.etiquetas_codice, "etiquetar_derivacion", derivar)
    caso = await _caso(institucion)
    async with SessionLocal() as s:
        s.add(
            Propuesta(agente="x", objeto_tipo="y", contenido={"nur": "N", "puntos": [{"a": 1}]},
                      estado=EstadoPropuesta.aprobada)
        )  # fmt: skip
        p = await _prop(caso.id, estado=EstadoPropuesta.aprobada)
        await s.commit()
        cuenta = await etiquetas.etiquetar_todo(s)
        assert cuenta["analista"] >= 2  # the failing derivation did not abort the run
        assert await s.scalar(select(Etiqueta).where(Etiqueta.propuesta_id == p.id))


async def test_todo_skips_codice_for_risk_and_proposals_without_points(institucion, monkeypatch):
    monkeypatch.setattr(etiquetas, "fuentes_activas", lambda: ["a"])
    llamadas = []

    class Conn:
        def __enter__(self):
            return self

        def __exit__(self, *e):
            pass

    async def derivar(session, conn, p, entidades=None):
        llamadas.append(p.id)

    monkeypatch.setattr(etiquetas, "connect_codice", lambda f: Conn())
    monkeypatch.setattr(etiquetas.etiquetas_codice, "etiquetar_derivacion", derivar)
    riesgo = await _prop((await _caso(institucion)).id)
    async with SessionLocal() as s:
        sin_puntos = Propuesta(agente="x", objeto_tipo="y", contenido={"nur": "N"})
        s.add(sin_puntos)
        await s.commit()
        await etiquetas.etiquetar_todo(s)
    assert not {riesgo.id, sin_puntos.id} & set(llamadas)


async def test_db_error_in_one_derivation_keeps_the_other_labels(institucion, monkeypatch):
    monkeypatch.setattr(etiquetas, "fuentes_activas", lambda: ["a"])

    class Conn:
        def __enter__(self):
            return self

        def __exit__(self, *e):
            pass

    async def derivar(session, conn, p, entidades=None):
        if p.contenido.get("marca") == nur:
            for _ in range(2):  # unique(propuesta_id): the flush raises a real IntegrityError
                session.add(
                    Etiqueta(propuesta_id=p.id, fuente=FuenteEtiqueta.codice, correcta=True)
                )
            await session.flush()

    nur = uuid.uuid4().hex
    monkeypatch.setattr(etiquetas, "connect_codice", lambda f: Conn())
    monkeypatch.setattr(etiquetas.etiquetas_codice, "etiquetar_derivacion", derivar)
    async with SessionLocal() as s:
        malo = Propuesta(agente="x", objeto_tipo="y", estado=EstadoPropuesta.aprobada,
                         contenido={"marca": nur, "puntos": [{"a": 1}]})  # fmt: skip
        bueno = Propuesta(agente="x", objeto_tipo="y", estado=EstadoPropuesta.aprobada,
                          contenido={"puntos": [{"a": 1}]})  # fmt: skip
        s.add_all([malo, bueno])
        await s.commit()
        await etiquetas.etiquetar_todo(s)
        await s.commit()
        for p in (malo, bueno):
            e = await s.scalar(select(Etiqueta).where(Etiqueta.propuesta_id == p.id))
            assert e is not None and e.fuente == "analista"


async def test_db_error_in_one_risk_label_keeps_the_others(institucion, monkeypatch):
    from sqlalchemy import text

    monkeypatch.setattr(etiquetas, "fuentes_activas", lambda: [])
    caso = await _caso(institucion)
    malo = await _prop(caso.id)
    bueno = await _prop(caso.id, estado=EstadoPropuesta.aprobada)
    original = etiquetas.etiquetar_riesgo

    async def riesgo(session, p, **kw):
        if p.id == malo.id:
            await session.execute(text("SELECT 1/0"))  # a DB error aborts the transaction
        return await original(session, p, **kw)

    monkeypatch.setattr(etiquetas, "etiquetar_riesgo", riesgo)
    async with SessionLocal() as s:
        await etiquetas.etiquetar_todo(s)
        await s.commit()
        e = await s.scalar(select(Etiqueta).where(Etiqueta.propuesta_id == bueno.id))
        assert e is not None and e.fuente == "analista"


def test_beat_entry_registered():
    from app.workers.celery_app import celery_app
    from app.workers.etiquetas_tasks import diario

    assert celery_app.conf.beat_schedule["etiquetas-diario"]["task"] == "etiquetas.diario"
    assert diario.name == "etiquetas.diario"
    assert celery_app.conf.beat_schedule["etiquetas-diario"]["schedule"].hour == {7}


async def test_todo_opens_a_v2_connection_when_v2_is_active(monkeypatch):
    from app.integrations.codice import FUENTE_V2

    monkeypatch.setattr("app.core.config.settings.codice_v2_db_host", "v2.test")
    monkeypatch.setattr("app.core.config.settings.codice_db_names", "codice2")
    vistas = []

    class Conn:
        def __init__(self, fuente):
            self.fuente = fuente

        def __enter__(self):
            return self

        def __exit__(self, *e):
            pass

    async def derivar(session, conn, p, entidades=None):
        if p.id == v2.id:
            vistas.append(conn.fuente)

    monkeypatch.setattr(etiquetas, "connect_codice", Conn)
    monkeypatch.setattr(etiquetas.etiquetas_codice, "etiquetar_derivacion", derivar)
    async with SessionLocal() as s:
        v2 = Propuesta(agente="x", objeto_tipo="y", estado=EstadoPropuesta.aprobada,
                       contenido={"nur": "E-MDPMAyA/261109-0001", "fuente": FUENTE_V2,
                                  "puntos": [{"a": 1}]})  # fmt: skip
        s.add(v2)
        await s.commit()
        await etiquetas.etiquetar_todo(s)
    assert vistas == ["codice2", FUENTE_V2]
