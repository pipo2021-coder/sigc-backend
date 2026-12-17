"""B3-19..B3-22: the risk agent's switch, spend cap, fingerprint, bounded retry and daily mark."""

import uuid
from datetime import date, timedelta

import pytest
from redis.asyncio import Redis
from sqlalchemy import select

from app.agents.riesgo import agent, tasks
from app.core.config import settings
from app.core.db import SessionLocal
from app.models import Demanda, Escalamiento, Propuesta
from app.models.base import Origen
from app.models.escalamiento import MotivoEscalamiento
from app.models.propuesta import EstadoPropuesta
from tests import test_agente_riesgo
from tests.test_agente_riesgo import AHORA, _caso, _evaluar, _salida

llm_falso = test_agente_riesgo.llm_falso  # the fake model fixture


async def _propuestas(caso_id) -> list[Propuesta]:
    async with SessionLocal() as s:
        return list(
            await s.scalars(
                select(Propuesta)
                .where(Propuesta.agente == "riesgo", Propuesta.objeto_id == caso_id)
                .order_by(Propuesta.created_at)
            )
        )


async def _en(caso_id, ahora):
    async with SessionLocal() as s:
        return await agent.evaluar_riesgo(s, caso_id, ahora)


# --- B3-20: switch and monthly cap -------------------------------------------------------------


async def test_b3_20_off_switch_calls_no_model(institucion, llm_falso, monkeypatch):
    llamadas = llm_falso(_salida(medida_presion=1))
    monkeypatch.setattr(settings, "riesgo_activo", False)
    caso = await _caso(institucion)
    assert await _evaluar(caso.id) is None
    assert llamadas == [] and await _propuestas(caso.id) == []
    async with SessionLocal() as s:
        assert await tasks.encolar_vencidos(s) == 0


async def test_b3_20_spent_budget_calls_no_model(institucion, llm_falso, monkeypatch):
    llamadas = llm_falso(_salida(medida_presion=1))

    async def agotado(_s):
        return False

    monkeypatch.setattr(agent.gasto_ia, "presupuesto_disponible", agotado)
    caso = await _caso(institucion)
    assert await _evaluar(caso.id) is None
    assert llamadas == [] and await _propuestas(caso.id) == []


# --- B3-21: fingerprint ------------------------------------------------------------------------


async def test_b3_21_unchanged_case_is_not_sent_again(institucion, llm_falso):
    llamadas = llm_falso(_salida(medida_presion=1))
    caso = await _caso(institucion)
    async with SessionLocal() as s:
        d = await s.scalar(select(Demanda).where(Demanda.caso_id == caso.id))
        s.add(
            Escalamiento(
                caso_id=caso.id, objeto_tipo="demanda", objeto_id=d.id,
                motivo=MotivoEscalamiento.plazo_vencido, escalon=0,
                iniciado_at=AHORA - timedelta(days=2),
            )
        )  # fmt: skip
        await s.commit()
    p = await _en(caso.id, AHORA)
    assert p is not None and p.contenido["huella"]
    # Days later: the escalation is older (a calendar fact), nothing else changed.
    assert await _en(caso.id, AHORA + timedelta(days=5)) is None
    assert len(llamadas) == 1
    # A rung climb is a fact: the case text changes.
    async with SessionLocal() as s:
        esc = await s.scalar(select(Escalamiento).where(Escalamiento.caso_id == caso.id))
        esc.escalon = 1
        await s.commit()
    assert await _en(caso.id, AHORA + timedelta(days=6)) is not None
    # A new point is a fact too.
    async with SessionLocal() as s:
        s.add(Demanda(caso_id=caso.id, numero=2, texto="Puente", origen=Origen.manual))
        await s.commit()
    assert await _en(caso.id, AHORA + timedelta(days=6)) is not None
    assert len(llamadas) == 3


# --- B3-19: bounded retry, one pending failure per case ---------------------------------------


async def test_b3_19_failures_reuse_one_row_and_stop_after_the_limit(institucion, llm_falso):
    llamadas = llm_falso(None)
    caso = await _caso(institucion)
    for _ in range(agent.REINTENTOS + 2):
        await _evaluar(caso.id)
    assert len(llamadas) == agent.REINTENTOS  # then it waits for a person or a new fact
    [fila] = await _propuestas(caso.id)
    assert fila.estado == EstadoPropuesta.requiere_revision
    assert fila.contenido["fallos"] == agent.REINTENTOS
    # A new fact starts a new round on the same row.
    async with SessionLocal() as s:
        s.add(Demanda(caso_id=caso.id, numero=2, texto="Puente", origen=Origen.manual))
        await s.commit()
    await _evaluar(caso.id)
    assert len(llamadas) == agent.REINTENTOS + 1
    [fila] = await _propuestas(caso.id)
    assert fila.contenido["fallos"] == 1
    # A valid output later replaces the failure.
    llm_falso(_salida(medida_presion=1))
    async with SessionLocal() as s:
        s.add(Demanda(caso_id=caso.id, numero=3, texto="Posta", origen=Origen.manual))
        await s.commit()
    await _evaluar(caso.id)
    estados = [p.estado for p in await _propuestas(caso.id)]
    assert estados == [EstadoPropuesta.reemplazada, EstadoPropuesta.aprobada]


# --- B3-19/B3-22: the daily sweep ---------------------------------------------------------------


@pytest.fixture
async def dia():
    """A date of its own, so the daily mark of other runs never collides."""
    d = date(2000, 1, 1) + timedelta(days=uuid.uuid4().int % 30000)
    r = Redis.from_url(settings.redis_url)
    await r.delete(f"riesgo:diario:{d.isoformat()}")
    yield d
    await r.delete(f"riesgo:diario:{d.isoformat()}")
    await r.aclose()


async def test_b3_22_daily_sweep_runs_once_per_day(monkeypatch, dia):
    assert await tasks.primera_del_dia(dia) is True
    assert await tasks.primera_del_dia(dia) is False  # a second Beat, or a run by hand
    corridas = []

    async def barrer(_session):
        corridas.append(1)
        return 0

    async def ya_corrio(_hoy=None):
        return False

    monkeypatch.setattr(tasks, "encolar_vencidos", barrer)
    monkeypatch.setattr(tasks, "primera_del_dia", ya_corrio)
    await tasks._diario()
    assert corridas == []


async def test_b3_19_sweep_skips_exhausted_failures_and_puts_failures_last(
    institucion, llm_falso, cola_riesgo, monkeypatch
):
    monkeypatch.setattr(settings, "riesgo_diario_max", 100_000)
    llm_falso(None)
    agotado, fallido, nuevo = [x async for x in _tres(institucion)]
    for _ in range(agent.REINTENTOS):
        await _evaluar(agotado.id)
    await _evaluar(fallido.id)
    async with SessionLocal() as s:
        await tasks.encolar_vencidos(s)
    assert str(agotado.id) not in cola_riesgo
    assert cola_riesgo.index(str(nuevo.id)) < cola_riesgo.index(str(fallido.id))


async def _tres(institucion):
    for _ in range(3):
        yield await _caso(institucion)


async def _envejecer(caso_id):
    """The latest evaluation is more than a week old: the sweep looks at the case again."""
    async with SessionLocal() as s:
        for p in await _propuestas(caso_id):
            p = await s.get(Propuesta, p.id)
            p.created_at = p.created_at - timedelta(days=tasks.VENCIDO_DIAS + 1)
        await s.commit()


async def _nuevo_punto(caso_id, n=2):
    """A change written straight to the table: no riesgo_cola.marcar trigger fires."""
    async with SessionLocal() as s:
        s.add(Demanda(caso_id=caso_id, numero=n, texto=f"Punto {n}", origen=Origen.manual))
        await s.commit()


async def _barrer():
    async with SessionLocal() as s:
        await tasks.encolar_vencidos(s)


async def test_b3_21_sweep_skips_a_stale_case_checked_unchanged(
    institucion, llm_falso, cola_riesgo, monkeypatch
):
    monkeypatch.setattr(settings, "riesgo_diario_max", 100_000)
    llm_falso(_salida(medida_presion=1))
    caso = await _caso(institucion)
    await _evaluar(caso.id)
    await _envejecer(caso.id)
    await _barrer()  # same fingerprint: nothing for the model, no slot of the daily cap
    assert str(caso.id) not in cola_riesgo


async def test_b3_21_sweep_sends_a_case_that_changed_without_a_trigger(
    institucion, llm_falso, cola_riesgo, monkeypatch
):
    monkeypatch.setattr(settings, "riesgo_diario_max", 100_000)
    llm_falso(_salida(medida_presion=1))
    caso = await _caso(institucion)
    await _evaluar(caso.id)
    await _envejecer(caso.id)
    assert await _evaluar(caso.id) is None  # checked unchanged
    await _nuevo_punto(caso.id)
    await _barrer()
    assert str(caso.id) in cola_riesgo


async def test_b3_19_sweep_picks_an_exhausted_case_that_changed(
    institucion, llm_falso, cola_riesgo, monkeypatch
):
    monkeypatch.setattr(settings, "riesgo_diario_max", 100_000)
    llm_falso(None)
    caso = await _caso(institucion)
    for _ in range(agent.REINTENTOS):
        await _evaluar(caso.id)
    await _barrer()
    assert str(caso.id) not in cola_riesgo  # same text: waits for a person
    await _nuevo_punto(caso.id)
    await _barrer()
    assert str(caso.id) in cola_riesgo  # a new fingerprint: a new round, nobody needed
