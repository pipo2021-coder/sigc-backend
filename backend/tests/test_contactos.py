"""The head of an organization is a contact of the case, never an actor (project rule)."""

import json

from app.core.db import SessionLocal
from app.models import Contacto
from app.models.base import Origen, Rol
from app.models.caso import TipoOrigen
from tests.conftest import login
from tests.test_tablero import _nuevo_caso


async def _caso_con_contacto(institucion):
    async with SessionLocal() as s:
        caso = _nuevo_caso(institucion.id, TipoOrigen.pliego, "en_atencion")
        s.add(caso)
        await s.flush()
        s.add(Contacto(caso_id=caso.id, nombre="Juana Mamani", cargo="Secretaria Ejecutiva",
                       telefonos=["71234567"], origen=Origen.ia))  # fmt: skip
        await s.commit()
        return caso.id


async def test_analista_ve_contactos(client, institucion, make_user):
    caso_id = await _caso_con_contacto(institucion)
    await login(client, (await make_user(Rol.analista)).email)
    ficha = (await client.get(f"/api/casos/{caso_id}")).json()
    assert ficha["contactos"] == [
        {"nombre": "Juana Mamani", "cargo": "Secretaria Ejecutiva",
         "telefonos": ["71234567"], "origen": "ia",
         "organizacion_id": None, "persona_id": None},
    ]  # fmt: skip


async def test_autoridad_no_ve_contactos(client, institucion, make_user):
    caso_id = await _caso_con_contacto(institucion)
    await login(client, (await make_user(Rol.autoridad)).email)
    r = await client.get(f"/api/casos/{caso_id}")
    assert r.status_code == 200
    assert "contactos" not in r.json() and "71234567" not in json.dumps(r.json())


async def test_admin_ve_contactos(client, institucion, make_user):
    """Álvaro, 04/11/2026: the admin sees the case contacts too."""
    caso_id = await _caso_con_contacto(institucion)
    await login(client, (await make_user(Rol.admin)).email)
    assert (await client.get(f"/api/casos/{caso_id}")).json()["contactos"][0][
        "nombre"
    ] == "Juana Mamani"
