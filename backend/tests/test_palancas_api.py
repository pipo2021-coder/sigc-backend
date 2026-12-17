import uuid

from app.core.db import SessionLocal
from app.models import Acuerdo, Caso, Demanda, Entidad  # noqa: F401
from app.models.analisis import AnalisisProyectos
from app.models.base import Alcance, Origen, Rol
from app.models.historial import Palanca
from app.services.palancas import destraba
from tests.conftest import login
from tests.test_panorama import _caso, _limpiar, _proyecto, _zona  # noqa: F401


def _entidad(nombre):
    suf = uuid.uuid4().hex[:6]
    return Entidad(nombre=f"{nombre} {suf}", nivel=Alcance.nacional, origen=Origen.manual)


async def _palanca(caso, proyecto, **campos):
    campos.setdefault("distancia_km", 5.0)
    campos.setdefault("trabas", ["paralizado"])
    async with SessionLocal() as s:
        s.add(Palanca(caso_id=caso.id, proyecto_id=proyecto.id, **campos))
        await s.commit()


async def _riesgo(caso, valor):
    async with SessionLocal() as s:
        (await s.get(Caso, caso.id)).riesgo_manual = valor
        await s.commit()


async def _ver(client, make_user, rol=Rol.analista, **params):
    await login(client, (await make_user(rol)).email)
    return await client.get("/api/palancas", params=params)


async def test_palancas_only_from_my_institution(client, institucion, make_user):
    z, _ = await _zona()
    async with SessionLocal() as s:
        otra = Entidad(
            nombre=f"Otra {uuid.uuid4().hex[:6]}", nivel=Alcance.nacional, origen=Origen.manual
        )
        s.add(otra)
        await s.commit()
    mio, ajeno = await _caso(institucion.id, z["A"]), await _caso(otra.id, z["A"])
    p = await _proyecto(municipio_ine=z["B"], estado="paralizado")
    await _palanca(mio, p)
    await _palanca(ajeno, p)
    r = await _ver(client, make_user)
    assert r.status_code == 200
    assert [i["caso"]["id"] for i in r.json()["items"]] == [str(mio.id)]
    assert r.json()["resumen"]["palancas"] == 1 and r.json()["total"] == 1


async def test_palancas_entidad_sees_only_its_subtree(client, institucion, make_user):
    z, _ = await _zona()
    async with SessionLocal() as s:
        mia = Entidad(
            nombre=f"Mia {uuid.uuid4().hex[:6]}", nivel=Alcance.nacional, origen=Origen.manual
        )
        otra = Entidad(
            nombre=f"Otra {uuid.uuid4().hex[:6]}", nivel=Alcance.nacional, origen=Origen.manual
        )
        s.add_all([mia, otra])
        await s.commit()
    visible = await _caso(institucion.id, z["A"], demandas=[("x", None)])
    oculto = await _caso(institucion.id, z["A"], demandas=[("y", None)])
    async with SessionLocal() as s:
        from sqlalchemy import update

        await s.execute(
            update(Demanda)
            .where(Demanda.caso_id == visible.id)
            .values(entidad_responsable_id=mia.id)
        )
        await s.execute(
            update(Demanda)
            .where(Demanda.caso_id == oculto.id)
            .values(entidad_responsable_id=otra.id)
        )
        await s.commit()
    p = await _proyecto(municipio_ine=z["B"], estado="paralizado")
    await _palanca(visible, p)
    await _palanca(oculto, p)
    await login(client, (await make_user(Rol.entidad, entidad_id=mia.id)).email)
    r = await client.get("/api/palancas")
    assert [i["caso"]["id"] for i in r.json()["items"]] == [str(visible.id)]


async def test_palancas_filters_traba_and_solo_afines(client, institucion, make_user):
    z, dep = await _zona()
    caso = await _caso(institucion.id, z["A"])
    a = await _proyecto(nombre="A", municipio_ine=z["B"], sector="Agua")
    b = await _proyecto(nombre="B", municipio_ine=z["B"], sector="Riego")
    await _palanca(caso, a, trabas=["licitacion"])
    await _palanca(caso, b, trabas=["desembolso", "fuera_de_plazo"])
    sug = {"proyecto_id": str(a.id), "papel": "ampliable", "porque": "Cerca."}
    async with SessionLocal() as s:  # B5-10: tied to a point by the reading of the case
        s.add(
            AnalisisProyectos(
                caso_id=caso.id,
                huella="h" * 64,
                lectura={"jugada": None, "puntos": [{"numero": 1, "proyectos": [sug]}]},
                foto={str(a.id): "licitacion|licitacion"},
            )
        )
        await s.commit()
    await login(client, (await make_user()).email)

    async def nombres(**params):
        r = await client.get("/api/palancas", params=params)
        return sorted(i["proyecto"]["nombre"] for i in r.json()["items"]), r.json()["resumen"]

    assert (await nombres(traba="licitacion"))[0] == ["A"]
    assert (await nombres(traba=["licitacion", "fuera_de_plazo"]))[0] == ["A", "B"]
    n, res = await nombres(solo_afines=True)
    assert n == ["A"] and res["afines"] == 1 and res["palancas"] == 1
    assert (await nombres(sector="Riego"))[0] == ["B"]
    assert (await nombres(departamento=dep))[0] == ["A", "B"]
    n, res = await nombres(limit=1)
    assert len(n) == 1 and res["palancas"] == 2  # resumen ignores limit


async def test_palancas_order_by_case_risk(client, institucion, make_user):
    z, _ = await _zona()
    bajo, alto = await _caso(institucion.id, z["A"]), await _caso(institucion.id, z["A"])
    await _riesgo(bajo, 0.2)
    await _riesgo(alto, 0.9)
    cerca = await _proyecto(nombre="Cerca", municipio_ine=z["B"])
    lejos = await _proyecto(nombre="Lejos", municipio_ine=z["B"])
    await _palanca(bajo, cerca, distancia_km=1)
    await _palanca(alto, lejos, distancia_km=20)
    await _palanca(alto, cerca, distancia_km=3)
    r = await _ver(client, make_user)
    got = [(i["caso"]["id"], i["proyecto"]["nombre"]) for i in r.json()["items"]]
    assert got == [(str(alto.id), "Cerca"), (str(alto.id), "Lejos"), (str(bajo.id), "Cerca")]
    assert r.json()["items"][0]["caso"]["riesgo"] == 0.9
    # B3-26: manual priority still carries the rubric's level, never null.
    assert [i["caso"]["riesgo_nivel"] for i in r.json()["items"]] == ["critico", "critico", "bajo"]


async def test_en_conflicto_counts_distinct_cases(client, institucion, make_user):
    z, _ = await _zona()
    caso = await _caso(institucion.id, z["A"])
    async with SessionLocal() as s:
        (await s.get(Caso, caso.id)).estado = "conflicto"
        await s.commit()
    for n in "12":
        await _palanca(caso, await _proyecto(nombre=n, municipio_ine=z["B"], inversion_total=100))
    res = (await _ver(client, make_user)).json()["resumen"]
    assert res == {"palancas": 2, "casos": 1, "en_conflicto": 1, "inversion": 200.0, "afines": 0}


def test_destraba_rule():
    assert destraba(["desembolso", "paralizado"], "Alcaldía X") == "Área financiera del ministerio"
    assert destraba(["licitacion", "fuera_de_plazo"], "Alcaldía X") == "Área de contrataciones"
    assert destraba(["paralizado"], "Alcaldía X") == "Alcaldía X"
    assert destraba(["fuera_de_plazo"], "Alcaldía X") == "Alcaldía X"
    assert destraba(["paralizado"], None) == "Entidad ejecutora"


async def test_unknown_departamento_is_422(client, make_user):
    r = await _ver(client, make_user, departamento="Narnia")
    assert r.status_code == 422


async def test_inversion_counts_a_shared_project_once(client, institucion, make_user):
    z, _ = await _zona()
    c1, c2 = await _caso(institucion.id, z["A"]), await _caso(institucion.id, z["A"])
    p = await _proyecto(municipio_ine=z["B"], inversion_total=500)
    await _palanca(c1, p)
    await _palanca(c2, p)
    res = (await _ver(client, make_user)).json()["resumen"]
    assert res["palancas"] == 2 and res["casos"] == 2 and res["inversion"] == 500.0


async def test_palancas_ignore_vigilancia_and_closed_cases(client, institucion, make_user):
    z, _ = await _zona()
    activo = await _caso(institucion.id, z["A"])
    vigilado = await _caso(institucion.id, z["A"])
    cerrado = await _caso(institucion.id, z["A"])
    for c, estado in ((vigilado, "vigilancia"), (cerrado, "cerrado")):
        async with SessionLocal() as s:
            (await s.get(Caso, c.id)).estado = estado
            await s.commit()
    p = await _proyecto(municipio_ine=z["B"], inversion_total=100)
    for c in (activo, vigilado, cerrado):
        await _palanca(c, p)
    r = (await _ver(client, make_user)).json()
    assert [i["caso"]["id"] for i in r["items"]] == [str(activo.id)]
    assert r["resumen"]["casos"] == 1


async def test_en_conflicto_counts_live_conflict_mark(client, institucion, make_user):
    from app.models import Alerta
    from app.models.alerta import NivelAlerta, TipoAlerta

    z, _ = await _zona()
    caso = await _caso(institucion.id, z["A"])
    async with SessionLocal() as s:
        s.add(Alerta(tipo=TipoAlerta.alerta_conflicto, nivel=NivelAlerta.advertencia,
                     objeto_tipo="caso", objeto_id=caso.id))  # fmt: skip
        await s.commit()
    await _palanca(caso, await _proyecto(municipio_ine=z["B"]))
    assert (await _ver(client, make_user)).json()["resumen"]["en_conflicto"] == 1


async def test_unknown_traba_is_422(client, make_user):
    r = await _ver(client, make_user, traba="inventada")
    assert r.status_code == 422
