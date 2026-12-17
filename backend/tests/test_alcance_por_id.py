"""B1-04: deciding a proposal by id checks the same scope as the inbox (rule 8, roles, versions)."""

import random
import uuid

import pytest
from sqlalchemy import delete

from app.agents.normalizer import config as normalizer_config
from app.core.config import settings
from app.core.db import SessionLocal, engine
from app.models import AprobacionAutomatica, Entidad, MuestraRevision, Propuesta
from app.models.base import Alcance, Origen, Rol
from app.models.propuesta import EstadoPropuesta
from app.services import aprobacion_automatica as aa
from tests.conftest import login

MOTIVO = "No corresponde al caso"
NO_ENCONTRADA = {"status": 404, "detail": "Propuesta no encontrada."}
RETIRADA = "version_retirada"  # in no live-version list


class _Siempre(random.Random):
    """Always draws the proposal into the sample."""

    def random(self):
        return 0.0


@pytest.fixture(autouse=True)
async def sin_interruptores():
    await engine.dispose()  # migration tests recreate enum types: drop stale pooled OIDs
    yield
    async with SessionLocal() as s:  # a sample answer may switch a type off: not for others
        await s.execute(delete(AprobacionAutomatica))
        await s.commit()


@pytest.fixture
def duena(institucion, monkeypatch):
    monkeypatch.setattr(settings, "admin_institucion", institucion.nombre)
    return institucion


async def _propuesta(**campos) -> Propuesta:
    async with SessionLocal() as s:
        p = Propuesta(contenido={}, **campos)
        s.add(p)
        await s.commit()
        return p


def _org(version=normalizer_config.VERSION) -> dict:
    nombre = f"ORG {uuid.uuid4().hex[:8]}"
    return dict(
        agente="normalizer", version_prompt=version, objeto_tipo="organizacion", confianza=0.95,
        contenido={"nombre_normalizado": nombre, "alias": [], "casos": []},
    )  # fmt: skip


async def _aplicada_en_muestra(version=normalizer_config.VERSION) -> Propuesta:
    """An organization the system applied and drew into the sample (SIMAT owner's, rule 8)."""
    async with SessionLocal() as s:
        p = Propuesta(**_org(version))
        s.add(p)
        await s.flush()
        assert await aa.intentar(s, p, _Siempre())
        await s.commit()
        return p


async def _estado(pid) -> EstadoPropuesta:
    async with SessionLocal() as s:
        return (await s.get(Propuesta, pid)).estado


async def _otra_institucion() -> Entidad:
    async with SessionLocal() as s:
        otra = Entidad(
            nombre=f"Otra {uuid.uuid4().hex[:6]}", nivel=Alcance.nacional, origen=Origen.manual
        )
        s.add(otra)
        await s.commit()
        return otra


async def _como(client, make_user, rol, **extra):
    u = await make_user(rol, **extra)
    await login(client, u.email)
    return u


async def _en_la_muestra(client) -> set[str]:
    return {i["propuesta_id"] for i in (await client.get("/api/aprendizaje/muestra")).json()}


def _punto(**extra):
    return dict(
        agente="normalizer", version_prompt=normalizer_config.VERSION,
        objeto_tipo="staging_simat_punto", objeto_id=uuid.uuid4(), **extra,
    )  # fmt: skip


async def test_other_institution_cannot_reject_a_normalizer_proposal(client, make_user):
    p = await _propuesta(**_punto())
    await _como(client, make_user, Rol.analista)  # not the SIMAT owner
    r = await client.post(f"/api/propuestas/{p.id}/rechazar", json={})
    assert r.status_code == 404
    assert await _estado(p.id) == EstadoPropuesta.pendiente


async def test_only_admin_decides_a_detector_filter(client, make_user, duena):
    p = await _propuesta(agente="detector", objeto_tipo="filtro_detector")
    await _como(client, make_user, Rol.analista)
    assert (await client.post(f"/api/propuestas/{p.id}/rechazar", json={})).status_code == 404
    assert await _estado(p.id) == EstadoPropuesta.pendiente
    await _como(client, make_user, Rol.admin)
    assert (await client.post(f"/api/propuestas/{p.id}/rechazar", json={})).status_code == 200
    assert await _estado(p.id) == EstadoPropuesta.rechazada


async def test_proposal_of_a_retired_prompt_is_not_decided(client, make_user, duena):
    p = await _propuesta(agente="detector", version_prompt=RETIRADA, objeto_tipo="caso_codice")
    await _como(client, make_user, Rol.analista)
    assert (await client.post(f"/api/propuestas/{p.id}/aprobar")).status_code == 404
    assert (await client.post(f"/api/propuestas/{p.id}/rechazar", json={})).status_code == 404
    assert await _estado(p.id) == EstadoPropuesta.pendiente


async def test_other_institution_cannot_check_sample_revert_or_confirm(client, make_user, duena):
    org = await _aplicada_en_muestra()
    punto = await _propuesta(**_punto())  # a type the old check let anybody through
    async with SessionLocal() as s:
        s.add(MuestraRevision(propuesta_id=punto.id))
        await s.commit()
    otra = await _otra_institucion()
    await _como(client, make_user, Rol.analista, institucion_id=otra.id)
    try:
        for p in (org, punto):
            muestra = f"/api/aprendizaje/muestra/{p.id}"
            r = await client.post(muestra, json={"acierto": False, "motivo": MOTIVO})
            assert r.status_code == 404, (p.objeto_tipo, r.text)
            r = await client.post(f"/api/propuestas/{p.id}/revertir", json={"motivo": MOTIVO})
            assert r.status_code == 404, (p.objeto_tipo, r.text)
            r = await client.post(f"/api/propuestas/{p.id}/confirmar")
            assert r.status_code == 404, (p.objeto_tipo, r.text)
        assert await _estado(org.id) == EstadoPropuesta.aprobada
        async with SessionLocal() as s:
            assert not (await s.get(MuestraRevision, punto.id)).revisada
    finally:
        async with SessionLocal() as s:  # open sample rows: not for other tests' lists
            ids = (org.id, punto.id)
            await s.execute(delete(MuestraRevision).where(MuestraRevision.propuesta_id.in_(ids)))
            await s.execute(delete(Propuesta).where(Propuesta.id == punto.id))
            await s.commit()


async def test_system_applied_proposal_of_a_retired_version_stays_correctable(
    client, make_user, duena
):
    """Rule 1: what the system applied is reviewed and reverted whatever version made it."""
    en_muestra, a_revertir = (
        await _aplicada_en_muestra(RETIRADA),
        await _aplicada_en_muestra(RETIRADA),
    )
    await _como(client, make_user, Rol.analista)
    assert {str(en_muestra.id), str(a_revertir.id)} <= await _en_la_muestra(client)
    r = await client.post(f"/api/aprendizaje/muestra/{en_muestra.id}", json={"acierto": True})
    assert r.status_code == 200, r.text
    r = await client.post(f"/api/propuestas/{a_revertir.id}/revertir", json={"motivo": MOTIVO})
    assert r.status_code == 200, r.text
    assert await _estado(a_revertir.id) == EstadoPropuesta.rechazada


async def test_batch_answers_404_for_an_out_of_scope_id_and_goes_on(client, make_user, duena):
    async with SessionLocal() as s:
        vieja, vigente = Propuesta(**_org(RETIRADA)), Propuesta(**_org())
        s.add_all([vieja, vigente])
        await s.commit()
    await _como(client, make_user, Rol.analista)
    ids = [str(vieja.id), str(vigente.id)]
    r = await client.post("/api/propuestas/lote/aprobar", json={"ids": ids})
    assert r.status_code == 200
    assert r.json() == {
        "resultados": [
            {"id": str(vieja.id), "error": NO_ENCONTRADA},
            {"id": str(vigente.id), "estado": "aprobada"},
        ],
        "aprobadas": 1,
    }
    assert await _estado(vieja.id) == EstadoPropuesta.pendiente


async def test_sample_lists_only_what_the_analyst_may_answer(client, make_user, duena):
    p = await _propuesta(agente="detector", objeto_tipo="filtro_detector")
    async with SessionLocal() as s:
        s.add(MuestraRevision(propuesta_id=p.id))
        await s.commit()
    try:
        await _como(client, make_user, Rol.analista)
        assert str(p.id) not in await _en_la_muestra(client)
        r = await client.post(f"/api/aprendizaje/muestra/{p.id}", json={"acierto": True})
        assert r.status_code == 404
        await _como(client, make_user, Rol.admin)
        assert str(p.id) in await _en_la_muestra(client)
    finally:
        async with SessionLocal() as s:
            await s.execute(delete(MuestraRevision).where(MuestraRevision.propuesta_id == p.id))
            await s.execute(delete(Propuesta).where(Propuesta.id == p.id))
            await s.commit()
