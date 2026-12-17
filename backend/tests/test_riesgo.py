import uuid
from datetime import timedelta

from sqlalchemy import select

from app.agents.deadlines.agent import run
from app.core.config import settings
from app.core.dates import hoy_la_paz
from app.core.db import SessionLocal
from app.models import Auditoria, Caso, Demanda, Seguimiento
from app.models.base import Alcance, Origen, Rol
from app.models.caso import TipoOrigen
from app.services.asignacion import plazo_sugerido
from app.services.riesgo import (
    Factores,
    calcular,
    explicar,
    piso_fase,
    recalcular_riesgo,
    riesgo_vigente,
)
from tests.conftest import codigo_caso, login


def test_calcular_formula_and_unknown():
    f = Factores(fase=0.4, tendencia=1.0, reactivaciones=3, incumplidos=0, vencidos=1)
    assert round(calcular(f), 3) == 0.543 and not piso_fase(f)
    # The phase is a floor: the weighted sum never takes the risk below it.
    violencia = Factores(0.8, None, 0, 0, 0)
    assert calcular(violencia) == 0.8 and piso_fase(violencia)
    assert calcular(Factores(1.0, 1.0, 3, 0, 1)) == 1.0
    assert calcular(Factores(None, None, 0, 0, 0)) is None
    assert calcular(Factores(None, None, 0, 0, 3)) == 0.1
    assert {c["factor"] for c in explicar(f)} == {
        "fase", "tendencia", "reactivaciones", "incumplidos", "vencidos",
    }  # fmt: skip


def test_weights_come_from_settings(monkeypatch):
    f = Factores(None, 1.0, 0, 0, 0)
    monkeypatch.setattr(settings, "riesgo_peso_tendencia", 0.5)
    assert calcular(f) == 0.5


async def _caso(institucion, estado="en_atencion", **extra):
    caso = Caso(
        id=uuid.uuid4(),
        codigo=codigo_caso(),
        tipo_origen=TipoOrigen.conflicto,
        titulo="Caso",
        estado=estado,
        alcance=Alcance.nacional,
        institucion_propietaria_id=institucion.id,
        origen=Origen.manual,
        **extra,
    )
    async with SessionLocal() as session:
        session.add(caso)
        await session.commit()
    return caso


async def test_seguimiento_with_phase_recalculates(client, institucion, make_user):
    analista = await make_user(Rol.analista)
    caso = await _caso(institucion)
    await login(client, analista.email)
    r = await client.post(
        f"/api/casos/{caso.id}/seguimientos",
        json={"fecha": "2026-10-01", "situacion": "x", "fuente_tipo": "prensa",
              "fase": "crisis", "tendencia": "crece"},
    )  # fmt: skip
    assert r.status_code == 201
    async with SessionLocal() as session:
        assert (await session.get(Caso, caso.id)).riesgo_calculado == 1.0  # crisis floor
        acciones = await session.scalars(
            select(Auditoria.accion).where(
                Auditoria.objeto_id == str(caso.id),
                Auditoria.despues["riesgo_calculado"].is_not(None),
            )
        )
        assert "actualizar" in set(acciones)


async def test_deadlines_run_recalculates_stale_risk(institucion):
    # Inserted straight in the DB: riesgo_calculado stays unset until the daily run.
    caso = await _caso(institucion, fase="manifiesta")
    vencida = hoy_la_paz() - timedelta(days=2)
    async with SessionLocal() as session:
        session.add(
            Demanda(caso_id=caso.id, numero=1, texto="d", origen=Origen.manual, plazo=vencida)
        )
        session.add(  # the only open item of this case is an `incumplida` demand
            Caso(
                id=(otro := uuid.uuid4()),
                codigo=codigo_caso(),
                tipo_origen=TipoOrigen.conflicto,
                titulo="Otro",
                estado="en_atencion",
                alcance=Alcance.nacional,
                institucion_propietaria_id=institucion.id,
                origen=Origen.manual,
            )
        )
        await session.flush()
        session.add(
            Demanda(caso_id=otro, numero=1, texto="i", origen=Origen.manual, estado="incumplida")
        )
        await session.commit()
        assert (await session.get(Caso, caso.id)).riesgo_calculado is None
    # No open items: covered too (backfill of cases created before the risk existed).
    sin_items = await _caso(institucion, fase="violencia")
    cerrado = await _caso(institucion, fase="violencia", estado="cerrado")
    async with SessionLocal() as session:
        await run(session)
    async with SessionLocal() as session:
        assert (await session.get(Caso, caso.id)).riesgo_calculado == 0.4  # manifiesta floor
        assert (await session.get(Caso, otro)).riesgo_calculado == round(0.15 / 3, 3)
        assert (await session.get(Caso, sin_items.id)).riesgo_calculado == 0.8
        assert (await session.get(Caso, cerrado.id)).riesgo_calculado is None


async def test_adding_an_item_recalculates_risk(client, institucion, make_user):
    analista = await make_user(Rol.analista)
    caso = await _caso(institucion, tendencia="crece")
    await login(client, analista.email)
    r = await client.post(
        f"/api/casos/{caso.id}/demandas",
        json={"texto": "x", "plazo": (hoy_la_paz() - timedelta(days=1)).isoformat()},
    )
    assert r.status_code == 201
    async with SessionLocal() as session:
        assert (await session.get(Caso, caso.id)).riesgo_calculado == round(0.15 + 0.1 / 3, 3)


async def test_reactivations_count(institucion):
    caso = await _caso(institucion)
    async with SessionLocal() as session:
        session.add_all(
            [Seguimiento(caso_id=caso.id, reactiva=True, origen=Origen.manual) for _ in range(3)]
        )
        await session.commit()
        c = await session.get(Caso, caso.id)
        await recalcular_riesgo(session, c)
        assert c.riesgo_calculado == 0.2
        await session.rollback()


async def test_ficha_orden_and_plazo_use_risk(client, institucion, make_user):
    analista = await make_user(Rol.analista)
    manual = await _caso(institucion, riesgo_manual=0.95, riesgo_calculado=0.1)
    alto = await _caso(institucion, riesgo_calculado=0.5)
    bajo = await _caso(institucion, riesgo_calculado=0.2)
    await login(client, analista.email)
    ficha = (await client.get(f"/api/casos/{manual.id}")).json()["riesgo"]
    assert (ficha["vigente"], ficha["manual"], ficha["calculado"]) == (0.95, 0.95, 0.1)
    assert len(ficha["componentes"]) == 5 and ficha["piso_fase"] is False
    violento = await _caso(institucion, fase="violencia")
    assert (await client.get(f"/api/casos/{violento.id}")).json()["riesgo"]["piso_fase"] is True
    items = (await client.get("/api/casos?orden=riesgo&limit=200")).json()["items"]
    ids = [i["id"] for i in items]
    assert ids.index(str(manual.id)) < ids.index(str(alto.id)) < ids.index(str(bajo.id))
    async with SessionLocal() as session:
        c = await session.get(Caso, alto.id)
    assert plazo_sugerido(riesgo_vigente(c), None, hoy_la_paz())[1] == "riesgo_alto"  # 0.5


async def test_editing_an_item_recalculates_risk(client, institucion, make_user):
    analista = await make_user(Rol.analista)
    caso = await _caso(institucion, tendencia="crece")
    await login(client, analista.email)
    futuro = (hoy_la_paz() + timedelta(days=5)).isoformat()
    r = await client.post(f"/api/casos/{caso.id}/demandas", json={"texto": "x", "plazo": futuro})
    async with SessionLocal() as session:
        assert (await session.get(Caso, caso.id)).riesgo_calculado == 0.15
    ayer = (hoy_la_paz() - timedelta(days=1)).isoformat()
    r = await client.patch(f"/api/demandas/{r.json()['id']}", json={"plazo": ayer})
    assert r.status_code == 200
    async with SessionLocal() as session:
        assert (await session.get(Caso, caso.id)).riesgo_calculado == round(0.15 + 0.1 / 3, 3)


async def test_editar_caso_locks_the_case_first(client, institucion, make_user, monkeypatch):
    from app.services import edicion

    caso = await _caso(institucion)
    vistos = []
    real = edicion._bloquear

    async def espia(session, c):
        vistos.append(c.titulo)  # still the old title: locked before mutating
        await real(session, c)

    monkeypatch.setattr(edicion, "_bloquear", espia)
    await login(client, (await make_user(Rol.analista)).email)
    r = await client.patch(f"/api/casos/{caso.id}", json={"titulo": "Nuevo"})
    assert r.status_code == 200, r.text
    assert vistos == ["Caso"]


async def test_formula_floor_for_escalated_case(institucion):
    caso = await _caso(institucion, estado="escalado")
    async with SessionLocal() as session:
        session.add(Seguimiento(caso_id=caso.id, reactiva=True, origen=Origen.manual))
        await session.commit()
        c = await session.get(Caso, caso.id)
        await recalcular_riesgo(session, c)
        assert c.riesgo_calculado == 0.4
        await session.rollback()
