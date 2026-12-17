import inspect
import uuid
from datetime import timedelta

import pytest
from redis.asyncio import Redis
from sqlalchemy import func, text, update

from app.agents.riesgo import tasks
from app.core.config import settings
from app.core.db import SessionLocal, engine
from app.models import Caso, Propuesta
from app.schemas.seguimiento import EventoIn
from app.services import riesgo_cola
from app.services.seguimiento import registrar_evento
from tests.test_riesgo_caso import _caso

SITIOS = [
    ("app.services.carga_simat", "cargar_caso"),
    ("app.services.carga_codice", "cargar_caso_codice"),
    ("app.services.conflicto_manual", "crear_conflicto"),
    ("app.services.carga_codice", "agregar_a_caso"),
    ("app.services.seguimiento", "efectos_de_caso"),
    ("app.services.escalamiento", "abrir"),
    ("app.services.escalamiento", "subir"),
    ("app.services.reactivacion", "reactivar"),
    ("app.services.respuestas", "registrar_respuestas"),
    ("app.services.respuestas", "registrar_manual"),
    ("app.services.respuestas", "evaluar"),
]


@pytest.mark.parametrize(("modulo", "funcion"), SITIOS)
def test_each_trigger_marks_the_case(modulo, funcion):
    import importlib

    fuente = inspect.getsource(getattr(importlib.import_module(modulo), funcion))
    assert "marcar_riesgo(" in fuente or "riesgo_cola.marcar(" in fuente


async def test_marked_case_is_queued_after_commit(institucion, make_user, cola_riesgo):
    user = await make_user()
    caso = await _caso(institucion)
    async with SessionLocal() as s:
        c = await s.get(Caso, caso.id)
        await registrar_evento(s, user, c, EventoIn(tipo_evento="bloqueo", estado="activo"))
        assert cola_riesgo == []
        await s.commit()
    assert cola_riesgo == [str(caso.id)]


async def test_savepoint_release_does_not_enqueue(institucion, cola_riesgo):
    caso = await _caso(institucion)
    async with SessionLocal() as s:
        await s.get(Caso, caso.id)
        async with s.begin_nested():
            riesgo_cola.marcar(s, caso.id)
        assert cola_riesgo == []  # released, not committed
        await s.commit()
    assert cola_riesgo == [str(caso.id)]
    async with SessionLocal() as s:
        await s.get(Caso, caso.id)
        async with s.begin_nested():
            riesgo_cola.marcar(s, caso.id)
        await s.rollback()
        await s.commit()
    assert cola_riesgo == [str(caso.id)]  # unchanged: the outer rollback forgot it


async def test_abrir_marks_and_enqueues(institucion, cola_riesgo):
    from datetime import date

    from app.models import Respuesta
    from app.models.base import Origen
    from app.models.escalamiento import MotivoEscalamiento
    from app.services import escalamiento
    from tests.test_escalamiento import T0, _escenario

    caso, d, *_ = await _escenario(institucion, plazo=date(2026, 11, 30))
    async with SessionLocal() as s:
        r = Respuesta(demanda_id=d.id, fecha=date(2026, 10, 27), origen=Origen.manual)
        s.add(r)
        await s.flush()
        esc = await escalamiento.abrir(
            s, caso_id=caso.id, objeto_tipo="respuesta", objeto_id=r.id,
            motivo=MotivoEscalamiento.respuesta_incompleta, ahora=T0,
        )  # fmt: skip
        assert esc is not None
        await s.commit()
    assert cola_riesgo == [str(caso.id)]


async def test_reactivar_marks_and_enqueues(client, institucion, make_user, cola_riesgo):
    from app.models.base import Rol
    from tests.conftest import login
    from tests.test_reactivacion import _inc, _reactivar, _seguimiento, _vigilante

    caso, demanda, *_ = await _vigilante(institucion)
    await login(client, (await make_user(Rol.analista)).email)
    seg_id = await _seguimiento(client, caso.id)
    assert str(caso.id) in cola_riesgo  # the follow-up itself marks (registrar_seguimiento)
    cola_riesgo.clear()
    r = await _reactivar(client, caso.id, [_inc("demanda", demanda)], seguimiento_id=seg_id)
    assert r.status_code == 200, r.text
    assert cola_riesgo == [str(caso.id)]


async def test_evaluar_marks_and_enqueues(institucion, make_user, cola_riesgo):
    from app.models import Respuesta
    from app.services import respuestas
    from tests.test_evaluador import _compromiso, _escenario, _respuesta

    caso, *_ = await _escenario(institucion)
    c, unidad = await _compromiso(caso)
    r = await _respuesta(caso, compromiso_id=c.id, texto=None)
    async with SessionLocal() as s:
        (await s.get(Respuesta, r.id)).entidad_id = unidad.id
        await s.commit()
        cola_riesgo.clear()
        await respuestas.evaluar(s, await make_user(), r.id, "no_satisface")
    assert cola_riesgo == [str(caso.id)]


async def test_rollback_enqueues_nothing(institucion, cola_riesgo):
    caso = await _caso(institucion)
    async with SessionLocal() as s:
        await s.get(Caso, caso.id)
        riesgo_cola.marcar(s, caso.id)
        await s.rollback()
        await s.commit()
    assert cola_riesgo == []


async def test_queue_down_never_fails_the_commit(institucion, monkeypatch):
    def boom(_):
        raise RuntimeError("redis caído")

    monkeypatch.setattr(tasks.evaluar, "delay", boom)
    async with SessionLocal() as s:
        riesgo_cola.marcar(s, uuid.uuid4())
        await s.commit()


async def test_two_triggers_one_run_then_one_rerun():
    caso_id = uuid.uuid4()
    llamadas = []
    r = Redis.from_url(settings.redis_url)
    await r.delete(f"riesgo:otra:{caso_id}")

    async def evaluar(cid):
        llamadas.append(cid)
        if len(llamadas) == 1:  # two more triggers arrive mid-run: they collapse in one flag
            assert await riesgo_cola.correr(caso_id, evaluar) is False
            assert await riesgo_cola.correr(caso_id, evaluar) is False

    assert await riesgo_cola.correr(caso_id, evaluar) is True
    assert len(llamadas) == 2
    assert await r.exists(f"riesgo:otra:{caso_id}") == 0
    await r.aclose()


async def test_busy_lock_sets_flag_and_skips():
    caso_id = uuid.uuid4()
    r = Redis.from_url(settings.redis_url)
    await r.delete(f"riesgo:otra:{caso_id}")
    clave = text("select pg_try_advisory_lock(hashtextextended('riesgo:' || :c, 0))")
    async with engine.connect() as ajena:  # another worker holds the case
        assert (await ajena.execute(clave, {"c": str(caso_id)})).scalar()

        async def evaluar(_):
            raise AssertionError("no debe correr")

        assert await riesgo_cola.correr(caso_id, evaluar) is False
        await ajena.execute(text("select pg_advisory_unlock_all()"))
    assert await r.ttl(f"riesgo:otra:{caso_id}") > 0
    await r.delete(f"riesgo:otra:{caso_id}")
    await r.aclose()


async def test_daily_picks_stale_cases_only(institucion, monkeypatch):
    sin = await _caso(institucion)
    viejo = await _caso(institucion)
    reciente = await _caso(institucion)
    cerrado = await _caso(institucion)
    vigilancia = await _caso(institucion)
    async with SessionLocal() as s:
        await s.execute(update(Caso).where(Caso.id == cerrado.id).values(estado="cerrado"))
        await s.execute(update(Caso).where(Caso.id == vigilancia.id).values(estado="vigilancia"))
        for c, dias in ((viejo, 8), (reciente, 2), (cerrado, 30), (vigilancia, 30)):
            p = Propuesta(
                agente="riesgo", objeto_tipo="riesgo_caso", objeto_id=c.id,
                version_prompt="prompt_v1", contenido={},
            )  # fmt: skip
            s.add(p)
            await s.flush()
            await s.execute(
                update(Propuesta)
                .where(Propuesta.id == p.id)
                .values(created_at=func.now() - timedelta(days=dias))
            )
        await s.commit()
    cola = []
    monkeypatch.setattr(tasks.evaluar, "delay", cola.append)
    monkeypatch.setattr(settings, "riesgo_diario_max", 100_000)  # shared DB: many unevaluated
    async with SessionLocal() as s:
        await tasks.encolar_vencidos(s)
    assert {str(sin.id), str(viejo.id)} <= set(cola)
    assert not {str(reciente.id), str(cerrado.id), str(vigilancia.id)} & set(cola)


def test_beat_and_task_registered():
    from app.workers.celery_app import celery_app

    assert celery_app.conf.beat_schedule["riesgo-diario"]["task"] == "riesgo.diario"
    assert "riesgo.diario" in celery_app.tasks or tasks.diario.name == "riesgo.diario"


async def _riesgo_hace(caso, dias, estado):
    async with SessionLocal() as s:
        p = Propuesta(
            agente="riesgo", objeto_tipo="riesgo_caso", objeto_id=caso.id,
            version_prompt="prompt_v1", contenido={}, estado=estado,
        )  # fmt: skip
        s.add(p)
        await s.flush()
        await s.execute(
            update(Propuesta)
            .where(Propuesta.id == p.id)
            .values(created_at=func.now() - timedelta(days=dias))
        )
        await s.commit()


async def test_daily_retries_failed_but_not_rejected(institucion, monkeypatch):
    from app.models.propuesta import EstadoPropuesta

    fallido = await _caso(institucion)
    rechazado = await _caso(institucion)
    await _riesgo_hace(fallido, 1, EstadoPropuesta.requiere_revision)
    await _riesgo_hace(rechazado, 1, EstadoPropuesta.rechazada)
    cola = []
    monkeypatch.setattr(tasks.evaluar, "delay", cola.append)
    monkeypatch.setattr(settings, "riesgo_diario_max", 100_000)
    async with SessionLocal() as s:
        await tasks.encolar_vencidos(s)
    assert str(fallido.id) in cola and str(rechazado.id) not in cola


async def test_daily_is_capped(institucion, monkeypatch):
    for _ in range(3):
        await _caso(institucion)
    cola = []
    monkeypatch.setattr(tasks.evaluar, "delay", cola.append)
    monkeypatch.setattr(settings, "riesgo_diario_max", 2)
    async with SessionLocal() as s:
        assert await tasks.encolar_vencidos(s) == 2
    assert len(cola) == 2


async def test_failed_evaluation_clears_the_flag():
    caso_id = uuid.uuid4()
    r = Redis.from_url(settings.redis_url)

    async def evaluar(cid):
        await r.set(f"riesgo:otra:{cid}", 1)  # a trigger arrives, then the run fails
        raise RuntimeError("db caída")

    with pytest.raises(RuntimeError):
        await riesgo_cola.correr(caso_id, evaluar)
    assert await r.exists(f"riesgo:otra:{caso_id}") == 0
    await r.aclose()
