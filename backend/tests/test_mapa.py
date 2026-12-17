"""Map (heat + points): active cases per municipality, scoped to the user's institution."""

import itertools
from datetime import timedelta
from decimal import Decimal

import pytest
from sqlalchemy import delete

from app.core.dates import hoy_la_paz
from app.core.db import SessionLocal
from app.models import Alerta, Entidad, Palanca, Proyecto
from app.models.alerta import NivelAlerta, TipoAlerta
from app.models.base import Alcance, Calidad, Origen, Rol
from app.models.caso import TipoOrigen
from tests.conftest import login
from tests.test_tablero import _nuevo_caso

SUCRE, COCHABAMBA = "010101", "030101"


async def _datos(institucion):
    async with SessionLocal() as s:
        otra = Entidad(nombre="Otra institución mapa", nivel=Alcance.nacional, origen=Origen.manual)
        s.add(otra)
        await s.flush()
        s.add_all([
            _nuevo_caso(institucion.id, TipoOrigen.pliego, "conflicto", "manifiesta", SUCRE),
            _nuevo_caso(institucion.id, TipoOrigen.pliego, "en_atencion", "crisis", SUCRE),
            _nuevo_caso(institucion.id, TipoOrigen.pliego, "conflicto", "latente", COCHABAMBA),
            _nuevo_caso(institucion.id, TipoOrigen.pliego, "cerrado", "violencia", COCHABAMBA),
            # No municipality: counted apart, never placed on the map.
            _nuevo_caso(institucion.id, TipoOrigen.pliego, "conflicto", "crisis"),
            _nuevo_caso(otra.id, TipoOrigen.pliego, "conflicto", "crisis", COCHABAMBA),
        ])  # fmt: skip
        await s.commit()


async def test_mapa_agrupa_casos_activos_por_municipio(client, institucion, make_user):
    await _datos(institucion)
    await login(client, (await make_user(Rol.analista)).email)
    r = await client.get("/api/mapa")
    assert r.status_code == 200, r.text
    por_ine = {m["codigo_ine"]: m for m in r.json()["municipios"]}
    assert set(por_ine) == {SUCRE, COCHABAMBA}  # no case without a municipality, none of others
    sucre = por_ine[SUCRE]
    assert (sucre["nombre"], sucre["departamento"]) == ("Sucre", "Chuquisaca")
    assert sucre["casos"] == 2
    assert sucre["fase_max"] == "crisis"
    assert sucre["riesgo_max"] == 1.0  # from the phase (crisis), nothing calculated yet
    assert sucre["riesgo_max_nivel"] == "critico"  # B3-26: the level, not only the number
    # A point inside the municipality (PostGIS), never an invented coordinate.
    assert -66 < sucre["lon"] < -64.5 and -19.5 < sucre["lat"] < -18.5
    cocha = por_ine[COCHABAMBA]
    assert (cocha["casos"], cocha["fase_max"]) == (1, "latente")  # the closed one is not active
    assert r.json()["sin_municipio"] == 1


async def test_mapa_filtra_por_estado_y_fase(client, institucion, make_user):
    await _datos(institucion)
    await login(client, (await make_user(Rol.analista)).email)

    async def casos(**p):
        r = await client.get("/api/mapa", params=p)
        assert r.status_code == 200, r.text
        return {m["codigo_ine"]: m["casos"] for m in r.json()["municipios"]}

    assert await casos(estado="cerrado") == {COCHABAMBA: 1}
    assert await casos(fase="crisis") == {SUCRE: 1}
    assert await casos(departamento="Cochabamba") == {COCHABAMBA: 1}
    assert (await client.get("/api/mapa", params={"fase": "inventada"})).status_code == 422


async def test_limites_municipales_en_geojson(client, make_user):
    await login(client, (await make_user(Rol.analista)).email)
    r = await client.get("/api/mapa/limites")
    assert r.status_code == 200
    g = r.json()
    assert g["type"] == "FeatureCollection"
    sucre = next(f for f in g["features"] if f["properties"]["codigo_ine"] == SUCRE)
    assert sucre["properties"]["nombre"] == "Sucre"
    assert sucre["geometry"]["type"] in ("Polygon", "MultiPolygon")


async def test_mapa_requiere_sesion(client):
    assert (await client.get("/api/mapa")).status_code == 401
    assert (await client.get("/api/mapa/limites")).status_code == 401


_ids = itertools.count(9_500_000)


@pytest.fixture(autouse=True)
async def _limpiar_proyectos():
    yield
    async with SessionLocal() as session:
        await session.execute(delete(Proyecto).where(Proyecto.prisma_id >= 9_500_000))
        await session.commit()


def _proyecto(municipio=SUCRE, **campos):
    return Proyecto(
        prisma_id=next(_ids),
        origen=Origen.prisma,
        calidad=Calidad.original,
        nombre="Proyecto mapa",
        municipio_ine=municipio,
        **campos,
    )


async def _por_ine(client, **params):
    r = await client.get("/api/mapa", params=params)
    assert r.status_code == 200, r.text
    return {m["codigo_ine"]: m for m in r.json()["municipios"]}


async def test_mapa_tipo_filter(client, institucion, make_user):
    async with SessionLocal() as s:
        s.add_all([
            _nuevo_caso(institucion.id, TipoOrigen.pliego, "conflicto", "crisis", SUCRE),
            _nuevo_caso(institucion.id, TipoOrigen.acuerdo, "en_atencion", "crisis", SUCRE),
            _nuevo_caso(institucion.id, TipoOrigen.conflicto, "conflicto", "crisis", COCHABAMBA),
        ])  # fmt: skip
        await s.commit()
    await login(client, (await make_user(Rol.analista)).email)
    assert set(await _por_ine(client, tipo="conflicto")) == {COCHABAMBA}
    por_ine = await _por_ine(client, tipo=["pliego", "acuerdo"])
    assert set(por_ine) == {SUCRE} and por_ine[SUCRE]["casos"] == 2


async def test_mapa_unknown_tipo_is_422(client, make_user):
    await login(client, (await make_user(Rol.analista)).email)
    assert (await client.get("/api/mapa", params={"tipo": "otro"})).status_code == 422
    assert (await client.get("/api/mapa/serie", params={"tipo": "otro"})).status_code == 422


async def test_mapa_periodo_filter_uses_fecha_inicio_then_created_at(
    client, institucion, make_user
):
    hoy = hoy_la_paz()
    con_inicio = _nuevo_caso(institucion.id, TipoOrigen.pliego, "conflicto", "crisis", SUCRE)
    con_inicio.fecha_inicio = hoy - timedelta(days=100)  # created today, started long ago
    sin_inicio = _nuevo_caso(institucion.id, TipoOrigen.pliego, "conflicto", "crisis", COCHABAMBA)
    async with SessionLocal() as s:
        s.add_all([con_inicio, sin_inicio])
        await s.commit()
    await login(client, (await make_user(Rol.analista)).email)
    reciente = (hoy - timedelta(days=30)).isoformat()
    assert set(await _por_ine(client, desde=reciente)) == {COCHABAMBA}
    assert set(await _por_ine(client, hasta=reciente)) == {SUCRE}
    assert set(await _por_ine(client, desde=hoy.isoformat(), hasta=hoy.isoformat())) == {COCHABAMBA}


async def test_mapa_conflictos_count(client, institucion, make_user):
    marcado = _nuevo_caso(institucion.id, TipoOrigen.pliego, "en_atencion", "crisis", SUCRE)
    async with SessionLocal() as s:
        s.add_all([
            marcado,
            _nuevo_caso(institucion.id, TipoOrigen.pliego, "conflicto", "crisis", SUCRE),
            _nuevo_caso(institucion.id, TipoOrigen.pliego, "en_atencion", "crisis", SUCRE),
        ])  # fmt: skip
        await s.flush()
        s.add(
            Alerta(
                tipo=TipoAlerta.alerta_conflicto,
                nivel=NivelAlerta.advertencia,
                objeto_tipo="caso",
                objeto_id=marcado.id,
            )
        )
        await s.commit()
    await login(client, (await make_user(Rol.analista)).email)
    sucre = (await _por_ine(client))[SUCRE]
    assert (sucre["casos"], sucre["conflictos"]) == (3, 2)


async def test_mapa_serie_52_weeks_scoped(client, institucion, make_user):
    hoy = hoy_la_paz()
    lunes = hoy - timedelta(days=hoy.weekday())
    viejo = _nuevo_caso(institucion.id, TipoOrigen.pliego, "conflicto", "crisis", SUCRE)
    viejo.fecha_inicio = lunes - timedelta(weeks=3)
    fuera = _nuevo_caso(institucion.id, TipoOrigen.pliego, "conflicto", "crisis", SUCRE)
    fuera.fecha_inicio = lunes - timedelta(weeks=60)
    async with SessionLocal() as s:
        otra = Entidad(nombre="Otra serie mapa", nivel=Alcance.nacional, origen=Origen.manual)
        s.add(otra)
        await s.flush()
        s.add_all([
            viejo,
            fuera,
            _nuevo_caso(institucion.id, TipoOrigen.acuerdo, "conflicto", "crisis", SUCRE),
            _nuevo_caso(otra.id, TipoOrigen.pliego, "conflicto", "crisis", SUCRE),
        ])  # fmt: skip
        await s.commit()
    await login(client, (await make_user(Rol.analista)).email)
    r = await client.get("/api/mapa/serie", params={"tipo": "pliego"})
    assert r.status_code == 200, r.text
    semanas = {x["semana"]: x["casos"] for x in r.json()["semanas"]}
    assert len(semanas) == 52 and min(semanas) == (lunes - timedelta(weeks=51)).isoformat()
    assert semanas[(lunes - timedelta(weeks=3)).isoformat()] == 1
    assert (
        sum(semanas.values()) == 1
    )  # the acuerdo, the 60-week-old and the other institution's: out
    todos = (await client.get("/api/mapa/serie")).json()["semanas"]
    assert sum(x["casos"] for x in todos) == 2


async def _proyectos(client, **params):
    r = await client.get("/api/mapa/proyectos", params=params)
    assert r.status_code == 200, r.text
    return {m["codigo_ine"]: m for m in r.json()["municipios"]}


async def test_mapa_proyectos_categoria_worst_wins(client, make_user):
    ayer = hoy_la_paz() - timedelta(days=1)
    async with SessionLocal() as s:
        s.add_all([
            _proyecto(SUCRE, estado="ejecucion"),
            _proyecto(SUCRE, estado="licitacion"),
            _proyecto(SUCRE, estado="ejecucion", fecha_conclusion=ayer),
            _proyecto(COCHABAMBA, estado="ejecucion", avance_fisico=Decimal(80),
                      avance_financiero=Decimal(10)),
            _proyecto("031002", estado="ejecucion"),
            _proyecto("030201", estado=None),
            _proyecto("030301", estado="conclusion", fecha_conclusion=ayer),
        ])  # fmt: skip
        await s.commit()
    await login(client, (await make_user(Rol.analista)).email)
    por_ine = await _proyectos(client)
    assert por_ine[SUCRE]["categoria"] == "trabado_grave" and por_ine[SUCRE]["n"] == 3
    assert por_ine[COCHABAMBA]["categoria"] == "trabado_admin"
    assert por_ine["031002"]["categoria"] == "sin_traba"
    assert por_ine["030201"]["categoria"] == "sin_dato"
    assert "030301" not in por_ine  # concluded
    primero = por_ine[SUCRE]["items"][0]
    campos = {
        "id", "nombre", "sector", "avance_fisico", "inversion_total", "trabas", "caso",
        "fecha_conclusion",
    }  # fmt: skip
    assert campos <= set(primero) and primero["trabas"]  # stalled first
    assert primero["fecha_conclusion"] == ayer.isoformat()
    assert set(await _proyectos(client, solo_trabados="true")) == {SUCRE, COCHABAMBA}
    assert set(await _proyectos(client, departamento="Chuquisaca")) == {SUCRE}
    r = await client.get("/api/mapa/proyectos", params={"departamento": "X"})
    assert r.status_code == 422


async def test_mapa_proyectos_caso_only_if_in_scope(client, institucion, make_user):
    async with SessionLocal() as s:
        otra = Entidad(nombre="Otra proyectos mapa", nivel=Alcance.nacional, origen=Origen.manual)
        s.add(otra)
        await s.flush()
        mio = _nuevo_caso(institucion.id, TipoOrigen.pliego, "conflicto", "crisis", SUCRE)
        ajeno = _nuevo_caso(otra.id, TipoOrigen.pliego, "conflicto", "crisis", COCHABAMBA)
        p1 = _proyecto(SUCRE, estado="paralizado")
        p2 = _proyecto(COCHABAMBA, estado="paralizado")
        s.add_all([mio, ajeno, p1, p2])
        await s.flush()
        s.add_all([
            Palanca(caso_id=mio.id, proyecto_id=p1.id, distancia_km=4.2, trabas=["paralizado"],
                    demanda_numero=2),
            Palanca(caso_id=ajeno.id, proyecto_id=p2.id, distancia_km=0, trabas=["paralizado"]),
        ])  # fmt: skip
        await s.commit()
        codigo = mio.codigo
    await login(client, (await make_user(Rol.analista)).email)
    por_ine = await _proyectos(client)
    caso = por_ine[SUCRE]["items"][0]["caso"]
    assert (caso["codigo"], caso["demanda_numero"]) == (codigo, 2)
    assert caso["distancia_km"] == pytest.approx(4.2)
    assert por_ine[COCHABAMBA]["items"][0]["caso"] is None


async def test_mapa_serie_departamento_filter(client, institucion, make_user):
    async with SessionLocal() as s:
        s.add_all([
            _nuevo_caso(institucion.id, TipoOrigen.pliego, "conflicto", "crisis", SUCRE),
            _nuevo_caso(institucion.id, TipoOrigen.pliego, "conflicto", "crisis", COCHABAMBA),
        ])  # fmt: skip
        await s.commit()
    await login(client, (await make_user(Rol.analista)).email)
    r = await client.get("/api/mapa/serie", params={"departamento": "Chuquisaca"})
    assert sum(x["casos"] for x in r.json()["semanas"]) == 1


async def test_mapa_proyectos_caso_prefers_highest_riesgo(client, institucion, make_user):
    async with SessionLocal() as s:
        bajo = _nuevo_caso(institucion.id, TipoOrigen.pliego, "conflicto", "latente", SUCRE)
        alto = _nuevo_caso(institucion.id, TipoOrigen.pliego, "conflicto", "crisis", SUCRE)
        p = _proyecto(SUCRE, estado="paralizado")
        s.add_all([bajo, alto, p])
        await s.flush()
        s.add_all([
            Palanca(caso_id=bajo.id, proyecto_id=p.id, distancia_km=0, trabas=["paralizado"]),
            Palanca(caso_id=alto.id, proyecto_id=p.id, distancia_km=5, trabas=["paralizado"]),
        ])  # fmt: skip
        await s.commit()
        codigo = alto.codigo
    await login(client, (await make_user(Rol.analista)).email)
    assert (await _proyectos(client))[SUCRE]["items"][0]["caso"]["codigo"] == codigo


async def test_mapa_proyectos_caso_skips_vigilancia(client, institucion, make_user):
    async with SessionLocal() as s:
        vigilado = _nuevo_caso(institucion.id, TipoOrigen.pliego, "vigilancia", "crisis", SUCRE)
        p = _proyecto(SUCRE, estado="paralizado")
        s.add_all([vigilado, p])
        await s.flush()
        s.add(Palanca(caso_id=vigilado.id, proyecto_id=p.id, distancia_km=0, trabas=["paralizado"]))
        await s.commit()
    await login(client, (await make_user(Rol.analista)).email)
    assert (await _proyectos(client))[SUCRE]["items"][0]["caso"] is None


# ---- block 3 review (B3-60, B3-62) ---------------------------------------------------------


async def test_b3_62_series_counts_every_case_of_the_week_closed_too(
    client, institucion, make_user
):
    hoy = hoy_la_paz()
    async with SessionLocal() as s:
        for estado in ("conflicto", "cerrado", "vigilancia"):
            c = _nuevo_caso(institucion.id, TipoOrigen.pliego, estado, "manifiesta", SUCRE)
            c.fecha_inicio = hoy
            s.add(c)
        await s.commit()
    await login(client, (await make_user(Rol.analista)).email)
    semanas = (await client.get("/api/mapa/serie")).json()["semanas"]
    assert semanas[-1]["casos"] == 3  # not only the one still active today
    assert semanas[-1]["en_curso"] is True and semanas[-2]["en_curso"] is False
    solo = (await client.get("/api/mapa/serie", params={"estado": "cerrado"})).json()["semanas"]
    assert solo[-1]["casos"] == 1  # an explicit state still filters


async def test_b3_60_municipality_list_follows_the_map_filters(client, institucion, make_user):
    hoy = hoy_la_paz()
    async with SessionLocal() as s:
        for tipo, dias in (
            (TipoOrigen.pliego, 0),
            (TipoOrigen.acuerdo, 0),
            (TipoOrigen.pliego, 200),
        ):
            c = _nuevo_caso(institucion.id, tipo, "conflicto", "manifiesta", SUCRE)
            c.fecha_inicio = hoy - timedelta(days=dias)
            s.add(c)
        await s.commit()
    await login(client, (await make_user(Rol.analista)).email)
    todos = (await client.get("/api/mapa/casos", params={"municipio": SUCRE})).json()
    assert todos["total"] == 3 and len(todos["items"]) == 3
    assert {"id", "codigo", "titulo", "fase", "organizacion"} <= set(todos["items"][0])
    pliegos = (
        await client.get("/api/mapa/casos", params={"municipio": SUCRE, "tipo": "pliego"})
    ).json()
    assert pliegos["total"] == 2
    periodo = {"municipio": SUCRE, "desde": (hoy - timedelta(days=30)).isoformat()}
    assert (await client.get("/api/mapa/casos", params=periodo)).json()["total"] == 2
    corto = (await client.get("/api/mapa/casos", params={"municipio": SUCRE, "limit": 2})).json()
    assert corto["total"] == 3 and len(corto["items"]) == 2  # a cut list says how many there are


async def test_b3_60_municipality_list_is_scoped_and_closed_to_the_tv(
    client, institucion, make_user
):
    await _datos(institucion)  # includes another institution's case in Cochabamba
    await login(client, (await make_user(Rol.analista)).email)
    r = (await client.get("/api/mapa/casos", params={"municipio": COCHABAMBA})).json()
    assert r["total"] == 1
    await login(client, (await make_user(Rol.pantalla)).email)
    assert (await client.get("/api/mapa/casos", params={"municipio": SUCRE})).status_code == 403
