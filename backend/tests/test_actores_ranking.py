import uuid
from datetime import date

from sqlalchemy import select

from app.core.db import SessionLocal
from app.models import Acuerdo, Alerta, Caso, CasoActor, Compromiso, Entidad, Organizacion
from app.models.base import Alcance, Origen, Rol
from app.models.caso import RolActor
from app.models.demanda import EstadoCompromiso
from app.models.persona import Persona
from tests.conftest import codigo_caso, login


async def _org(nombre):
    async with SessionLocal() as s:
        o = Organizacion(nombre_normalizado=nombre, sigla="XY", origen=Origen.manual)
        s.add(o)
        await s.commit()
        return o


async def _caso(institucion_id, orgs, estado="acuerdo", inicio=None, persona=None, incumplidos=0):
    async with SessionLocal() as s:
        c = Caso(id=uuid.uuid4(), codigo=codigo_caso(), tipo_origen="conflicto", titulo="C",
                 estado=estado, alcance=Alcance.municipal, fecha_inicio=inicio,
                 institucion_propietaria_id=institucion_id, origen=Origen.manual)  # fmt: skip
        s.add(c)
        await s.flush()
        for o in orgs:
            s.add(CasoActor(caso_id=c.id, organizacion_id=o.id, rol=RolActor.demandante))
        if persona:
            p = Persona(nombre="P", nombre_normalizado="p", origen=Origen.manual)
            s.add(p)
            await s.flush()
            s.add(CasoActor(caso_id=c.id, persona_id=p.id, rol=RolActor.demandante))
        a = Acuerdo(caso_id=c.id, origen=Origen.manual)
        s.add(a)
        await s.flush()
        for i in range(incumplidos):
            s.add(Compromiso(acuerdo_id=a.id, texto=f"k{i}", origen=Origen.manual,
                             estado=EstadoCompromiso.incumplido))  # fmt: skip
        await s.commit()
        return c


async def _ranking(client, make_user, rol=Rol.analista, **params):
    await login(client, (await make_user(rol)).email)
    return await client.get("/api/actores/ranking", params={"limite": 200, **params})


def _fila(r, org):
    return next((f for f in r.json() if f["organizacion"]["id"] == str(org.id)), None)


async def test_counts_per_organization_across_cases(client, institucion, make_user):
    a, b = await _org(f"Org A {uuid.uuid4().hex[:6]}"), await _org(f"Org B {uuid.uuid4().hex[:6]}")
    await _caso(institucion.id, [a, b], estado="conflicto", incumplidos=2)
    await _caso(institucion.id, [a], estado="cerrado", persona=True)
    r = await _ranking(client, make_user)
    assert r.status_code == 200
    assert _fila(r, a) == {"organizacion": {"id": str(a.id), "nombre": a.nombre_normalizado,
                                            "sigla": "XY"},
                           "actor": {"id": str(a.id), "nombre": a.nombre_normalizado,
                                     "sigla": "XY", "tipo": "organizacion"},
                           "casos": 2, "activos": 1, "en_conflicto": 1, "acuerdos": 2,
                           "compromisos_incumplidos": 2}  # fmt: skip
    fb = _fila(r, b)
    assert (fb["casos"], fb["activos"], fb["en_conflicto"]) == (1, 1, 1)
    ids = [f["organizacion"]["id"] for f in r.json()]
    assert ids.index(str(a.id)) < ids.index(str(b.id))  # more cases first


async def test_other_institution_and_persons_excluded(client, institucion, make_user):
    o = await _org(f"Org C {uuid.uuid4().hex[:6]}")
    async with SessionLocal() as s:
        otra = Entidad(nombre=f"Otra {uuid.uuid4().hex[:6]}", nivel=Alcance.nacional,
                       origen=Origen.manual)  # fmt: skip
        s.add(otra)
        await s.commit()
    await _caso(otra.id, [o])
    assert _fila(await _ranking(client, make_user), o) is None
    await _caso(institucion.id, [o], persona=True)
    r = await _ranking(client, make_user)
    assert _fila(r, o)["casos"] == 1
    assert all(f["organizacion"]["nombre"] != "p" for f in r.json())


async def test_period_filters_by_fecha_inicio(client, institucion, make_user):
    o = await _org(f"Org D {uuid.uuid4().hex[:6]}")
    await _caso(institucion.id, [o], inicio=date(2026, 3, 1))
    await _caso(institucion.id, [o], inicio=date(2025, 1, 1))
    await _caso(institucion.id, [o], inicio=None)
    assert _fila(await _ranking(client, make_user), o)["casos"] == 3
    r = await _ranking(client, make_user, desde="2026-01-01", hasta="2026-12-31")
    assert _fila(r, o)["casos"] == 1


async def test_roles(client, institucion, make_user):
    assert (await _ranking(client, make_user, Rol.autoridad)).status_code == 200
    await login(client, (await make_user(Rol.entidad, entidad_id=institucion.id)).email)
    assert (await client.get("/api/actores/ranking")).status_code == 403


ESTADOS = (EstadoCompromiso.pendiente, EstadoCompromiso.cumplido, EstadoCompromiso.incumplido)


async def test_fan_out_counts_each_thing_once_and_live_alerta_means_conflicto(
    client, institucion, make_user
):
    from app.models.alerta import NivelAlerta, TipoAlerta

    o = await _org(f"Org E {uuid.uuid4().hex[:6]}")
    caso = await _caso(institucion.id, [o], estado="acuerdo")
    async with SessionLocal() as s:
        s.add(CasoActor(caso_id=caso.id, organizacion_id=o.id, rol=RolActor.demandado))
        for a in await s.scalars(select(Acuerdo).where(Acuerdo.caso_id == caso.id)):
            for i, est in enumerate(ESTADOS):  # 3 compromisos, 1 incumplido
                s.add(Compromiso(acuerdo_id=a.id, texto=f"x{i}", origen=Origen.manual, estado=est))
        a2 = Acuerdo(caso_id=caso.id, origen=Origen.manual)
        s.add(a2)
        await s.flush()
        for i in range(3):
            s.add(Compromiso(acuerdo_id=a2.id, texto=f"y{i}", origen=Origen.manual,
                             estado=EstadoCompromiso.pendiente))  # fmt: skip
        s.add(Alerta(tipo=TipoAlerta.alerta_conflicto, nivel=NivelAlerta.critica,
                     objeto_tipo="caso", objeto_id=caso.id, destinatarios=[]))  # fmt: skip
        await s.commit()
    f = _fila(await _ranking(client, make_user), o)
    assert (f["casos"], f["acuerdos"], f["compromisos_incumplidos"]) == (1, 2, 1)
    assert f["en_conflicto"] == 1


async def test_acuerdos_excluye_cumplimiento(client, institucion, make_user):
    o = await _org(f"Org F {uuid.uuid4().hex[:6]}")
    caso = await _caso(institucion.id, [o])
    async with SessionLocal() as s:
        s.add(Acuerdo(caso_id=caso.id, origen=Origen.manual, es_cumplimiento=True))
        await s.commit()
    f = _fila(await _ranking(client, make_user), o)
    assert f["acuerdos"] == 1  # the signed acta only, not the fulfilment record
    assert f["actor"] == {"id": str(o.id), "nombre": o.nombre_normalizado, "sigla": "XY",
                          "tipo": "organizacion"}  # fmt: skip


async def test_ranking_personas(client, institucion, make_user):
    caso = await _caso(institucion.id, [], persona=True)
    async with SessionLocal() as s:
        p = await s.scalar(
            select(Persona).join(CasoActor, CasoActor.persona_id == Persona.id)
            .where(CasoActor.caso_id == caso.id)
        )  # fmt: skip
        p.nombre = f"Persona {uuid.uuid4().hex[:6]}"
        await s.commit()
    r = await _ranking(client, make_user, tipo="persona")
    assert r.status_code == 200
    f = next(f for f in r.json() if f["actor"]["id"] == str(p.id))
    assert f["actor"] == {"id": str(p.id), "nombre": p.nombre, "sigla": None, "tipo": "persona"}
    assert (f["casos"], f["acuerdos"]) == (1, 1)
