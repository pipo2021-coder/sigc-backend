"""Task R1: the risk agent's level applies at once, as the system user; the analyst corrects."""

import random
from datetime import UTC, datetime

from sqlalchemy import func, select

from app.api.propuestas import filtro_bandeja
from app.core.db import SessionLocal
from app.models import Alerta, AprobacionAutomatica, Auditoria, Caso, MuestraRevision, Propuesta
from app.models.alerta import NivelAlerta, TipoAlerta
from app.models.base import Rol
from app.models.propuesta import EstadoPropuesta
from app.services import aprobacion_automatica as aa
from app.services import riesgo_caso
from tests.conftest import login
from tests.test_riesgo_caso import _caso, _contenido


class _Siempre(random.Random):
    def random(self):
        return 0.0  # always draws the proposal into the sample


async def _riesgo(s, caso, nivel="bajo", numero=0.2, **extra) -> Propuesta:
    p = Propuesta(
        agente="riesgo", objeto_tipo="riesgo_caso", objeto_id=caso.id, version_prompt="prompt_v1",
        contenido={} if extra.pop("vacio", False) else _contenido(nivel, numero), **extra,
    )  # fmt: skip
    s.add(p)
    await s.flush()
    if p.contenido:
        await riesgo_caso.reflejar(s, p)
    return p


async def _alerta(s, caso_id):
    return await s.scalar(
        select(Alerta).where(Alerta.objeto_id == caso_id, Alerta.tipo == TipoAlerta.riesgo_alto)
    )


async def test_valid_risk_is_applied_without_switch_and_sampled(institucion):
    caso = await _caso(institucion)
    async with SessionLocal() as s:
        assert await s.get(AprobacionAutomatica, ("riesgo", "riesgo_caso")) is None
        p = await _riesgo(s, caso)
        assert await aa.intentar(s, p, _Siempre())
        await s.commit()
    async with SessionLocal() as s:
        p = await s.get(Propuesta, p.id)
        k = await s.get(Caso, caso.id)
        sistema = await aa.usuario_sistema(s)
        muestras = await s.scalar(select(func.count()).where(MuestraRevision.propuesta_id == p.id))
        marca = await s.scalar(
            select(Auditoria).where(
                Auditoria.objeto_id == str(p.id), Auditoria.accion == "aprobar_sistema"
            )
        )
    assert (p.estado, p.aprobada_por_sistema, p.revisor_id) == (
        EstadoPropuesta.aprobada, True, sistema.id,
    )  # fmt: skip
    assert (k.riesgo_estado, k.riesgo_nivel_validado) == ("validado", "bajo")
    assert muestras == 1 and marca.usuario_id == sistema.id


async def test_high_risk_applied_and_alert_only_on_transition(institucion):
    caso = await _caso(institucion)
    async with SessionLocal() as s:
        p = await _riesgo(s, caso, "medio", 0.45)
        assert await aa.intentar(s, p)
        assert await _alerta(s, caso.id) is None
        p = await _riesgo(s, caso, "alto", 0.62)
        assert await aa.intentar(s, p)
        alerta = await _alerta(s, caso.id)
        assert alerta is not None
        alerta.enviada_at = datetime.now(UTC)  # already sent
        await s.flush()
        p = await _riesgo(s, caso, "alto", 0.7)  # stays Alto: no new alert
        assert await aa.intentar(s, p)
        await s.refresh(alerta)
        assert alerta.enviada_at is not None
        p = await _riesgo(s, caso, "critico", 0.7)  # Alto -> Crítico: alerts again (Álvaro)
        assert await aa.intentar(s, p)
        await s.refresh(alerta)
        assert alerta.enviada_at is None and alerta.nivel == NivelAlerta.critica
        k = await s.get(Caso, caso.id)
        assert (k.riesgo_nivel_validado, k.riesgo_estado) == ("critico", "validado")
        await s.rollback()


async def test_invalid_output_stays_requiere_revision(institucion):
    caso = await _caso(institucion)
    async with SessionLocal() as s:
        p = await _riesgo(s, caso, estado=EstadoPropuesta.requiere_revision, vacio=True)
        assert not await aa.intentar(s, p)
        assert p.estado == EstadoPropuesta.requiere_revision and not p.aprobada_por_sistema
        await s.rollback()


async def test_apply_failure_marks_fallo_aplicar(institucion, monkeypatch):
    async def boom(*a, **k):
        raise RuntimeError("no")

    monkeypatch.setattr(riesgo_caso, "aplicar", boom)
    caso = await _caso(institucion)
    async with SessionLocal() as s:
        p = await _riesgo(s, caso)
        assert not await aa.intentar(s, p)
        await s.commit()
    async with SessionLocal() as s:
        p = await s.get(Propuesta, p.id)
    assert p.estado == EstadoPropuesta.requiere_revision and not p.aprobada_por_sistema
    assert p.contenido["revision"] == ["fallo_aplicar"]
    assert p.contenido["calculo"]["nivel"] == "bajo"  # the evaluation itself is kept


async def test_inbox_hides_applied_risk_but_shows_pending_and_review(institucion, make_user):
    analista = await make_user(Rol.analista)
    caso = await _caso(institucion)
    async with SessionLocal() as s:
        aplicada = await _riesgo(s, caso)
        assert await aa.intentar(s, aplicada)
        pendiente = await _riesgo(s, caso)
        revision = await _riesgo(s, caso, estado=EstadoPropuesta.requiere_revision, vacio=True)
        ids = set(
            await s.scalars(
                select(Propuesta.id).where(
                    *await filtro_bandeja(s, analista), Propuesta.objeto_id == caso.id
                )
            )
        )
        await s.rollback()
    assert ids == {pendiente.id, revision.id}


async def test_case_api_says_applied_by_system(client, institucion, make_user):
    analista = await make_user(Rol.analista)
    caso = await _caso(institucion)
    async with SessionLocal() as s:
        p = await _riesgo(s, caso)
        assert await aa.intentar(s, p)
        await s.commit()
        creada = p.created_at
    await login(client, analista.email)
    body = (await client.get(f"/api/casos/{caso.id}")).json()
    assert body["riesgo_aplicado_por_sistema"] is True
    assert datetime.fromisoformat(body["riesgo_evaluado_at"]) == creada
