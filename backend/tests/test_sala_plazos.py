import uuid
from datetime import timedelta

import pytest

from app.core.dates import hoy_la_paz
from app.core.db import SessionLocal
from app.models import Acuerdo, Caso, Compromiso, Demanda, Entidad
from app.models.base import Alcance, Origen, Rol
from app.models.caso import TipoOrigen
from app.models.demanda import EstadoCompromiso
from tests.conftest import codigo_caso, login

HOY = hoy_la_paz()


@pytest.fixture(autouse=True)
def _mismo_dia(monkeypatch):
    """The endpoint reads the day again on each request: pin it, or a run across midnight fails."""
    monkeypatch.setattr("app.api.sala.hoy_la_paz", lambda: HOY)


async def _mundo(institucion):
    """One case of a fresh institution, with points and commitments around today."""
    hoy = HOY
    async with SessionLocal() as s:
        ent = Entidad(nombre=f"VRHR {uuid.uuid4().hex[:6]}", nivel=Alcance.nacional,
                      origen=Origen.manual)  # fmt: skip
        caso = Caso(
            id=uuid.uuid4(), codigo=codigo_caso(), tipo_origen=TipoOrigen.acuerdo,
            titulo="Regantes de prueba", estado="acuerdo", alcance=Alcance.nacional,
            institucion_propietaria_id=institucion.id, origen=Origen.manual,
        )  # fmt: skip
        s.add_all([ent, caso])
        await s.flush()
        ac = Acuerdo(caso_id=caso.id, origen=Origen.manual)
        s.add(ac)
        await s.flush()
        for texto, dias, estado in [
            ("vencido 12", -12, EstadoCompromiso.pendiente),
            ("vencido 3", -3, EstadoCompromiso.incumplido),
            ("vencido cumplido", -5, EstadoCompromiso.cumplido),
            ("hoy", 0, EstadoCompromiso.pendiente),
            ("en 3 dias", 3, EstadoCompromiso.pendiente),
            ("en 10 dias", 10, EstadoCompromiso.pendiente),
        ]:
            s.add(Compromiso(acuerdo_id=ac.id, texto=texto, estado=estado,
                             fecha_limite=hoy + timedelta(days=dias), origen=Origen.manual,
                             entidad_responsable_id=ent.id))  # fmt: skip
        s.add(Demanda(caso_id=caso.id, numero=1, texto="punto vencido 7",
                      plazo=hoy - timedelta(days=7), origen=Origen.manual))  # fmt: skip
        s.add(Demanda(caso_id=caso.id, numero=2, texto="punto en 1 dia",
                      plazo=hoy + timedelta(days=1), origen=Origen.manual))  # fmt: skip
        await s.commit()
        return caso, ent, hoy


async def _plazos(client, make_user, **kw):
    await login(client, (await make_user(Rol.pantalla, **kw)).email)
    r = await client.get("/api/sala/plazos")
    assert r.status_code == 200
    return r.json()


async def test_shape_and_six_days_from_today(client, institucion, make_user):
    _, _, hoy = await _mundo(institucion)
    b = await _plazos(client, make_user)
    assert set(b) == {"hoy", "vencidos", "dias", "riesgo", "actividad"}
    assert b["hoy"] == hoy.isoformat()
    esperadas = [(hoy + timedelta(days=i)).isoformat() for i in range(6)]
    assert [d["fecha"] for d in b["dias"]] == esperadas


async def test_overdue_open_only_oldest_first_with_entity(client, institucion, make_user):
    caso, ent, _ = await _mundo(institucion)
    v = (await _plazos(client, make_user))["vencidos"]
    assert v["total"] == 3
    assert [i["texto"] for i in v["items"]] == ["vencido 12", "punto vencido 7", "vencido 3"]
    primero = v["items"][0]
    assert primero["dias"] == 12 and primero["entidad"] == ent.nombre
    assert primero["caso"] == {"codigo": caso.codigo, "titulo": caso.titulo}


async def test_points_and_commitments_land_on_their_day(client, institucion, make_user):
    await _mundo(institucion)
    dias = (await _plazos(client, make_user))["dias"]
    textos = [[i["texto"] for i in d["items"]] for d in dias]
    assert textos == [["hoy"], ["punto en 1 dia"], [], ["en 3 dias"], [], []]
    assert [d["total"] for d in dias] == [1, 1, 0, 1, 0, 0]
    assert dias[1]["items"][0]["entidad"] is None  # a point without a responsible unit


async def test_other_institution_sees_nothing(client, institucion, make_user):
    await _mundo(institucion)
    async with SessionLocal() as s:
        otra = Entidad(nombre=f"Otra {uuid.uuid4().hex[:6]}", nivel=Alcance.nacional,
                       origen=Origen.manual)  # fmt: skip
        s.add(otra)
        await s.commit()
    b = await _plazos(client, make_user, institucion_id=otra.id)
    assert b["vencidos"] == {"total": 0, "items": []}
    assert all(d["items"] == [] for d in b["dias"])
    assert b["riesgo"] == [] and b["actividad"] == []


async def test_top_risk_is_at_most_three_with_trend(client, institucion, make_user):
    async with SessionLocal() as s:
        for i in range(4):
            s.add(Caso(
                id=uuid.uuid4(), codigo=codigo_caso(), tipo_origen=TipoOrigen.conflicto,
                titulo=f"Riesgo {i}", estado="en_atencion", alcance=Alcance.nacional,
                institucion_propietaria_id=institucion.id, origen=Origen.manual,
                riesgo_manual=0.5 + i / 10,
            ))  # fmt: skip
        await s.commit()
    r = (await _plazos(client, make_user))["riesgo"]
    assert [x["titulo"] for x in r] == ["Riesgo 3", "Riesgo 2", "Riesgo 1"]
    assert set(r[0]) == {"codigo", "titulo", "municipio", "riesgo_nivel", "delta_7d", "motivo"}
    # B3-18: manual priority 0.8 / 0.7 / 0.6 is Crítico / Alto / Alto, never null.
    assert [x["riesgo_nivel"] for x in r] == ["critico", "alto", "alto"]


async def test_last_24h_activity_carries_case_title(client, institucion, make_user):
    caso, _, _ = await _mundo(institucion)
    a = (await _plazos(client, make_user))["actividad"]
    nuevo = next(x for x in a if x["tipo"] == "caso_nuevo")
    assert nuevo["caso"] == {"codigo": caso.codigo, "titulo": caso.titulo}
    assert set(nuevo) == {"tipo", "fecha", "texto", "caso"}


async def test_b4_69_last_24h_is_not_cut_at_twelve_entries(client, institucion, make_user):
    async with SessionLocal() as s:
        for i in range(14):
            s.add(Caso(
                id=uuid.uuid4(), codigo=codigo_caso(), tipo_origen=TipoOrigen.conflicto,
                titulo=f"Nuevo {i}", estado="en_atencion", alcance=Alcance.nacional,
                institucion_propietaria_id=institucion.id, origen=Origen.manual,
            ))  # fmt: skip
        await s.commit()
    a = (await _plazos(client, make_user))["actividad"]
    assert len([x for x in a if x["tipo"] == "caso_nuevo"]) == 14


async def test_b4_01_agenda_does_not_count_the_overdue_point_of_a_closed_case(
    client, institucion, make_user
):
    hoy = HOY
    async with SessionLocal() as s:
        for estado in ("cerrado", "vigilancia"):
            c = Caso(
                id=uuid.uuid4(), codigo=codigo_caso(), tipo_origen=TipoOrigen.conflicto,
                titulo=f"Caso {estado}", estado=estado, alcance=Alcance.nacional,
                institucion_propietaria_id=institucion.id, origen=Origen.manual,
            )  # fmt: skip
            s.add(c)
            await s.flush()
            s.add(Demanda(caso_id=c.id, numero=1, texto=f"punto de caso {estado}",
                          plazo=hoy - timedelta(days=2), origen=Origen.manual))  # fmt: skip
        await s.commit()
    v = (await _plazos(client, make_user))["vencidos"]
    assert v["total"] == 1  # the one of the case under watch stays
    assert [i["texto"] for i in v["items"]] == ["punto de caso vigilancia"]
