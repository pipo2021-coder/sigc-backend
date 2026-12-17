import uuid

from sqlalchemy import select

from app.agents.normalizer.rules import canon
from app.core.db import SessionLocal
from app.models import Auditoria, Caso, Fase, Sector
from app.models.base import Alcance, Calidad, Origen, Rol
from app.models.caso import TipoOrigen
from tests.conftest import codigo_caso, login


async def _caso(institucion, **extra):
    async with SessionLocal() as session:
        caso = Caso(
            id=uuid.uuid4(),
            codigo=codigo_caso(),
            tipo_origen=TipoOrigen.conflicto,
            titulo="Original",
            estado="acuerdo",
            alcance=Alcance.nacional,
            institucion_propietaria_id=institucion.id,
            origen=Origen.simat,
            calidad=Calidad.original,
            **extra,
        )
        session.add(caso)
        await session.commit()
        return caso


async def _codigos():
    async with SessionLocal() as session:
        sectores = (await session.scalars(select(Sector.codigo).limit(2))).all()
        fases = (await session.scalars(select(Fase.codigo).limit(2))).all()
    return sectores, fases


async def test_patch_changes_fields_and_audits(client, institucion, make_user):
    analista = await make_user(Rol.analista)
    caso = await _caso(institucion)
    sectores, fases = await _codigos()
    await login(client, analista.email)

    r = await client.patch(
        f"/api/casos/{caso.id}", json={"sector_id": sectores[0], "fase": fases[1]}
    )
    assert r.status_code == 200
    assert (r.json()["sector"], r.json()["fase"], r.json()["calidad"]) == (
        sectores[0], fases[1], "validado",
    )  # fmt: skip
    async with SessionLocal() as session:
        fila = await session.scalar(
            select(Auditoria).where(
                Auditoria.objeto_tipo == "caso",
                Auditoria.objeto_id == str(caso.id),
                Auditoria.accion == "actualizar",
            )
        )
    assert fila is not None and fila.usuario_id == analista.id

    # Same values again: nothing changes, nothing is audited.
    r = await client.patch(f"/api/casos/{caso.id}", json={"fase": fases[1]})
    assert r.status_code == 200
    async with SessionLocal() as session:
        n = len(
            (
                await session.scalars(
                    select(Auditoria).where(
                        Auditoria.objeto_id == str(caso.id), Auditoria.accion == "actualizar"
                    )
                )
            ).all()
        )
    assert n == 1


async def test_patch_validation(client, institucion, make_user):
    analista = await make_user(Rol.analista)
    caso = await _caso(institucion)
    await login(client, analista.email)
    url = f"/api/casos/{caso.id}"
    assert (await client.patch(url, json={})).status_code == 422
    assert (await client.patch(url, json={"fase": "inexistente"})).status_code == 422
    assert (await client.patch(url, json={"alcance": "municipal"})).status_code == 422
    assert (await client.patch(url, json={"municipio_ine": "999999"})).status_code == 422


async def test_patch_permissions_and_visibility(client, institucion, make_user):
    caso = await _caso(institucion)
    entidad = await make_user(Rol.entidad, entidad_id=institucion.id)
    await login(client, entidad.email)
    assert (await client.patch(f"/api/casos/{caso.id}", json={"titulo": "x"})).status_code == 403

    async with SessionLocal() as session:
        from app.models import Entidad

        ajena = Entidad(
            nombre=f"Otra {uuid.uuid4().hex[:6]}", nivel=Alcance.nacional, origen=Origen.manual
        )
        session.add(ajena)
        await session.commit()
    ajeno = await make_user(Rol.analista, institucion_id=ajena.id)
    await login(client, ajeno.email)
    assert (await client.patch(f"/api/casos/{caso.id}", json={"titulo": "x"})).status_code == 404


async def test_organizacion_person_check_and_dedupe(client, make_user):
    analista = await make_user(Rol.analista)
    await login(client, analista.email)
    r = await client.post("/api/organizaciones", json={"nombre": "Juan Pérez Mamani"})
    assert r.status_code == 422
    assert "persona" in r.json()["detail"]
    r = await client.post(
        "/api/organizaciones", json={"nombre": "Juan Pérez Mamani", "confirmar_organizacion": True}
    )
    assert r.status_code == 201

    nombre = f"FEDERACIÓN DE REGANTES {uuid.uuid4().hex[:6]}"
    a = await client.post("/api/organizaciones", json={"nombre": nombre})
    b = await client.post("/api/organizaciones", json={"nombre": nombre})
    assert a.status_code == 201 and b.status_code == 200
    assert a.json()["id"] == b.json()["id"]

    r = await client.get("/api/organizaciones", params={"q": "federacion de regantes"})
    assert a.json()["id"] in {o["id"] for o in r.json()}


async def test_actors_add_duplicate_remove(client, institucion, make_user):
    analista = await make_user(Rol.analista)
    caso = await _caso(institucion)
    await login(client, analista.email)
    org = await client.post(
        "/api/organizaciones", json={"nombre": f"Central Obrera {uuid.uuid4().hex[:6]}"}
    )
    body = {"organizacion_id": org.json()["id"], "rol": "demandante"}
    assert (await client.post(f"/api/casos/{caso.id}/actores", json=body)).status_code == 201
    dup = await client.post(f"/api/casos/{caso.id}/actores", json=body)
    assert dup.status_code == 409

    async with SessionLocal() as session:
        from app.models import CasoActor

        actor = await session.scalar(select(CasoActor).where(CasoActor.caso_id == caso.id))
    r = await client.delete(f"/api/casos/{caso.id}/actores/{actor.id}")
    assert r.status_code == 204
    async with SessionLocal() as session:
        fila = await session.scalar(
            select(Auditoria).where(
                Auditoria.objeto_id == str(actor.id), Auditoria.accion == "eliminar"
            )
        )
    assert fila is not None


async def test_patch_more_validation(client, institucion, make_user):
    analista = await make_user(Rol.analista)
    caso = await _caso(institucion)
    await login(client, analista.email)
    url = f"/api/casos/{caso.id}"
    assert (await client.patch(url, json={"alcance": "galaxia"})).status_code == 422
    r = await client.patch(url, json={"municipio_ine": None, "alcance": "municipal"})
    assert r.status_code == 422


async def test_entidad_blocked_on_new_endpoints(client, institucion, make_user):
    caso = await _caso(institucion)
    entidad = await make_user(Rol.entidad, entidad_id=institucion.id)
    await login(client, entidad.email)
    org = str(uuid.uuid4())
    assert (await client.get("/api/organizaciones")).status_code == 403
    assert (await client.post("/api/organizaciones", json={"nombre": "X"})).status_code == 403
    body = {"organizacion_id": org, "rol": "demandante"}
    assert (await client.post(f"/api/casos/{caso.id}/actores", json=body)).status_code == 403
    assert (await client.delete(f"/api/casos/{caso.id}/actores/{org}")).status_code == 403


async def test_actor_unknown_org_and_other_case(client, institucion, make_user):
    analista = await make_user(Rol.analista)
    caso, otro = await _caso(institucion), await _caso(institucion)
    await login(client, analista.email)
    body = {"organizacion_id": str(uuid.uuid4()), "rol": "demandado"}
    assert (await client.post(f"/api/casos/{caso.id}/actores", json=body)).status_code == 404
    org = await client.post(
        "/api/organizaciones", json={"nombre": f"Sindicato {uuid.uuid4().hex[:6]}"}
    )
    body = {"organizacion_id": org.json()["id"], "rol": "demandado"}
    actor = await client.post(f"/api/casos/{otro.id}/actores", json=body)
    r = await client.delete(f"/api/casos/{caso.id}/actores/{actor.json()['id']}")
    assert r.status_code == 404


async def test_person_check_applies_to_existing_alias(client, make_user):
    analista = await make_user(Rol.analista)
    await login(client, analista.email)
    sufijo = uuid.uuid4().hex[:6]
    persona = "Maria Quispe " + "".join(chr(97 + int(c, 16)) for c in sufijo)  # no digits
    async with SessionLocal() as session:
        from app.models import Organizacion

        session.add(
            Organizacion(
                id=uuid.uuid4(),
                nombre_normalizado=f"asociacion {sufijo}",
                alias=[canon(persona)],
                origen=Origen.simat,
            )
        )
        await session.commit()
    r = await client.post("/api/organizaciones", json={"nombre": persona})
    assert r.status_code == 422
    r = await client.post(
        "/api/organizaciones", json={"nombre": persona, "confirmar_organizacion": True}
    )
    assert r.status_code == 200


async def test_ficha_exposes_editor_ids(client, institucion, make_user):
    analista = await make_user(Rol.analista)
    caso = await _caso(institucion)
    await login(client, analista.email)
    sectores, _ = await _codigos()
    org = await client.post(
        "/api/organizaciones", json={"nombre": f"Sindicato {uuid.uuid4().hex[:6]}"}
    )
    await client.post(
        f"/api/casos/{caso.id}/actores",
        json={"organizacion_id": org.json()["id"], "rol": "demandante"},
    )
    dem = await client.post(
        f"/api/casos/{caso.id}/demandas",
        json={"texto": "d", "sector_id": sectores[0], "base_legal": "Ley 1"},
    )
    ac = await client.post(f"/api/casos/{caso.id}/acuerdos", json={"fecha_firma": "2026-01-02"})
    com = await client.post(
        f"/api/acuerdos/{ac.json()['id']}/compromisos",
        json={"texto": "c", "demanda_id": dem.json()["id"]},
    )
    assert com.status_code == 201
    f = (await client.get(f"/api/casos/{caso.id}")).json()
    async with SessionLocal() as session:
        from app.models import CasoActor

        actor = await session.scalar(select(CasoActor).where(CasoActor.caso_id == caso.id))
    assert f["actores"][0]["id"] == str(actor.id)
    assert f["acuerdos"][0]["id"] == ac.json()["id"]
    assert f["demandas"][0]["sector_id"] == sectores[0]
    assert f["demandas"][0]["base_legal"] == "Ley 1"
    assert f["acuerdos"][0]["compromisos"][0]["demanda_id"] == dem.json()["id"]
