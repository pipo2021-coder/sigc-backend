import uuid
from datetime import timedelta

import pytest
from sqlalchemy import select

from app.core.dates import hoy_la_paz
from app.core.db import SessionLocal
from app.models import Acuerdo, Caso, CasoActor, Compromiso, Entidad, Organizacion, Seguimiento
from app.models.base import Alcance, Calidad, Origen, Rol
from app.models.caso import RolActor, TipoOrigen
from app.models.demanda import EstadoCompromiso
from tests.conftest import codigo_caso, login

HOY = hoy_la_paz()  # the app's day: the container's UTC date is already tomorrow after 20:00


@pytest.fixture(autouse=True)
def _mismo_dia(monkeypatch):
    """The endpoint reads the day again on each request: pin it, or a run across midnight fails."""
    monkeypatch.setattr("app.api.sala.hoy_la_paz", lambda: HOY)


async def _mundo(institucion):
    async with SessionLocal() as s:
        c = Caso(
            id=uuid.uuid4(), codigo=codigo_caso(), tipo_origen=TipoOrigen.conflicto,
            titulo="Caso sala", estado="en_atencion", alcance=Alcance.nacional,
            institucion_propietaria_id=institucion.id, origen=Origen.simat,
            calidad=Calidad.original,
        )  # fmt: skip
        org = Organizacion(nombre_normalizado=f"Org {uuid.uuid4().hex[:6]}", origen=Origen.manual)
        ent = Entidad(nombre=f"Unidad {uuid.uuid4().hex[:6]}", nivel=Alcance.nacional,
                      origen=Origen.manual)  # fmt: skip
        s.add_all([c, org, ent])
        await s.flush()
        ac = Acuerdo(caso_id=c.id, origen=Origen.manual)
        s.add_all([ac, CasoActor(caso_id=c.id, organizacion_id=org.id, rol=RolActor.demandante)])
        s.add_all(
            Seguimiento(caso_id=c.id, fecha=HOY - timedelta(days=i), situacion=f"S{i}",
                        origen=Origen.manual)
            for i in range(8)
        )  # fmt: skip
        await s.flush()
        for texto, dias, estado in [
            ("vencido pend", 3, EstadoCompromiso.pendiente),
            ("vencido incum", 9, EstadoCompromiso.incumplido),
            ("vencido cumplido", 5, EstadoCompromiso.cumplido),
            ("futuro", -4, EstadoCompromiso.pendiente),
        ]:
            s.add(Compromiso(acuerdo_id=ac.id, texto=texto, estado=estado,
                             fecha_limite=HOY - timedelta(days=dias), origen=Origen.manual,
                             entidad_responsable_id=ent.id))  # fmt: skip
        await s.commit()
        return c, org, ent


async def _ver(client, make_user, caso, rol=Rol.pantalla, **kw):
    await login(client, (await make_user(rol, **kw)).email)
    return await client.get(f"/api/sala/caso/{caso.id}")


async def test_pantalla_gets_reduced_ficha_without_actors_or_sources(
    client, institucion, make_user
):
    caso, org, _ = await _mundo(institucion)
    r = await _ver(client, make_user, caso)
    assert r.status_code == 200
    b = r.json()
    assert set(b) == {"id", "codigo", "titulo", "fase", "estado", "municipio", "organizacion",
                      "seguimientos", "compromisos_vencidos", "arbol_causas",
                      "arbol_por_sistema"}  # fmt: skip
    assert b["arbol_por_sistema"] is False
    assert b["organizacion"] == org.nombre_normalizado and b["codigo"] == caso.codigo
    assert [x["situacion"] for x in b["seguimientos"]] == [f"S{i}" for i in range(6)]
    assert set(b["seguimientos"][0]) == {"fecha", "situacion", "fase"}


async def test_overdue_commitments_only(client, institucion, make_user):
    caso, _, ent = await _mundo(institucion)
    b = (await _ver(client, make_user, caso)).json()
    assert [c["texto"] for c in b["compromisos_vencidos"]] == ["vencido incum", "vencido pend"]
    assert b["compromisos_vencidos"][0]["entidad"] == ent.nombre


async def test_other_institution_404(client, institucion, make_user):
    caso, _, _ = await _mundo(institucion)
    async with SessionLocal() as s:
        otra = Entidad(nombre=f"Otra {uuid.uuid4().hex[:6]}", nivel=Alcance.nacional,
                       origen=Origen.manual)  # fmt: skip
        s.add(otra)
        await s.commit()
    r = await _ver(client, make_user, caso, institucion_id=otra.id)
    assert r.status_code == 404


async def test_overdue_uses_effective_deadline_like_hoy_and_tv3(client, institucion, make_user):
    caso, _, _ = await _mundo(institucion)
    async with SessionLocal() as s:
        ac = await s.scalar(select(Acuerdo).where(Acuerdo.caso_id == caso.id))
        s.add_all([
            Compromiso(acuerdo_id=ac.id, texto="interno vencido", estado=EstadoCompromiso.pendiente,
                       fecha_limite=HOY + timedelta(days=5), plazo_interno=HOY - timedelta(days=1),
                       origen=Origen.manual),
            Compromiso(acuerdo_id=ac.id, texto="interno futuro", estado=EstadoCompromiso.pendiente,
                       fecha_limite=HOY - timedelta(days=5), plazo_interno=HOY + timedelta(days=2),
                       origen=Origen.manual),
        ])  # fmt: skip
        await s.commit()
    b = (await _ver(client, make_user, caso)).json()
    por_texto = {c["texto"]: c["fecha_limite"] for c in b["compromisos_vencidos"]}
    assert "interno futuro" not in por_texto
    assert por_texto["interno vencido"] == (HOY - timedelta(days=1)).isoformat()


async def test_b4_66_tree_the_system_applied_and_nobody_reviewed_is_marked(
    client, institucion, make_user
):
    from app.models import Propuesta  # noqa: PLC0415

    caso, _, _ = await _mundo(institucion)
    async with SessionLocal() as s:
        p = Propuesta(agente="arbol_causas", objeto_tipo="arbol_causas", objeto_id=caso.id,
                      estado="aprobada", aprobada_por_sistema=True, contenido={})  # fmt: skip
        s.add(p)
        await s.flush()
        c = await s.get(Caso, caso.id)
        c.arbol_causas = {"problema": "Falta de agua", "causas": [], "fecha": "2026-11-01",
                          "propuesta_id": str(p.id)}  # fmt: skip
        await s.commit()
    b = (await _ver(client, make_user, caso)).json()
    assert b["arbol_causas"]["problema"] == "Falta de agua"
    assert b["arbol_por_sistema"] is True


async def test_rev_closed_case_pinned_on_tv3_lists_no_overdue_and_says_it_is_closed(
    client, institucion, make_user
):
    caso, _, _ = await _mundo(institucion)
    async with SessionLocal() as s:
        c = await s.get(Caso, caso.id)
        c.estado = "cerrado"
        await s.commit()
    b = (await _ver(client, make_user, caso)).json()
    assert b["estado"] == "cerrado"
    assert b["compromisos_vencidos"] == []  # ruling 1: nothing of a closed case is overdue
