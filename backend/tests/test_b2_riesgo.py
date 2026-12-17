"""B2-09 / B2-10: who put the risk in force, and confirming the system's level from the ficha."""

import uuid
from contextlib import asynccontextmanager

import pytest
from sqlalchemy import select

from app.core.db import SessionLocal
from app.models import (
    AprobacionAutomatica,
    Auditoria,
    Caso,
    Entidad,
    Etiqueta,
    MuestraRevision,
    Propuesta,
    Usuario,
)
from app.models.aprendizaje import FuenteEtiqueta
from app.models.base import Alcance, Origen, Rol
from app.models.propuesta import EstadoPropuesta
from app.services import aprobacion_automatica as aa
from tests.conftest import login
from tests.test_riesgo_automatico import _riesgo, _Siempre
from tests.test_riesgo_caso import _caso

MOTIVO = "El bloqueo ya se levantó ayer."
FORMULA = "El riesgo sale de la fórmula: no hay evaluación para confirmar."


@asynccontextmanager
async def encendida(agente: str, objeto_tipo: str):
    """The type switched on, in a fresh sample window, for one test; the shared row is put back
    after, so the order of the test files does not matter."""
    async with SessionLocal() as s:
        fila = await s.get(AprobacionAutomatica, (agente, objeto_tipo))
        previo = fila and (fila.activa, fila.encendida_por, fila.encendida_at, fila.apagada_motivo)
        await aa.encender(s, agente, objeto_tipo, await aa.usuario_sistema(s))
        await s.commit()
    try:
        yield
    finally:
        async with SessionLocal() as s:
            fila = await s.get(AprobacionAutomatica, (agente, objeto_tipo))
            if previo is None:
                await s.delete(fila)
            else:
                fila.activa, fila.encendida_por, fila.encendida_at, fila.apagada_motivo = previo
            await s.commit()


@pytest.fixture(autouse=True)
async def _riesgo_encendido():
    async with encendida("riesgo", "riesgo_caso"):
        yield


async def _aplicada(caso, nivel="alto", numero=0.62) -> Propuesta:
    async with SessionLocal() as s:
        p = await _riesgo(s, caso, nivel, numero)
        assert await aa.intentar(s, p, _Siempre())  # applied and in the sample
        await s.commit()
        return p


async def _pendiente(caso, nivel="alto", numero=0.62) -> Propuesta:
    async with SessionLocal() as s:
        p = await _riesgo(s, caso, nivel, numero)
        await s.commit()
        return p


async def _nombrado(make_user, nombre: str) -> Usuario:
    u = await make_user(Rol.analista)
    async with SessionLocal() as s:
        (await s.get(Usuario, u.id)).nombre = nombre
        await s.commit()
    return u


async def _confirmar(client, caso):
    return await client.post(f"/api/casos/{caso.id}/riesgo/confirmar")


async def _confirmaciones(s, p) -> list[Auditoria]:
    return list(
        await s.scalars(
            select(Auditoria).where(
                Auditoria.accion == "confirmar_aplicado",
                Auditoria.objeto_tipo == "propuesta",
                Auditoria.objeto_id == str(p.id),
            )
        )
    )


async def test_ficha_says_who_validated_the_risk(client, institucion, make_user):
    """B2-09: the ficha carries the validator's name and date, never a nameless «analista»."""
    analista = await make_user(Rol.analista)
    await login(client, analista.email)
    formula = await _caso(institucion)
    body = (await client.get(f"/api/casos/{formula.id}")).json()
    assert body["riesgo"]["estado"] == "formula"
    assert (body["riesgo_aplicado_por_sistema"], body["riesgo_validado_por"]) == (False, None)

    sistema = await _caso(institucion)
    await _aplicada(sistema)
    body = (await client.get(f"/api/casos/{sistema.id}")).json()
    assert body["riesgo_aplicado_por_sistema"] is True
    assert (body["riesgo_validado_por"], body["riesgo_validado_at"]) == (None, None)

    persona = await _caso(institucion)
    p = await _pendiente(persona)
    assert (await client.post(f"/api/propuestas/{p.id}/aprobar")).status_code == 200
    body = (await client.get(f"/api/casos/{persona.id}")).json()
    assert body["riesgo_aplicado_por_sistema"] is False
    assert body["riesgo_validado_por"] == analista.nombre
    assert body["riesgo_validado_at"]


async def test_confirm_system_risk(client, institucion, make_user):
    """B2-10: confirming the system's level labels it right, closes its sample, audits."""
    analista = await _nombrado(make_user, "Ana Confirma")
    caso = await _caso(institucion)
    p = await _aplicada(caso, "bajo", 0.2)
    await login(client, analista.email)
    r = await _confirmar(client, caso)
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["riesgo_aplicado_por_sistema"] is False
    assert body["riesgo_validado_por"] == "Ana Confirma" and body["riesgo_validado_at"]
    async with SessionLocal() as s:
        q = await s.get(Propuesta, p.id)
        e = await s.scalar(select(Etiqueta).where(Etiqueta.propuesta_id == p.id))
        m = await s.get(MuestraRevision, p.id)
        audits = await _confirmaciones(s, p)
        k = await s.get(Caso, caso.id)
    assert (q.estado, q.aprobada_por_sistema) == (EstadoPropuesta.aprobada, True)
    assert (e.fuente, e.correcta) == (FuenteEtiqueta.analista, True)
    assert e.detalle == {"confirmada": True}
    assert (m.revisada, m.acierto, m.revisor_id) == (True, True, analista.id)
    assert [a.usuario_id for a in audits] == [analista.id]
    assert (k.riesgo_nivel, k.riesgo_estado) == ("bajo", "validado")

    r = await _confirmar(client, caso)
    assert (r.status_code, r.json()["detail"]) == (409, "Ya fue validado.")


async def test_a_sample_judged_right_counts_as_validated(client, institucion, make_user):
    """B2-18 round 1: the shared `validado_por` names who judged the sample right; nothing is
    left to confirm."""
    revisor = await _nombrado(make_user, "Mara Muestra")
    caso = await _caso(institucion)
    p = await _aplicada(caso)
    async with SessionLocal() as s:
        await aa.revisar_muestra(s, p.id, True, await s.get(Usuario, revisor.id))
        await s.commit()
    await login(client, revisor.email)
    body = (await client.get(f"/api/casos/{caso.id}")).json()
    assert body["riesgo_aplicado_por_sistema"] is False
    assert body["riesgo_validado_por"] == "Mara Muestra" and body["riesgo_validado_at"]


async def test_confirm_pending_risk_approves_it_as_the_person(client, institucion, make_user):
    analista = await make_user(Rol.analista)
    caso = await _caso(institucion)
    p = await _pendiente(caso, "alto")
    await login(client, analista.email)
    r = await _confirmar(client, caso)
    assert r.status_code == 200, r.text
    assert r.json()["riesgo_validado_por"] == analista.nombre
    async with SessionLocal() as s:
        q = await s.get(Propuesta, p.id)
        k = await s.get(Caso, caso.id)
    assert (q.estado, q.aprobada_por_sistema, q.revisor_id) == (
        EstadoPropuesta.aprobada, False, analista.id,
    )  # fmt: skip
    assert (k.riesgo_nivel_validado, k.riesgo_estado) == ("alto", "validado")
    r = await _confirmar(client, caso)  # a person's decision is not confirmed again
    assert (r.status_code, r.json()["detail"]) == (409, "Ya fue validado.")


async def test_confirm_formula_risk_is_409(client, institucion, make_user):
    analista = await make_user(Rol.analista)
    caso = await _caso(institucion)
    await login(client, analista.email)
    r = await _confirmar(client, caso)
    assert (r.status_code, r.json()["detail"]) == (409, FORMULA)


async def test_confirm_scope_and_roles(client, institucion, make_user):
    caso = await _caso(institucion)
    p = await _aplicada(caso)
    autoridad = await make_user(Rol.autoridad)
    await login(client, autoridad.email)
    assert (await _confirmar(client, caso)).status_code == 403
    async with SessionLocal() as s:  # rule 8: another institution's analyst does not see it
        otra = Entidad(nombre=f"Otra {uuid.uuid4().hex[:6]}", nivel=Alcance.nacional,
                       origen=Origen.manual)  # fmt: skip
        s.add(otra)
        await s.commit()
    ajeno = await make_user(Rol.analista, institucion_id=otra.id)
    await login(client, ajeno.email)
    assert (await _confirmar(client, caso)).status_code == 404
    async with SessionLocal() as s:
        assert await _confirmaciones(s, p) == []


async def test_correct_after_confirm_keeps_the_decision(client, institucion, make_user):
    """Once a person confirmed it, a correction changes the level only: no agent label."""
    analista = await make_user(Rol.analista)
    otro = await _nombrado(make_user, "Otro Analista")
    caso = await _caso(institucion)
    p = await _aplicada(caso, "alto")
    await login(client, analista.email)
    assert (await _confirmar(client, caso)).status_code == 200
    await login(client, otro.email)
    r = await client.patch(
        f"/api/casos/{caso.id}/riesgo-nivel", json={"nivel": "bajo", "motivo": MOTIVO}
    )
    assert r.status_code == 200, r.text
    assert r.json()["riesgo_validado_por"] == "Otro Analista"  # the level in force is theirs
    async with SessionLocal() as s:
        q = await s.get(Propuesta, p.id)
        e = await s.scalar(select(Etiqueta).where(Etiqueta.propuesta_id == p.id))
        k = await s.get(Caso, caso.id)
    assert q.estado == EstadoPropuesta.aprobada
    assert (e.correcta, e.detalle) == (True, {"confirmada": True})
    assert (k.riesgo_nivel, k.riesgo_estado) == ("bajo", "validado")


async def test_confirm_route_takes_a_system_cause_tree(client, institucion, make_user):
    """The shared building block: `POST /api/propuestas/{id}/confirmar` for an applied tree."""
    analista = await make_user(Rol.analista)
    caso = await _caso(institucion)
    async with SessionLocal() as s:
        p = Propuesta(
            agente="arbol_causas", objeto_tipo="arbol_causas_caso", objeto_id=caso.id,
            version_prompt="prompt_v1", contenido={"problema": "x", "causas": []},
            estado=EstadoPropuesta.aprobada, aprobada_por_sistema=True,
            revisor_id=(await aa.usuario_sistema(s)).id,
        )  # fmt: skip
        s.add(p)
        await s.flush()  # the tree in force on the case is this one
        (await s.get(Caso, caso.id)).arbol_causas = {"problema": "x", "causas": [],
                                                     "propuesta_id": str(p.id)}  # fmt: skip
        await s.commit()
    await login(client, analista.email)
    r = await client.post(f"/api/propuestas/{p.id}/confirmar")
    assert r.status_code == 200, r.text
    async with SessionLocal() as s:
        assert [a.usuario_id for a in await _confirmaciones(s, p)] == [analista.id]
        e = await s.scalar(select(Etiqueta).where(Etiqueta.propuesta_id == p.id))
    assert (e.correcta, e.detalle) == (True, {"confirmada": True})
    r = await client.post(f"/api/propuestas/{p.id}/confirmar")
    assert (r.status_code, r.json()["detail"]) == (409, "Ya fue validado.")
