from sqlalchemy import select

from app.core.db import SessionLocal
from app.models import Auditoria, Entidad
from app.models.base import Alcance, Origen, Rol
from app.models.caso import TipoOrigen
from tests.conftest import login
from tests.test_tablero import _nuevo_caso

MOTIVO = "Escalada por presión de las bases"


async def _caso(institucion):
    caso = _nuevo_caso(institucion.id, TipoOrigen.conflicto, "conflicto", "confrontacion")
    caso.riesgo_calculado = 0.3
    async with SessionLocal() as session:
        session.add(caso)
        await session.commit()
    return caso


async def _entrar(client, make_user, rol):
    extra = {}
    if rol == Rol.entidad:
        async with SessionLocal() as session:
            ent = Entidad(nombre="Entidad prioridad", nivel=Alcance.nacional, origen=Origen.manual)
            session.add(ent)
            await session.commit()
        extra["entidad_id"] = ent.id
    user = await make_user(rol, **extra)
    await login(client, user.email)


async def test_autoridad_fija_y_quita_prioridad(client, make_user, institucion):
    caso = await _caso(institucion)
    await _entrar(client, make_user, Rol.autoridad)
    r = await client.patch(
        f"/api/casos/{caso.id}/prioridad", json={"riesgo": 0.9, "motivo": MOTIVO}
    )
    assert r.status_code == 200
    assert r.json()["vigente"] == 0.9 and r.json()["manual"] == 0.9
    assert r.json()["motivo_manual"] == MOTIVO
    r = await client.patch(f"/api/casos/{caso.id}/prioridad", json={"riesgo": None, "motivo": None})
    assert r.status_code == 200
    assert r.json()["manual"] is None and r.json()["vigente"] == 0.3


async def test_prioridad_exige_motivo(client, make_user, institucion):
    caso = await _caso(institucion)
    await _entrar(client, make_user, Rol.autoridad)
    url = f"/api/casos/{caso.id}/prioridad"
    assert (await client.patch(url, json={"riesgo": 0.9})).status_code == 422
    assert (await client.patch(url, json={"riesgo": 0.9, "motivo": "corto"})).status_code == 422
    assert (await client.patch(url, json={"riesgo": 1.5, "motivo": MOTIVO})).status_code == 422


async def test_consulta_y_entidad_no_pueden(client, make_user, institucion):
    caso = await _caso(institucion)
    for rol in (Rol.consulta, Rol.entidad):
        await _entrar(client, make_user, rol)
        r = await client.patch(
            f"/api/casos/{caso.id}/prioridad", json={"riesgo": 0.9, "motivo": MOTIVO}
        )
        assert r.status_code == 403


async def test_prioridad_queda_auditada(client, make_user, institucion):
    caso = await _caso(institucion)
    await _entrar(client, make_user, Rol.analista)
    await client.patch(f"/api/casos/{caso.id}/prioridad", json={"riesgo": 0.8, "motivo": MOTIVO})
    async with SessionLocal() as session:
        filas = list(
            await session.scalars(
                select(Auditoria)
                .where(
                    Auditoria.objeto_tipo == "caso",
                    Auditoria.objeto_id == str(caso.id),
                    Auditoria.accion == "actualizar",
                )
                .order_by(Auditoria.fecha)
            )
        )
    ultima = filas[-1]
    assert ultima.antes["riesgo_manual"] is None
    assert ultima.despues["riesgo_manual"] == 0.8


async def test_prioridad_guarda_quien_y_cuando(client, make_user, institucion):
    caso = await _caso(institucion)
    user = await make_user(Rol.autoridad)
    await login(client, user.email)
    r = await client.patch(
        f"/api/casos/{caso.id}/prioridad", json={"riesgo": 0.9, "motivo": MOTIVO}
    )
    assert r.json()["manual_por"] == user.nombre and r.json()["manual_at"]
    ficha = (await client.get(f"/api/casos/{caso.id}")).json()["riesgo"]
    assert ficha["manual_por"] == user.nombre and ficha["manual_at"] == r.json()["manual_at"]
    r = await client.patch(f"/api/casos/{caso.id}/prioridad", json={"riesgo": None, "motivo": None})
    assert r.json()["manual_por"] is None and r.json()["manual_at"] is None
