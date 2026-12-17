import uuid
from datetime import timedelta

from app.core.dates import hoy_la_paz
from app.core.db import SessionLocal
from app.models import Acuerdo, Caso, Compromiso, Demanda, Entidad
from app.models.base import Alcance, Origen, Rol
from app.models.caso import TipoOrigen
from tests.conftest import codigo_caso, login


def _unidad(nombre, padre=None):
    return Entidad(
        nombre=f"{nombre} {uuid.uuid4().hex[:6]}",
        nivel=Alcance.nacional,
        origen=Origen.manual,
        padre_id=padre.id if padre else None,
    )


async def test_viceministry_sees_grandchild_unit_items(client, institucion, make_user):
    hoy = hoy_la_paz()
    async with SessionLocal() as session:
        vice = _unidad("Vice")
        session.add(vice)
        await session.flush()
        direccion = _unidad("Direccion", vice)
        hermana = _unidad("Hermana", vice)
        session.add_all([direccion, hermana])
        await session.flush()
        unidad = _unidad("Unidad", direccion)
        session.add(unidad)
        await session.flush()
        caso = Caso(
            id=uuid.uuid4(),
            codigo=codigo_caso(),
            tipo_origen=TipoOrigen.acuerdo,
            titulo="Caso jerarquico",
            estado="acuerdo",
            alcance=Alcance.nacional,
            institucion_propietaria_id=institucion.id,
            origen=Origen.manual,
        )
        acuerdo = Acuerdo(id=uuid.uuid4(), caso_id=caso.id, origen=Origen.manual)
        session.add_all([caso, acuerdo])
        session.add_all(
            [
                Compromiso(
                    acuerdo_id=acuerdo.id,
                    texto="Compromiso hoja",
                    fecha_limite=hoy - timedelta(days=1),
                    entidad_responsable_id=unidad.id,
                    origen=Origen.manual,
                ),
                Demanda(
                    caso_id=caso.id,
                    numero=1,
                    texto="Demanda hoja",
                    plazo=hoy + timedelta(days=30),
                    entidad_responsable_id=unidad.id,
                    origen=Origen.manual,
                ),
            ]
        )
        await session.commit()

    async def textos():
        r = await client.get("/api/compromisos")
        return sorted(i["texto"] for i in r.json()["items"] if i["caso"]["id"] == str(caso.id))

    for entidad, ve in ((vice, True), (direccion, True), (unidad, True), (hermana, False)):
        await login(client, (await make_user(Rol.entidad, entidad_id=entidad.id)).email)
        assert (await client.get(f"/api/casos/{caso.id}")).status_code == (200 if ve else 404)
        assert await textos() == (["Compromiso hoja", "Demanda hoja"] if ve else [])
        tablero = (await client.get("/api/tablero")).json()["cumplimiento_por_entidad"]
        assert (unidad.nombre in [e["entidad"] for e in tablero]) == ve

    # explicit entidad_id: honoured inside the subtree, empty outside it
    await login(client, (await make_user(Rol.entidad, entidad_id=direccion.id)).email)
    dentro = await client.get("/api/compromisos", params={"entidad_id": str(unidad.id)})
    fuera = await client.get("/api/compromisos", params={"entidad_id": str(hermana.id)})
    assert len([i for i in dentro.json()["items"] if i["caso"]["id"] == str(caso.id)]) == 2
    assert fuera.json()["items"] == []


async def _caso_con_demanda(session, institucion, entidad, texto):
    caso = Caso(
        id=uuid.uuid4(),
        codigo=codigo_caso(),
        tipo_origen=TipoOrigen.pliego,
        titulo="Caso",
        estado="en_atencion",
        alcance=Alcance.nacional,
        institucion_propietaria_id=institucion.id,
        origen=Origen.manual,
    )
    session.add(caso)
    await session.flush()
    session.add(
        Demanda(
            caso_id=caso.id,
            numero=1,
            texto=texto,
            entidad_responsable_id=entidad.id,
            origen=Origen.manual,
        )
    )


async def test_parent_cycle_does_not_hang(client, institucion, make_user):
    async with SessionLocal() as session:
        a, b = _unidad("A"), _unidad("B")
        session.add_all([a, b])
        await session.flush()
        await _caso_con_demanda(session, institucion, a, "De A")
        await _caso_con_demanda(session, institucion, b, "De B")
        a.padre_id, b.padre_id = b.id, a.id
        await session.commit()
    await login(client, (await make_user(Rol.entidad, entidad_id=a.id)).email)
    r = await client.get("/api/compromisos")
    assert r.status_code == 200
    assert {"De A", "De B"} <= {i["texto"] for i in r.json()["items"]}


async def test_inactive_descendant_stays_visible(client, institucion, make_user):
    async with SessionLocal() as session:
        vice = _unidad("Vice")
        session.add(vice)
        await session.flush()
        baja = _unidad("Baja", vice)
        baja.vigente = False
        session.add(baja)
        await session.flush()
        await _caso_con_demanda(session, institucion, baja, "De unidad de baja")
        await session.commit()
    await login(client, (await make_user(Rol.entidad, entidad_id=vice.id)).email)
    items = (await client.get("/api/compromisos")).json()["items"]
    assert "De unidad de baja" in [i["texto"] for i in items]
