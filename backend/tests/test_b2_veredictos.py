"""Block 2 review: the evaluator's verdicts in the case ficha (B2-03, B2-04, B2-13)."""

import asyncio
from datetime import timedelta

import pytest
from sqlalchemy import select
from sqlalchemy.exc import DBAPIError

from app.core.dates import hoy_la_paz
from app.core.db import SessionLocal
from app.models import Demanda, Propuesta, Respuesta
from app.models.demanda import EstadoDemanda
from app.models.escalamiento import MotivoEscalamiento
from app.models.propuesta import EstadoPropuesta
from app.services import respuestas
from app.services.etiquetas import etiquetar_analista
from app.services.propuestas import RevisionError, revisar
from tests import test_evaluador
from tests.test_escalamiento import _esc
from tests.test_evaluador import (
    _con_promesa,
    _con_propuesta,
    _demanda_asignada,
    _evaluacion,
    _promesas,
)

pytestmark = pytest.mark.usefixtures("sin_aplicacion_automatica")
FICHA = "Validado desde la ficha del caso."
llm_falso = test_evaluador.llm_falso  # the fixture, reused


async def _propuesta(pid) -> Propuesta:
    async with SessionLocal() as s:
        return await s.get(Propuesta, pid)


async def _etiqueta(pid):
    async with SessionLocal() as s:
        e = await etiquetar_analista(s, await s.get(Propuesta, pid))
        await s.commit()
        return e


# --- B2-03: agreeing with the evaluator is an approval, not a correction ---


async def test_b2_03_corregir_con_el_mismo_veredicto_aprueba(institucion, make_user, llm_falso):
    _, _, r, p = await _con_propuesta(institucion, llm_falso, _evaluacion())
    analista = await make_user()
    async with SessionLocal() as s:
        await revisar(s, p.id, analista, EstadoPropuesta.corregida, {"resultado": "parcial"}, FICHA)
    p = await _propuesta(p.id)
    assert p.estado == EstadoPropuesta.aprobada and p.revisor_id == analista.id
    assert p.correccion is None
    assert (await _etiqueta(p.id)).correcta is True
    async with SessionLocal() as s:
        assert (await s.get(Respuesta, r.id)).evaluacion["resultado"] == "parcial"


async def test_b2_03_misma_promesa_aprueba_y_vigila_una_vez(institucion, make_user, llm_falso):
    fecha = hoy_la_paz() + timedelta(days=15)
    d, _, p = await _con_promesa(institucion, llm_falso, fecha)
    cump = {"tipo": "pendiente", "texto": "Asfaltar en marzo", "fecha_limite": fecha.isoformat()}
    async with SessionLocal() as s:
        await revisar(
            s, p.id, await make_user(), EstadoPropuesta.corregida,
            {"resultado": "parcial", "cumplimiento": cump}, FICHA,
        )  # fmt: skip
    assert (await _propuesta(p.id)).estado == EstadoPropuesta.aprobada
    (k,) = await _promesas(d.id)
    assert k.fecha_limite == fecha


async def test_b2_03_sin_la_promesa_es_correccion(institucion, make_user, llm_falso):
    _, _, p = await _con_promesa(institucion, llm_falso, hoy_la_paz() + timedelta(days=15))
    async with SessionLocal() as s:
        await revisar(
            s, p.id, await make_user(), EstadoPropuesta.corregida,
            {"resultado": "parcial", "cumplimiento": None}, FICHA,
        )  # fmt: skip
    assert (await _propuesta(p.id)).estado == EstadoPropuesta.corregida


async def test_b2_03_otro_veredicto_es_correccion(institucion, make_user, llm_falso):
    _, _, _, p = await _con_propuesta(institucion, llm_falso, _evaluacion())
    async with SessionLocal() as s:
        await revisar(
            s,
            p.id,
            await make_user(),
            EstadoPropuesta.corregida,
            {"resultado": "no_satisface"},
            FICHA,
        )
    p = await _propuesta(p.id)
    assert p.estado == EstadoPropuesta.corregida and p.correccion == {"resultado": "no_satisface"}


async def test_b2_03_confirmar_satisface_en_demanda_aprueba(institucion, make_user, llm_falso):
    d, _, p = await _demanda_asignada(institucion, llm_falso)
    async with SessionLocal() as s:  # the agent said satisface (set by hand)
        prop = await s.get(Propuesta, p.id)
        prop.contenido = {**prop.contenido, "resultado": "satisface"}
        await s.commit()
    correccion = {"resultado": "satisface", "cumplimiento": {"tipo": "en_el_acto"}}
    async with SessionLocal() as s:
        await revisar(s, p.id, await make_user(), EstadoPropuesta.corregida, correccion, FICHA)
    assert (await _propuesta(p.id)).estado == EstadoPropuesta.aprobada
    async with SessionLocal() as s:
        assert (await s.get(Demanda, d.id)).estado == EstadoDemanda.cumplida


# --- B2-04: a verdict waiting for a person does not escalate ---


async def test_b2_04_no_satisface_pendiente_no_escala(institucion, llm_falso):
    _, _, r, p = await _con_propuesta(
        institucion, llm_falso, _evaluacion("no_satisface", estado="no_atendido")
    )
    assert p.estado == EstadoPropuesta.pendiente
    assert await _esc(r.id, MotivoEscalamiento.respuesta_incompleta) == []


async def test_b2_04_aprobada_por_persona_escala(institucion, make_user, llm_falso):
    _, _, r, p = await _con_propuesta(
        institucion, llm_falso, _evaluacion("no_satisface", estado="no_atendido")
    )
    async with SessionLocal() as s:
        await revisar(s, p.id, await make_user(), EstadoPropuesta.aprobada)
    (esc,) = await _esc(r.id, MotivoEscalamiento.respuesta_incompleta)
    assert esc.resuelto_at is None


async def test_b2_04_rechazada_no_escala(institucion, make_user, llm_falso):
    _, _, r, p = await _con_propuesta(
        institucion, llm_falso, _evaluacion("no_satisface", estado="no_atendido")
    )
    async with SessionLocal() as s:
        await revisar(s, p.id, await make_user(), EstadoPropuesta.rechazada, motivo="no aplica")
    assert await _esc(r.id, MotivoEscalamiento.respuesta_incompleta) == []


# --- B2-13: a person's own evaluation decides the pending proposal ---


async def test_b2_13_evaluar_otro_veredicto_corrige_la_propuesta(institucion, make_user, llm_falso):
    _, _, r, p = await _con_propuesta(institucion, llm_falso, _evaluacion())
    analista = await make_user()
    async with SessionLocal() as s:
        await respuestas.evaluar(s, analista, r.id, "no_satisface")
    prop = await _propuesta(p.id)
    assert prop.estado == EstadoPropuesta.corregida and prop.revisor_id == analista.id
    assert (await _etiqueta(p.id)).correcta is False
    async with SessionLocal() as s:  # approving it later no longer overwrites the person
        with pytest.raises(RevisionError) as e:
            await revisar(s, p.id, await make_user(), EstadoPropuesta.aprobada)
    assert e.value.status_code == 409
    async with SessionLocal() as s:
        assert (await s.get(Respuesta, r.id)).evaluacion["resultado"] == "no_satisface"


async def test_b2_13_evaluar_el_mismo_veredicto_aprueba(institucion, make_user, llm_falso):
    _, _, r, p = await _con_propuesta(institucion, llm_falso, _evaluacion())
    analista = await make_user()
    async with SessionLocal() as s:
        await respuestas.evaluar(s, analista, r.id, "parcial")
    prop = await _propuesta(p.id)
    assert prop.estado == EstadoPropuesta.aprobada and prop.revisor_id == analista.id
    assert (await _etiqueta(p.id)).correcta is True
    async with SessionLocal() as s:  # decided: approving it later is refused
        with pytest.raises(RevisionError) as e:
            await revisar(s, p.id, await make_user(), EstadoPropuesta.aprobada)
    assert e.value.status_code == 409


async def _evaluar_parcial(institucion, make_user, llm_falso, cumplimiento):
    fecha = hoy_la_paz() + timedelta(days=15)
    _, r, p = await _con_promesa(institucion, llm_falso, fecha)
    cump = cumplimiento(fecha)
    async with SessionLocal() as s:
        await respuestas.evaluar(s, await make_user(), r.id, "parcial", cump)
    return p


async def test_b2_13_parcial_sin_la_promesa_es_correccion(institucion, make_user, llm_falso):
    # the same decision as test_b2_03_sin_la_promesa_es_correccion, taken from Historial
    p = await _evaluar_parcial(institucion, make_user, llm_falso, lambda fecha: None)
    assert (await _propuesta(p.id)).estado == EstadoPropuesta.corregida
    assert (await _etiqueta(p.id)).correcta is False


async def test_b2_13_parcial_con_la_misma_promesa_aprueba(institucion, make_user, llm_falso):
    p = await _evaluar_parcial(
        institucion, make_user, llm_falso,
        lambda fecha: {"tipo": "pendiente", "texto": "Asfaltar en marzo", "fecha_limite": fecha},
    )  # fmt: skip
    prop = await _propuesta(p.id)
    assert prop.estado == EstadoPropuesta.aprobada
    assert (
        prop.correccion["cumplimiento"]["fecha_limite"]
        == (hoy_la_paz() + timedelta(days=15)).isoformat()
    )


async def test_b2_13_bloquea_la_propuesta_antes_que_la_respuesta(institucion, make_user, llm_falso):
    """Lock order propuesta -> respuesta, as a proposal's review takes them (no deadlock)."""
    _, _, r, p = await _con_propuesta(institucion, llm_falso, _evaluacion())
    analista = await make_user()

    async def evaluar():
        async with SessionLocal() as s:
            await respuestas.evaluar(s, analista, r.id, "no_satisface")

    async with SessionLocal() as a:
        await a.get(Propuesta, p.id, with_for_update=True)  # as Validación holds it
        tarea = asyncio.create_task(evaluar())
        await asyncio.sleep(0.5)  # the evaluation is now waiting on a lock
        async with SessionLocal() as c:
            try:
                await c.execute(
                    select(Respuesta.id).where(Respuesta.id == r.id).with_for_update(nowait=True)
                )
                libre = True
            except DBAPIError:
                libre = False
            await c.rollback()
        await a.rollback()
    await tarea
    assert libre, "the evaluation locked the reply before the proposal"
    assert (await _propuesta(p.id)).estado == EstadoPropuesta.corregida
