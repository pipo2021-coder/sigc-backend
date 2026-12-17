from datetime import timedelta

from sqlalchemy import func, select

from app.core.dates import hoy_la_paz
from app.core.db import SessionLocal
from app.models import Caso, CasoActor, Evento, Municipio, Organizacion
from app.models.base import Origen, Rol
from tests.conftest import login


async def _ine():
    async with SessionLocal() as session:
        return await session.scalar(select(Municipio.codigo_ine).limit(1))


async def _body(**extra):
    body = {
        "titulo": "Bloqueo en la carretera",
        "municipio_ine": await _ine(),
        "fecha_inicio": hoy_la_paz().isoformat(),
        "fase": "confrontacion",
        "evento": {"tipo_evento": "bloqueo", "estado": "activo"},
    }
    return {**body, **extra}


async def _casos():
    async with SessionLocal() as session:
        return await session.scalar(select(func.count()).select_from(Caso))


async def _login(client, make_user, rol=Rol.analista):
    user = await make_user(rol)
    await login(client, user.email)
    return user


async def test_alta_conflicto_crea_caso_y_evento(client, institucion, make_user):
    await _login(client, make_user)
    async with SessionLocal() as session:
        org = Organizacion(nombre_normalizado="federacion de prueba alta", origen=Origen.manual)
        session.add(org)
        await session.commit()
    r = await client.post("/api/casos", json=await _body(organizacion_id=str(org.id)))
    assert r.status_code == 201, r.text
    async with SessionLocal() as session:
        caso = await session.get(Caso, r.json()["id"])
        assert caso.codigo == r.json()["codigo"] and caso.codigo.startswith("SIGC-")
        assert (caso.tipo_origen.value, caso.estado) == ("conflicto", "conflicto")
        assert (caso.origen, caso.calidad.value) == (Origen.manual, "validado")
        assert caso.riesgo_calculado is not None
        n = await session.scalar(select(func.count()).where(Evento.caso_id == caso.id))
        assert n == 1
        actor = await session.scalar(select(CasoActor).where(CasoActor.caso_id == caso.id))
        assert actor.organizacion_id == org.id and actor.rol.value == "demandante"


async def test_municipio_fuera_de_catalogo(client, institucion, make_user):
    await _login(client, make_user)
    antes = await _casos()
    r = await client.post("/api/casos", json=await _body(municipio_ine="999999"))
    assert r.status_code == 422
    assert await _casos() == antes


async def test_fase_fuera_de_catalogo(client, institucion, make_user):
    await _login(client, make_user)
    antes = await _casos()
    assert (await client.post("/api/casos", json=await _body(fase="inventada"))).status_code == 422
    bad_evento = {"tipo_evento": "nada", "estado": "activo"}
    assert (await client.post("/api/casos", json=await _body(evento=bad_evento))).status_code == 422
    assert await _casos() == antes


async def test_organizacion_que_parece_persona(client, institucion, make_user):
    # An id must reference an existing organization; people are never created as actors here.
    await _login(client, make_user)
    r = await client.post(
        "/api/casos", json=await _body(organizacion_id="00000000-0000-0000-0000-000000000000")
    )
    assert r.status_code == 422


async def test_fecha_futura(client, institucion, make_user):
    await _login(client, make_user)
    manana = (hoy_la_paz() + timedelta(days=1)).isoformat()
    r = await client.post("/api/casos", json=await _body(fecha_inicio=manana))
    assert r.status_code == 422


async def test_consulta_no_puede(client, institucion, make_user):
    await _login(client, make_user, Rol.consulta)
    assert (await client.post("/api/casos", json=await _body())).status_code == 403


async def test_caso_queda_en_la_institucion_del_usuario(client, institucion, make_user):
    await _login(client, make_user)
    r = await client.post("/api/casos", json=await _body())
    async with SessionLocal() as session:
        caso = await session.get(Caso, r.json()["id"])
        assert caso.institucion_propietaria_id == institucion.id


async def test_usuario_sin_institucion_403(client, institucion, make_user):
    user = await make_user(Rol.analista, institucion_id=None)
    await login(client, user.email)
    r = await client.post("/api/casos", json=await _body())
    assert r.status_code == 403
    assert r.json()["detail"] == "Su usuario no tiene institución asignada."
