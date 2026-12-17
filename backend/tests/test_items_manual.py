import asyncio
import uuid

from sqlalchemy import select

from app.core.db import SessionLocal
from app.models import (
    Acuerdo,
    Auditoria,
    Caso,
    CasoDocumento,
    Compromiso,
    Demanda,
    Documento,
    Entidad,
    Sector,
)
from app.models.base import Alcance, Calidad, Origen, Rol
from app.models.caso import TipoOrigen
from tests.conftest import codigo_caso, login


async def _caso(institucion, estado="acuerdo", demandas=0):
    async with SessionLocal() as session:
        caso = Caso(
            id=uuid.uuid4(),
            codigo=codigo_caso(),
            tipo_origen=TipoOrigen.conflicto,
            titulo="Caso",
            estado=estado,
            alcance=Alcance.nacional,
            institucion_propietaria_id=institucion.id,
            origen=Origen.simat,
            calidad=Calidad.original,
        )
        session.add(caso)
        await session.flush()
        for n in range(1, demandas + 1):
            session.add(Demanda(caso_id=caso.id, numero=n, texto=f"d{n}", origen=Origen.simat))
        await session.commit()
        return caso


async def _login(client, make_user, rol=Rol.analista):
    await login(client, (await make_user(rol)).email)


async def test_demandas_numbered_from_max_plus_one(client, institucion, make_user):
    vacio, con_tres = await _caso(institucion), await _caso(institucion, demandas=3)
    await _login(client, make_user)
    for caso, esperados in ((vacio, (1, 2)), (con_tres, (4,))):
        for esperado in esperados:
            r = await client.post(f"/api/casos/{caso.id}/demandas", json={"texto": "x"})
            assert r.status_code == 201 and r.json()["numero"] == esperado
    async with SessionLocal() as s:
        d = await s.get(Demanda, uuid.UUID(r.json()["id"]))
        assert (d.origen, d.calidad) == (Origen.manual, Calidad.validado)
        fila = await s.scalar(
            select(Auditoria).where(
                Auditoria.objeto_tipo == "demanda",
                Auditoria.objeto_id == str(d.id),
                Auditoria.accion == "crear",
            )
        )
        assert fila is not None


async def test_parallel_demandas_get_distinct_numbers(client, institucion, make_user):
    caso = await _caso(institucion)
    await _login(client, make_user)
    rs = await asyncio.gather(
        *(client.post(f"/api/casos/{caso.id}/demandas", json={"texto": "x"}) for _ in range(2))
    )
    assert sorted(r.json()["numero"] for r in rs) == [1, 2]


async def test_demanda_validations_and_permissions(client, institucion, make_user):
    caso = await _caso(institucion)
    vigil = await _caso(institucion, estado="vigilancia")
    await _login(client, make_user)
    r = await client.post(
        f"/api/casos/{caso.id}/demandas", json={"texto": "x", "sector_id": "NOPE"}
    )
    assert r.status_code == 422
    r = await client.post(f"/api/casos/{vigil.id}/demandas", json={"texto": "x"})
    assert r.status_code == 409 and "reactivación" in r.json()["detail"]
    async with SessionLocal() as s:
        u = Entidad(
            nombre="U", nivel=Alcance.nacional, origen=Origen.manual, padre_id=institucion.id
        )
        s.add(u)
        await s.commit()
    await login(client, (await make_user(Rol.entidad, entidad_id=u.id)).email)
    assert (
        await client.post(f"/api/casos/{caso.id}/demandas", json={"texto": "x"})
    ).status_code == 403


async def test_patch_demanda(client, institucion, make_user):
    caso = await _caso(institucion, demandas=1)
    async with SessionLocal() as s:
        d = await s.scalar(select(Demanda).where(Demanda.caso_id == caso.id))
        sector = await s.scalar(select(Sector.codigo).limit(1))
    await _login(client, make_user)
    r = await client.patch(f"/api/demandas/{d.id}", json={"texto": "nuevo", "sector_id": sector})
    assert r.status_code == 200
    async with SessionLocal() as s:
        d = await s.get(Demanda, d.id)
        assert (d.texto, d.sector_id, d.calidad) == ("nuevo", sector, Calidad.validado)


async def test_acuerdo_and_compromiso(client, institucion, make_user):
    caso, otro = await _caso(institucion, demandas=1), await _caso(institucion, demandas=1)
    async with SessionLocal() as s:
        doc = Documento(tipo="pliego", archivo_path="x", sha256=uuid.uuid4().hex * 2)
        s.add(doc)
        await s.flush()
        s.add(CasoDocumento(caso_id=otro.id, documento_id=doc.id, origen=Origen.manual))
        dem_otro = await s.scalar(select(Demanda).where(Demanda.caso_id == otro.id))
        dem = await s.scalar(select(Demanda).where(Demanda.caso_id == caso.id))
        await s.commit()
    await _login(client, make_user)
    r = await client.post(
        f"/api/casos/{caso.id}/acuerdos",
        json={"fecha_firma": "2026-10-01", "documento_id": str(doc.id)},
    )
    assert r.status_code == 422
    r = await client.post(
        f"/api/casos/{caso.id}/acuerdos", json={"fecha_firma": "2026-10-01", "lugar": "La Paz"}
    )
    assert r.status_code == 201
    ac = r.json()["id"]
    r = await client.post(
        f"/api/acuerdos/{ac}/compromisos", json={"texto": "c", "demanda_id": str(dem_otro.id)}
    )
    assert r.status_code == 422
    r = await client.post(
        f"/api/acuerdos/{ac}/compromisos", json={"texto": "c", "demanda_id": str(dem.id)}
    )
    assert r.status_code == 201
    cid = r.json()["id"]
    r = await client.patch(
        f"/api/compromisos/{cid}", json={"texto": "c2", "fecha_limite": "2026-12-01"}
    )
    assert r.status_code == 200
    r = await client.patch(f"/api/compromisos/{cid}", json={"demanda_id": str(dem_otro.id)})
    assert r.status_code == 422
    async with SessionLocal() as s:
        c = await s.get(Compromiso, uuid.UUID(cid))
        assert (c.texto, c.origen, c.calidad) == ("c2", Origen.manual, Calidad.validado)
        for tipo, oid in (("acuerdo", ac), ("compromiso", cid)):
            assert await s.scalar(
                select(Auditoria).where(
                    Auditoria.objeto_tipo == tipo,
                    Auditoria.objeto_id == oid,
                    Auditoria.accion == "crear",
                )
            )


async def test_compromiso_on_vigilancia_is_409(client, institucion, make_user):
    caso = await _caso(institucion)
    async with SessionLocal() as s:
        a = Acuerdo(caso_id=caso.id, origen=Origen.manual, calidad=Calidad.validado)
        s.add(a)
        await s.commit()
        c = await s.get(Caso, caso.id)
        c.estado = "vigilancia"
        await s.commit()
    await _login(client, make_user)
    r = await client.post(f"/api/acuerdos/{a.id}/compromisos", json={"texto": "c"})
    assert r.status_code == 409


async def _otra_entidad(**extra):
    async with SessionLocal() as s:
        e = Entidad(
            nombre=f"E {uuid.uuid4().hex[:6]}",
            nivel=Alcance.nacional,
            origen=Origen.manual,
            **extra,
        )
        s.add(e)
        await s.commit()
        return e


async def test_patch_demanda_null_texto_roles_and_ignored_fields(client, institucion, make_user):
    caso = await _caso(institucion, demandas=1)
    async with SessionLocal() as s:
        d = await s.scalar(select(Demanda).where(Demanda.caso_id == caso.id))
    u = await _otra_entidad(padre_id=institucion.id)
    await _login(client, make_user)
    assert (await client.patch(f"/api/demandas/{d.id}", json={"texto": None})).status_code == 422
    r = await client.patch(
        f"/api/demandas/{d.id}", json={"texto": "t", "numero": 9, "estado": "atendida"}
    )
    assert r.status_code == 200  # the schema ignores unknown fields
    async with SessionLocal() as s:
        d2 = await s.get(Demanda, d.id)
        assert (d2.numero, d2.estado.value) == (1, "pendiente")
    await login(client, (await make_user(Rol.entidad, entidad_id=u.id)).email)
    assert (await client.patch(f"/api/demandas/{d.id}", json={"texto": "x"})).status_code == 403


async def test_patch_other_institution_is_404(client, institucion, make_user):
    caso = await _caso(institucion, demandas=1)
    async with SessionLocal() as s:
        d = await s.scalar(select(Demanda).where(Demanda.caso_id == caso.id))
        a = Acuerdo(caso_id=caso.id, origen=Origen.manual, calidad=Calidad.validado)
        s.add(a)
        await s.flush()
        c = Compromiso(acuerdo_id=a.id, texto="c", origen=Origen.manual, calidad=Calidad.validado)
        s.add(c)
        await s.commit()
    otra = await _otra_entidad()
    await login(client, (await make_user(Rol.analista, institucion_id=otra.id)).email)
    assert (await client.patch(f"/api/demandas/{d.id}", json={"texto": "x"})).status_code == 404
    assert (await client.patch(f"/api/compromisos/{c.id}", json={"texto": "x"})).status_code == 404
    assert (await client.patch(f"/api/compromisos/{c.id}", json={"texto": None})).status_code in (
        404,
        422,
    )
