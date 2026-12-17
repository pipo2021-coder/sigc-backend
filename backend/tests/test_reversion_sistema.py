"""B1-12: only a person's later edit blocks undoing what the system applied; the system's own
later edits and an analyst's validation (only `calidad`) do not, but a system evaluation that
depends on the undone rows does."""

import uuid

import pytest
from sqlalchemy import select

from app.agents.detector.agent import PROMPT_VERSION as DETECTOR_VERSION
from app.core.context import user_id_var
from app.core.db import SessionLocal
from app.models import (
    BorradorRespuesta,
    Caso,
    Demanda,
    Documento,
    Evento,
    Propuesta,
    Respuesta,
    Seguimiento,
)
from app.models.base import Calidad, Origen, Rol
from app.models.propuesta import EstadoPropuesta
from app.services import aprobacion_automatica as aa
from app.services.propuestas import RevisionError
from tests.test_aprobacion_automatica import _caso as _caso_aa
from tests.test_aprobacion_automatica import (  # noqa: F401 (fixture)
    _clasificacion_aprobada,
    _riesgo,
    _Siempre,
    tipos_apagados,
)
from tests.test_asignacion import _caso as _caso_existente
from tests.test_medios_detector import (  # noqa: F401 (fixtures)
    _detectar,
    _evento_de,
    _noticia,
    _propuestas,
    _salida,
    duena,
    llm_falso,
    notas_frescas,
)

PERSONA = (
    "Una persona editó después un registro creado por este cambio; revíselo a mano en la ficha."
)
EVALUADO = (
    "El sistema ya evaluó lo que trajo este cambio; no se puede deshacer solo. Corrija la "
    "evaluación desde la ficha del caso."
)


async def _sistema() -> uuid.UUID:
    async with SessionLocal() as s:
        u = await aa.usuario_sistema(s)
        await s.commit()
        return u.id


async def _editar_demanda(caso_id, usuario_id) -> None:
    token = user_id_var.set(usuario_id)  # the ORM audits the edit under this user
    try:
        async with SessionLocal() as s:
            d = await s.scalar(select(Demanda).where(Demanda.caso_id == caso_id))
            d.texto = "Agua potable para el distrito 4"
            await s.commit()
    finally:
        user_id_var.reset(token)


async def _revertir(p, analista) -> None:
    async with SessionLocal() as s:
        await aa.revertir_manual(s, await s.get(Propuesta, p.id), analista, "No era.")
        await s.commit()


async def _demandas(caso_id) -> list[Demanda]:
    async with SessionLocal() as s:
        return list(await s.scalars(select(Demanda).where(Demanda.caso_id == caso_id)))


async def test_a_later_system_edit_does_not_block_the_undo(institucion, make_user):
    analista = await make_user(Rol.analista)
    caso, p, *_ = await _clasificacion_aprobada(institucion)
    await _editar_demanda(caso.id, await _sistema())
    await _revertir(p, analista)
    assert await _demandas(caso.id) == []


async def test_a_persons_later_edit_blocks_the_undo(institucion, make_user):
    analista = await make_user(Rol.analista)
    caso, p, *_ = await _clasificacion_aprobada(institucion)
    await _editar_demanda(caso.id, analista.id)
    with pytest.raises(RevisionError) as e:
        await _revertir(p, analista)
    assert (e.value.status_code, e.value.detail) == (409, PERSONA)
    assert len(await _demandas(caso.id)) == 1


async def test_undo_after_a_right_sample_still_works(institucion, make_user):
    analista = await make_user(Rol.analista)
    caso, p, *_ = await _clasificacion_aprobada(institucion)
    async with SessionLocal() as s:
        await aa.revisar_muestra(s, p.id, True, analista)
        await s.commit()
    [d] = await _demandas(caso.id)
    assert d.calidad == Calidad.validado  # the analyst's validation is in place
    await _revertir(p, analista)
    assert await _demandas(caso.id) == []


async def test_undo_a_press_fact_after_confirming_it(duena, llm_falso, make_user):  # noqa: F811
    analista = await make_user(Rol.analista)
    llm_falso(_salida())
    n = await _noticia()
    await _detectar(n)
    [p] = await _propuestas(duena)
    assert p.aprobada_por_sistema
    async with SessionLocal() as s:
        await aa.confirmar(s, await s.get(Propuesta, p.id), analista)
        await s.commit()
    evento = await _evento_de(n)
    assert evento.calidad == Calidad.validado
    await _revertir(p, analista)
    async with SessionLocal() as s:
        assert await s.get(Evento, evento.id) is None
        assert (await s.get(Propuesta, p.id)).estado == EstadoPropuesta.rechazada


async def _reactivacion(duena):  # noqa: F811
    """A reply joined to a case by the system (a reactivacion_caso): it makes a seguimiento."""
    caso, demanda, _ = await _caso_existente(duena, estado="vigilancia")
    async with SessionLocal() as s:
        doc = Documento(tipo="respuesta", archivo_path="x", sha256=uuid.uuid4().hex * 2)
        s.add(doc)
        await s.flush()
        original = {
            "fuente": "codice2", "nur": None, "fecha": "2026-03-01 10:00:00",
            "escaneo": {"documento_ids": [str(doc.id)]},
            "deteccion": {"tipo": "respuesta", "confianza": 0.9, "justificacion": "Responde.",
                          "puntos": []},
        }  # fmt: skip
        reactivacion = Propuesta(
            agente="detector", version_prompt=DETECTOR_VERSION, objeto_tipo="reactivacion_caso",
            objeto_id=caso.id, confianza=0.9, justificacion="Mismo caso.",
            contenido={"fuente": "codice2", "caso_destino": str(caso.id), "motivo": "municipio",
                       "deteccion_original": original},
        )  # fmt: skip
        s.add(reactivacion)
        await s.flush()
        assert await aa.intentar(s, reactivacion, _Siempre())
        await s.commit()
        seg = await s.scalar(
            select(Seguimiento).where(
                Seguimiento.caso_id == caso.id, Seguimiento.documento_id == doc.id
            )
        )
    return caso, demanda, doc, reactivacion, seg


async def _sigue_aplicada(reactivacion, seg) -> None:
    async with SessionLocal() as s:  # refused before any change
        assert await s.get(Seguimiento, seg.id) is not None
        p = await s.get(Propuesta, reactivacion.id)
        assert p.estado == EstadoPropuesta.aprobada


async def test_undo_a_reactivation_the_evaluator_then_evaluated_is_409(duena, make_user):  # noqa: F811
    """The real B1-12 case: the Evaluador's verdict on the seguimiento, applied by the system
    too, converted a reply; undoing the reactivation would leave it dangling."""
    analista = await make_user(Rol.analista)
    caso, demanda, doc, reactivacion, seg = await _reactivacion(duena)
    async with SessionLocal() as s:
        evaluacion = Propuesta(
            agente="evaluador", objeto_tipo="evaluacion_seguimiento", objeto_id=seg.id,
            confianza=0.9, justificacion="Atiende en parte.",
            contenido={"caso_id": str(caso.id), "resultado": "parcial", "confianza": 0.9,
                       "justificacion": "Atiende en parte.",
                       "puntos": [{"demanda_id": str(demanda.id), "estado": "parcial"}]},
        )  # fmt: skip
        s.add(evaluacion)
        await s.flush()
        assert await aa.intentar(s, evaluacion, _Siempre())
        await s.commit()
    with pytest.raises(RevisionError) as e:
        await _revertir(reactivacion, analista)
    assert (e.value.status_code, e.value.detail) == (409, EVALUADO)
    await _sigue_aplicada(reactivacion, seg)
    async with SessionLocal() as s:
        assert (await s.get(Propuesta, evaluacion.id)).estado == EstadoPropuesta.aprobada
        assert await s.scalar(select(Respuesta.id).where(Respuesta.documento_id == doc.id))


async def test_a_reply_the_system_converted_from_its_document_blocks_the_undo(
    duena,  # noqa: F811
    make_user,
):
    analista = await make_user(Rol.analista)
    _, demanda, doc, reactivacion, seg = await _reactivacion(duena)
    sistema = await _sistema()
    async with SessionLocal() as s:
        evaluacion = {"resultado": "parcial", "usuario_id": str(sistema), "convertida": True,
                      "propuesta_id": str(uuid.uuid4())}  # fmt: skip
        s.add(Respuesta(demanda_id=demanda.id, documento_id=doc.id, origen=Origen.codice,
                        evaluacion=evaluacion))  # fmt: skip
        await s.commit()
    with pytest.raises(RevisionError) as e:
        await _revertir(reactivacion, analista)
    assert (e.value.status_code, e.value.detail) == (409, EVALUADO)
    await _sigue_aplicada(reactivacion, seg)


async def test_undo_restores_the_calidad_of_an_updated_row(institucion, make_user):
    """Rule 7: a right sample validated the case the risk proposal updated; once undone, the
    restored values were never validated by anyone."""
    analista = await make_user(Rol.analista)
    async with SessionLocal() as s:
        caso = await _caso_aa(s, institucion)
        antes = caso.calidad
        p = await _riesgo(s, caso, "medio", 0.45)
        assert await aa.intentar(s, p, _Siempre())
        await s.commit()
    async with SessionLocal() as s:
        await aa.revisar_muestra(s, p.id, True, analista)
        await s.commit()
    async with SessionLocal() as s:
        assert (await s.get(Caso, caso.id)).calidad == Calidad.validado != antes
    await _revertir(p, analista)
    async with SessionLocal() as s:
        assert (await s.get(Caso, caso.id)).calidad == antes


async def test_a_persons_calidad_change_that_is_not_a_validation_blocks(institucion, make_user):
    analista = await make_user(Rol.analista)
    caso, p, *_ = await _clasificacion_aprobada(institucion)
    token = user_id_var.set(analista.id)
    try:
        async with SessionLocal() as s:
            d = await s.scalar(select(Demanda).where(Demanda.caso_id == caso.id))
            d.calidad = Calidad.corregido_ia
            await s.commit()
    finally:
        user_id_var.reset(token)
    with pytest.raises(RevisionError) as e:
        await _revertir(p, analista)
    assert (e.value.status_code, e.value.detail) == (409, PERSONA)


async def test_a_units_draft_reply_on_a_created_demand_blocks_the_undo(institucion, make_user):
    analista = await make_user(Rol.analista)
    caso, p, *_ = await _clasificacion_aprobada(institucion)
    async with SessionLocal() as s:  # cascades with the demand: a person's work
        d = await s.scalar(select(Demanda).where(Demanda.caso_id == caso.id))
        doc = Documento(tipo="respuesta", archivo_path="x", sha256=uuid.uuid4().hex * 2)
        s.add(doc)
        await s.flush()
        s.add(BorradorRespuesta(demanda_id=d.id, entidad_id=institucion.id,
                                autor_id=analista.id, documento_id=doc.id))  # fmt: skip
        await s.commit()
    with pytest.raises(RevisionError) as e:
        await _revertir(p, analista)
    assert (e.value.status_code, e.value.detail) == (409, PERSONA)
    assert len(await _demandas(caso.id)) == 1
