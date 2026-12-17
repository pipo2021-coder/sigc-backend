"""A person as a case actor, added by the analyst (B2-42, rule 3 as of 2026-10-31)."""

import uuid

from sqlalchemy import select

from app.core.db import SessionLocal
from app.models import Auditoria, CasoActor, Contacto, Entidad, Persona
from app.models.base import Alcance, Origen
from app.services.conocimiento import clave
from tests.conftest import login
from tests.test_actores_ranking import _caso, _org


def _nombre(base: str) -> str:  # letters only: the test DB persists between tests
    return f"{base} " + "".join(chr(97 + int(c, 16)) for c in uuid.uuid4().hex[:8])


async def _entrar(client, make_user):
    await login(client, (await make_user()).email)


async def test_new_person_becomes_actor_manual_and_audited(client, institucion, make_user):
    org = await _org(_nombre("Federación"))
    caso = await _caso(institucion.id, [])
    await _entrar(client, make_user)
    nombre = _nombre("Juana Condori")
    persona = {"nombre": f"  {nombre} ", "cargo": "Dirigente", "organizacion_id": str(org.id)}
    r = await client.post(
        f"/api/casos/{caso.id}/actores", json={"rol": "demandante", "persona": persona}
    )
    assert r.status_code == 201, r.text
    async with SessionLocal() as s:
        actor = await s.get(CasoActor, uuid.UUID(r.json()["id"]))
        assert actor.organizacion_id is None and actor.persona_id is not None
        p = await s.get(Persona, actor.persona_id)
        assert p.nombre == nombre and p.cargo == "Dirigente" and p.organizacion_id == org.id
        assert p.origen == Origen.manual
        tipos = set(
            await s.scalars(
                select(Auditoria.objeto_tipo).where(
                    Auditoria.objeto_id.in_([str(actor.id), str(p.id)]),
                    Auditoria.accion == "crear",
                )
            )
        )
        assert {"caso_actor", "persona"} <= tipos


async def test_existing_person_by_id(client, institucion, make_user):
    caso = await _caso(institucion.id, [])
    nombre = _nombre("Pedro Mamani")
    async with SessionLocal() as s:
        p = Persona(nombre=nombre, nombre_normalizado=clave(nombre), origen=Origen.ia)
        s.add(p)
        await s.flush()  # known to this institution: a contact of one of its cases
        s.add(Contacto(caso_id=caso.id, nombre=nombre, persona_id=p.id, origen=Origen.ia))
        await s.commit()
    await _entrar(client, make_user)
    r = await client.post(
        f"/api/casos/{caso.id}/actores", json={"rol": "demandado", "persona_id": str(p.id)}
    )
    assert r.status_code == 201, r.text
    async with SessionLocal() as s:
        assert (await s.get(CasoActor, uuid.UUID(r.json()["id"]))).persona_id == p.id


async def test_exactly_one_actor_kind(client, institucion, make_user):
    org = await _org(_nombre("Central"))
    caso = await _caso(institucion.id, [])
    await _entrar(client, make_user)
    url = f"/api/casos/{caso.id}/actores"
    ambos = {"rol": "demandante", "organizacion_id": str(org.id), "persona_id": str(org.id)}
    for body in (ambos, {"rol": "demandante"}):
        r = await client.post(url, json=body)
        assert r.status_code == 422 and "Indique una organización o una persona." in r.text


async def test_homonym_409_lists_candidates_then_id_reuses_or_nueva_creates(
    client, institucion, make_user
):
    org = await _org(_nombre("Central"))
    caso = await _caso(institucion.id, [])
    await _entrar(client, make_user)
    nombre = _nombre("Rosa Quispe")
    url = f"/api/casos/{caso.id}/actores"
    r = await client.post(
        url,
        json={
            "rol": "demandante",
            "persona": {"nombre": nombre, "cargo": "Dirigente", "organizacion_id": str(org.id)},
        },
    )
    assert r.status_code == 201, r.text
    assert r.json()["persona_existente"] is False
    primera = (await _persona_de(r.json()["id"])).id
    # the same name in other spelling: 409 with the visible candidates, nothing created
    r = await client.post(url, json={"rol": "demandado", "persona": {"nombre": nombre.upper()}})
    assert r.status_code == 409
    b = r.json()
    assert b["detail"] == "Ya hay personas registradas con ese nombre."
    representa = {"id": str(org.id), "nombre": org.nombre_normalizado}
    assert b["candidatas"] == [
        {"id": str(primera), "nombre": nombre, "cargo": "Dirigente", "representa": representa}
    ]
    # "es esta persona": by id
    r = await client.post(url, json={"rol": "demandado", "persona_id": str(primera)})
    assert r.status_code == 201
    # "es otra persona": nueva creates another one with the same name
    r = await client.post(
        url, json={"rol": "demandante", "persona": {"nombre": nombre, "nueva": True}}
    )
    assert r.status_code == 201 and r.json()["persona_existente"] is False
    assert (await _persona_de(r.json()["id"])).id != primera
    async with SessionLocal() as s:
        mismas = await s.scalars(select(Persona).where(Persona.nombre_normalizado == clave(nombre)))
        assert len(mismas.all()) == 2


async def test_homonym_only_in_another_institution_is_not_offered_nor_reused(
    client, institucion, make_user
):
    otra = Entidad(nombre=f"Otra {uuid.uuid4().hex[:6]}", nivel=Alcance.nacional,
                   origen=Origen.manual)  # fmt: skip
    async with SessionLocal() as s:
        s.add(otra)
        await s.commit()
    ajeno = await _caso(otra.id, [], persona=True)
    async with SessionLocal() as s:
        p = await s.scalar(
            select(Persona).join(CasoActor, CasoActor.persona_id == Persona.id)
            .where(CasoActor.caso_id == ajeno.id)
        )  # fmt: skip
        nombre = _nombre("Carmen Flores")
        p.nombre, p.nombre_normalizado = nombre, clave(nombre)
        ajeno_id = p.id
        await s.commit()
    caso = await _caso(institucion.id, [])
    await _entrar(client, make_user)
    r = await client.post(
        f"/api/casos/{caso.id}/actores", json={"rol": "demandante", "persona": {"nombre": nombre}}
    )
    assert r.status_code == 201, r.text
    assert (await _persona_de(r.json()["id"])).id != ajeno_id


async def _persona_de(actor_id):
    async with SessionLocal() as s:
        actor = await s.get(CasoActor, uuid.UUID(actor_id))
        return await s.get(Persona, actor.persona_id)


async def test_same_person_same_role_409(client, institucion, make_user):
    caso = await _caso(institucion.id, [])
    await _entrar(client, make_user)
    nombre = _nombre("Luis Apaza")
    url = f"/api/casos/{caso.id}/actores"
    r = await client.post(url, json={"rol": "demandante", "persona": {"nombre": nombre}})
    pid = (await _persona_de(r.json()["id"])).id
    r = await client.post(url, json={"rol": "demandante", "persona_id": str(pid)})
    assert r.status_code == 409
    assert r.json()["detail"] == "La persona ya es actor del caso con ese rol."


async def test_unknown_person_or_organization_404(client, institucion, make_user):
    caso = await _caso(institucion.id, [])
    await _entrar(client, make_user)
    url = f"/api/casos/{caso.id}/actores"
    otro = str(uuid.uuid4())
    for body in (
        {"rol": "demandante", "persona_id": otro},
        {"rol": "demandante", "persona": {"nombre": _nombre("Ana"), "organizacion_id": otro}},
    ):
        assert (await client.post(url, json=body)).status_code == 404


async def test_case_ficha_returns_person_ids(client, institucion, make_user):
    caso = await _caso(institucion.id, [])
    await _entrar(client, make_user)
    r = await client.post(
        f"/api/casos/{caso.id}/actores",
        json={"rol": "demandante", "persona": {"nombre": _nombre("Luis Choque")}},
    )
    async with SessionLocal() as s:
        pid = (await s.get(CasoActor, uuid.UUID(r.json()["id"]))).persona_id
        s.add(Contacto(caso_id=caso.id, nombre="Luis", persona_id=pid, telefonos=[],
                       origen=Origen.manual))  # fmt: skip
        await s.commit()
    ficha = (await client.get(f"/api/casos/{caso.id}")).json()
    assert [a["persona_id"] for a in ficha["actores"]] == [str(pid)]
    assert [c["persona_id"] for c in ficha["contactos"]] == [str(pid)]


async def test_homonym_409_lists_at_most_ten_oldest_first(client, institucion, make_user):
    caso = await _caso(institucion.id, [])
    nombre = _nombre("Mario Choque")
    ids = []
    for _ in range(11):  # one transaction each: distinct created_at
        async with SessionLocal() as s:
            p = Persona(nombre=nombre, nombre_normalizado=clave(nombre), origen=Origen.ia)
            s.add(p)
            await s.flush()  # visible to this institution through a contact of its case
            s.add(Contacto(caso_id=caso.id, nombre=nombre, persona_id=p.id, origen=Origen.ia))
            await s.commit()
            ids.append(str(p.id))
    await _entrar(client, make_user)
    r = await client.post(
        f"/api/casos/{caso.id}/actores", json={"rol": "demandante", "persona": {"nombre": nombre}}
    )
    assert r.status_code == 409, r.text
    assert [c["id"] for c in r.json()["candidatas"]] == ids[:10]
