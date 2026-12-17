"""E17 (simulacro 05/11/2026): the APLY claim on a closed case opened SIGC-2026-00028 with no
trace of its closed case SIGC-2026-00009. The ficha lists the organization's other cases."""

import uuid

from app.core.db import SessionLocal
from app.models import CasoActor, Entidad, Organizacion
from app.models.base import Alcance, Origen, Rol
from app.models.caso import RolActor
from tests.conftest import login
from tests.test_asignacion import _caso


async def _org(*casos, rol=RolActor.demandante):
    async with SessionLocal() as s:
        org = Organizacion(
            id=uuid.uuid4(), nombre_normalizado=f"APLY {uuid.uuid4().hex[:6]}", origen=Origen.manual
        )
        s.add(org)
        await s.flush()
        for c in casos:
            s.add(CasoActor(caso_id=c.id, organizacion_id=org.id, rol=rol))
        await s.commit()
    return org


async def _antecedentes(client, make_user, caso):
    await login(client, (await make_user(Rol.analista)).email)
    r = await client.get(f"/api/casos/{caso.id}/antecedentes")
    assert r.status_code == 200, r.text
    return r.json()


async def test_the_organizations_other_cases_closed_ones_too(client, make_user, institucion):
    nuevo, _, _ = await _caso(institucion, estado="conflicto")
    cerrado, _, _ = await _caso(institucion, estado="cerrado")
    demandado, _, _ = await _caso(institucion, estado="en_atencion")
    ajeno, _, _ = await _caso(institucion, estado="conflicto")
    org = await _org(nuevo, cerrado)
    async with SessionLocal() as s:  # the same organization, but on the other side
        s.add(CasoActor(caso_id=demandado.id, organizacion_id=org.id, rol=RolActor.demandado))
        await s.commit()
    await _org(ajeno)
    items = await _antecedentes(client, make_user, nuevo)
    assert [(i["codigo"], i["estado"]) for i in items] == [(cerrado.codigo, "cerrado")]
    assert items[0]["id"] == str(cerrado.id) and items[0]["titulo"] == cerrado.titulo
    assert items[0]["organizacion"] == org.nombre_normalizado and items[0]["anio"]


async def test_another_institutions_case_is_not_listed(client, make_user, institucion):
    async with SessionLocal() as s:
        otra = Entidad(nombre=f"Otra {uuid.uuid4().hex[:6]}", nivel=Alcance.nacional,
                       origen=Origen.manual)  # fmt: skip
        s.add(otra)
        await s.commit()
    nuevo, _, _ = await _caso(institucion, estado="conflicto")
    suyo, _, _ = await _caso(otra, estado="cerrado")
    await _org(nuevo, suyo)
    assert await _antecedentes(client, make_user, nuevo) == []  # rule 8
