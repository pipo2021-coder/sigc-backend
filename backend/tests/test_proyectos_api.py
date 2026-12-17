import itertools
import uuid
from datetime import date

from sqlalchemy import select

from app.core.db import SessionLocal
from app.models import Municipio, Proyecto
from app.models.base import Calidad, Origen, Rol
from tests.conftest import login

_ids = itertools.count(9_000_000)
HOY = date(2026, 10, 28)


async def _crear(**campos) -> Proyecto:
    async with SessionLocal() as session:
        p = Proyecto(prisma_id=next(_ids), origen=Origen.prisma, calidad=Calidad.original, **campos)
        session.add(p)
        await session.commit()
        return p


async def _municipio() -> Municipio:
    async with SessionLocal() as session:
        return (await session.execute(select(Municipio).limit(1))).scalar_one()


async def _ver(client, make_user, **params):
    await login(client, (await make_user(Rol.analista)).email)
    r = await client.get("/api/proyectos", params=params)
    assert r.status_code == 200
    return r.json()


async def test_requires_login(client):
    assert (await client.get("/api/proyectos")).status_code == 401
    assert (await client.get("/api/proyectos/filtros")).status_code == 401


async def test_filters_and_item_shape(client, make_user):
    tag = uuid.uuid4().hex[:8].upper()
    mun = await _municipio()
    a = await _crear(
        nombre=f"RIEGO {tag}", sector=f"SEC{tag}", estado="ejecucion",
        municipio_ine=mun.codigo_ine, departamento=f"DEP{tag}",
    )  # fmt: skip
    await _crear(nombre=f"CAMINO {tag}", sector=f"OTRO{tag}", estado="inicio")

    data = await _ver(client, make_user, q=tag)
    assert data["total"] == 2
    for filtro in (
        {"sector": f"SEC{tag}"}, {"estado": "ejecucion"}, {"departamento": f"DEP{tag}"},
        {"municipio_ine": mun.codigo_ine},
    ):  # fmt: skip
        got = await _ver(client, make_user, q=tag, **filtro)
        assert [i["id"] for i in got["items"]] == [str(a.id)], filtro
    item = (await _ver(client, make_user, sector=f"SEC{tag}"))["items"][0]
    assert item["municipio"] == mun.nombre and item["atrasado"] is False
    assert "embedding" not in item


async def test_accent_insensitive_search(client, make_user):
    tag = uuid.uuid4().hex[:8].upper()
    await _crear(nombre=f"RIEGO TECNIFICADO {tag}")
    await _crear(nombre=f"OTRO {tag}", objeto="Sistema de riego por goteo")
    await _crear(nombre=f"NADA {tag}", objeto="camino")
    assert (await _ver(client, make_user, q=f"riégo tecnificado {tag.lower()}"))["total"] == 1
    assert (await _ver(client, make_user, q="riego"))["total"] >= 2
    assert (await _ver(client, make_user, q=f"tecnificado {tag}"))["total"] == 1


async def test_atrasado(client, make_user, monkeypatch):
    monkeypatch.setattr("app.api.proyectos.hoy_la_paz", lambda: HOY)
    tag = uuid.uuid4().hex[:8].upper()
    vencido = date(2026, 1, 1)
    atrasado = await _crear(nombre=f"A {tag}", fecha_conclusion=vencido, estado="ejecucion")
    await _crear(nombre=f"B {tag}", fecha_conclusion=vencido, estado="conclusion")
    await _crear(nombre=f"C {tag}", fecha_conclusion=vencido, estado="preinversion")
    await _crear(nombre=f"D {tag}", fecha_conclusion=date(2027, 1, 1), estado="ejecucion")
    sin_estado = await _crear(nombre=f"E {tag}", fecha_conclusion=vencido, estado=None)

    # Without a state it is bad data, not a late work (ruling of 12/11/2026, B5-06).
    got = await _ver(client, make_user, q=tag, atrasado=True)
    assert {i["id"] for i in got["items"]} == {str(atrasado.id)}
    assert all(i["atrasado"] for i in got["items"])
    todos = await _ver(client, make_user, q=tag)
    assert sum(i["atrasado"] for i in todos["items"]) == 1
    no_atrasados = await _ver(client, make_user, q=tag, atrasado=False)
    assert len(no_atrasados["items"]) == 4
    assert str(sin_estado.id) in {i["id"] for i in no_atrasados["items"]}


async def test_absent_hidden_by_default(client, make_user):
    tag = uuid.uuid4().hex[:8].upper()
    await _crear(nombre=f"V {tag}", flags_calidad={"ausente_en_prisma": False})
    await _crear(nombre=f"X {tag}", flags_calidad={"ausente_en_prisma": True})
    await _crear(nombre=f"N {tag}", flags_calidad=None)
    assert (await _ver(client, make_user, q=tag))["total"] == 2
    assert (await _ver(client, make_user, q=tag, incluir_ausentes=True))["total"] == 3


async def test_detail_filters_and_paging(client, make_user):
    tag = uuid.uuid4().hex[:8].upper()
    p = await _crear(
        nombre=f"D {tag}", sector=f"S{tag}", estado=f"E{tag}",
        flags_calidad={"municipios": ["010101"], "sin_estado": False},
    )  # fmt: skip
    for i in range(3):
        await _crear(nombre=f"P{i} {tag}")
    page = await _ver(client, make_user, q=tag, limit=2, offset=3)
    assert page["total"] == 4 and len(page["items"]) == 1

    r = await client.get(f"/api/proyectos/{p.id}")
    body = r.json()
    assert r.status_code == 200 and body["flags_calidad"]["municipios"] == ["010101"]
    assert "embedding" not in body and body["nombre"] == f"D {tag}"
    assert (await client.get(f"/api/proyectos/{uuid.uuid4()}")).status_code == 404
    f = (await client.get("/api/proyectos/filtros")).json()
    assert f"S{tag}" in f["sectores"] and f"E{tag}" in f["estados"]
    assert (await client.get("/api/proyectos", params={"limit": 201})).status_code == 422


async def test_detail_atrasado(client, make_user, monkeypatch):
    monkeypatch.setattr("app.api.proyectos.hoy_la_paz", lambda: HOY)
    tag = uuid.uuid4().hex[:8].upper()
    vencido = date(2026, 1, 1)
    a = await _crear(nombre=f"A {tag}", fecha_conclusion=vencido, estado="paralizado")
    b = await _crear(nombre=f"B {tag}", fecha_conclusion=vencido, estado="conclusion")
    c = await _crear(nombre=f"C {tag}", fecha_conclusion=None, estado="ejecucion")
    await login(client, (await make_user(Rol.analista)).email)
    got = {p: (await client.get(f"/api/proyectos/{p.id}")).json()["atrasado"] for p in (a, b, c)}
    assert got == {a: True, b: False, c: False}


async def test_resumen_para_los_indicadores(client, make_user, monkeypatch):
    monkeypatch.setattr("app.api.proyectos.hoy_la_paz", lambda: HOY)
    tag = uuid.uuid4().hex[:8].upper()
    vencido = date(2026, 1, 1)
    await _crear(nombre=f"A {tag}", estado="ejecucion", fecha_conclusion=vencido,
                 inversion_total=1000)  # fmt: skip
    await _crear(nombre=f"B {tag}", estado="ejecucion", inversion_total=500)
    await _crear(nombre=f"C {tag}", estado="conclusion", fecha_conclusion=vencido)
    resumen = {
        "proyectos": 3, "en_ejecucion": 2, "atrasados": 1, "plazo_sin_estado": 0,
        "inversion": 1500.0,
    }  # fmt: skip
    assert (await _ver(client, make_user, q=tag))["resumen"] == resumen
    # The tiles filter by state and overdue, but their own numbers stay put.
    filtrado = await _ver(client, make_user, q=tag, estado="ejecucion", atrasado=True)
    assert filtrado["total"] == 1
    assert filtrado["resumen"] == resumen


async def test_busca_por_sisin_y_municipio(client, make_user):
    tag = uuid.uuid4().hex[:8].upper()
    mun = await _municipio()
    p = await _crear(nombre=f"POZO {tag}", sisin=f"S-{tag}", municipio_ine=mun.codigo_ine)
    assert [i["id"] for i in (await _ver(client, make_user, q=f"S-{tag}"))["items"]] == [str(p.id)]
    por_municipio = await _ver(client, make_user, q=mun.nombre, limit=200)
    assert str(p.id) in {i["id"] for i in por_municipio["items"]} or por_municipio["total"] > 200
