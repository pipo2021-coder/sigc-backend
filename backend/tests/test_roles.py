import pytest
from fastapi import APIRouter, Depends
from sqlalchemy import select

from app.api.deps import filtrar_casos, require_permission
from app.core.db import SessionLocal
from app.main import app
from app.models import Caso, Demanda, Entidad, Usuario
from app.models.base import Alcance, Origen, Rol
from app.models.caso import TipoOrigen
from tests.conftest import codigo_caso, login

router = APIRouter()


@router.get("/api/_test/admin")
async def solo_admin(user: Usuario = Depends(require_permission("administrar"))):
    return {"ok": True}


@router.get("/api/_test/validar")
async def validar(user: Usuario = Depends(require_permission("validar"))):
    return {"ok": True}


app.include_router(router)


@pytest.mark.parametrize(
    ("rol", "admin", "validar"),
    [
        (Rol.admin, 200, 200),
        (Rol.analista, 403, 200),
        (Rol.autoridad, 403, 403),
        (Rol.entidad, 403, 403),
        (Rol.consulta, 403, 403),
    ],
)
async def test_permissions_by_role(client, make_user, institucion, rol, admin, validar):
    extra = {"entidad_id": institucion.id} if rol == Rol.entidad else {}
    user = await make_user(rol, **extra)
    await login(client, user.email)
    assert (await client.get("/api/_test/admin")).status_code == admin
    assert (await client.get("/api/_test/validar")).status_code == validar


async def test_protected_route_requires_session(client):
    assert (await client.get("/api/_test/admin")).status_code == 401


async def _caso(session, institucion_id, **extra) -> Caso:
    caso = Caso(
        codigo=codigo_caso(),
        tipo_origen=TipoOrigen.pliego,
        titulo="Caso de prueba",
        estado="recibido",
        alcance=Alcance.municipal,
        institucion_propietaria_id=institucion_id,
        origen=Origen.manual,
        **extra,
    )
    session.add(caso)
    await session.flush()
    return caso


async def test_cases_scoped_to_institution_and_entity(make_user, institucion):
    async with SessionLocal() as session:
        otra = Entidad(nombre="Otra institución", nivel=Alcance.nacional, origen=Origen.manual)
        responsable = Entidad(
            nombre="Entidad responsable", nivel=Alcance.nacional, origen=Origen.manual
        )
        session.add_all([otra, responsable])
        await session.flush()
        propio = await _caso(session, institucion.id)
        derivado = await _caso(session, institucion.id)
        ajeno = await _caso(session, otra.id)
        session.add(
            Demanda(
                caso_id=derivado.id,
                numero=1,
                texto="Punto 1",
                entidad_responsable_id=responsable.id,
                origen=Origen.manual,
            )
        )
        await session.commit()

    analista = await make_user(Rol.analista)
    entidad = await make_user(Rol.entidad, entidad_id=responsable.id)
    sin_institucion = Usuario(rol=Rol.admin, institucion_id=None)

    async with SessionLocal() as session:
        ids = set((await session.scalars(filtrar_casos(select(Caso.id), analista))).all())
        assert {propio.id, derivado.id} <= ids and ajeno.id not in ids

        ids = set((await session.scalars(filtrar_casos(select(Caso.id), entidad))).all())
        assert ids == {derivado.id}

        assert (await session.scalars(filtrar_casos(select(Caso.id), sin_institucion))).all() == []
