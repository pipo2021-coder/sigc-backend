import uuid

import pytest

from app.core.config import settings
from app.core.db import SessionLocal
from app.models import Entidad
from app.models.base import Alcance, Origen, Rol
from tests.conftest import login

CAPAS = ["departamentos", "red_vial_fundamental", "municipios"]


def _estado(**mapa):
    return {
        "seleccion": None,
        "mapa": {"centro": [-16.5, -64.7], "zoom": 5.5, "capas": CAPAS, **mapa},
        "tv2": {"modo": "feed", "noticia_id": None, "desde": None},
        "tv3": {"modo": "auto", "caso_id": None},
        "pantallas": {"1": "mapa", "2": "medios", "3": "foco"},
    }


async def test_get_without_row_returns_default(client, make_user):
    await login(client, (await make_user(Rol.pantalla)).email)
    r = await client.get("/api/sala")
    assert r.status_code == 200
    assert r.json()["estado"]["mapa"]["capas"] == CAPAS
    assert r.json()["estado"]["pantallas"]["3"] == "plazos"  # TV 3 opens on the agenda
    assert r.json()["actualizado_at"] is None


async def test_put_by_analista_is_seen_by_pantalla_of_same_institution(client, make_user):
    analista, pantalla = await make_user(Rol.analista), await make_user(Rol.pantalla)
    sel = {"origen": "abc", "id": str(uuid.uuid4())}
    await login(client, analista.email)
    r = await client.put("/api/sala", json={**_estado(), "seleccion": sel})
    assert r.status_code == 200
    assert r.json()["actualizado_at"] is not None
    await client.post("/api/auth/logout")
    await login(client, pantalla.email)
    r = await client.get("/api/sala")
    assert r.json()["estado"]["seleccion"] == sel
    assert r.json()["actualizado_at"] is not None


async def test_put_requires_controlar_sala(client, make_user):
    for rol in (Rol.consulta, Rol.pantalla):
        await login(client, (await make_user(rol)).email)
        assert (await client.put("/api/sala", json=_estado())).status_code == 403


async def test_put_invalid_state_is_422_and_keeps_previous(client, make_user):
    await login(client, (await make_user(Rol.analista)).email)
    sel = {"origen": "medios", "id": str(uuid.uuid4())}
    assert (await client.put("/api/sala", json={**_estado(), "seleccion": sel})).status_code == 200
    assert (await client.put("/api/sala", json=_estado(capas=["no_existe"]))).status_code == 422
    malo = {**_estado(), "pantallas": {"4": "mapa"}}
    assert (await client.put("/api/sala", json=malo)).status_code == 422
    assert (await client.get("/api/sala")).json()["estado"]["seleccion"] == sel


async def test_other_institution_does_not_see_state(client, make_user):
    async with SessionLocal() as s:
        otra = Entidad(
            nombre=f"Otra {uuid.uuid4().hex[:6]}", nivel=Alcance.nacional, origen=Origen.manual
        )
        s.add(otra)
        await s.commit()
        otra_id = otra.id
    analista = await make_user(Rol.analista)
    ajeno = await make_user(Rol.pantalla, institucion_id=otra_id)
    await login(client, analista.email)
    sel = {"origen": "abc", "id": str(uuid.uuid4())}
    await client.put("/api/sala", json={**_estado(), "seleccion": sel})
    await client.post("/api/auth/logout")
    await login(client, ajeno.email)
    r = await client.get("/api/sala")
    assert r.json()["estado"]["seleccion"] is None
    assert r.json()["actualizado_at"] is None


async def test_user_without_institution_gets_default(client, make_user):
    await login(client, (await make_user(Rol.analista, institucion_id=None)).email)
    r = await client.get("/api/sala")
    assert r.status_code == 200 and r.json()["actualizado_at"] is None
    r = await client.put("/api/sala", json=_estado())
    assert r.status_code == 409
    assert r.json()["detail"] == "El usuario no tiene institución."


async def test_consecutive_puts_refresh_actualizado_at(client, make_user):
    await login(client, (await make_user(Rol.analista)).email)
    a = (await client.put("/api/sala", json=_estado())).json()["actualizado_at"]
    b = (await client.put("/api/sala", json=_estado(zoom=6))).json()["actualizado_at"]
    assert b > a


async def test_default_tv2_is_tablero(client, make_user):
    await login(client, (await make_user(Rol.pantalla)).email)
    assert (await client.get("/api/sala")).json()["estado"]["pantallas"]["2"] == "tablero"


async def test_put_accepts_tablero_and_patch_keeps_medios(client, make_user):
    await login(client, (await make_user(Rol.analista)).email)
    nuevo = {"1": "mapa", "2": "tablero", "3": "plazos"}
    r = await client.put("/api/sala", json={**_estado(), "pantallas": nuevo})
    assert r.status_code == 200
    r = await client.patch("/api/sala", json={"pantallas": {"2": "medios"}})
    assert r.status_code == 200
    assert r.json()["estado"]["pantallas"]["2"] == "medios"


async def test_put_stores_client_pantallas(client, make_user):
    await login(client, (await make_user(Rol.analista)).email)
    nuevo = {"1": "foco", "2": "plazos", "3": "medios"}
    r = await client.put("/api/sala", json={**_estado(), "pantallas": nuevo})
    assert r.status_code == 200
    assert r.json()["estado"]["pantallas"] == nuevo
    assert (await client.get("/api/sala")).json()["estado"]["pantallas"] == nuevo


async def test_old_state_without_new_fields_gets_defaults(client, make_user):
    await login(client, (await make_user(Rol.analista)).email)
    m = (await client.put("/api/sala", json=_estado())).json()["estado"]["mapa"]
    assert m["propias"] == ["bloqueos"]
    assert m["popup"] is None
    assert m["tramos"] == []
    assert m["filtros"]["estado"] == ""
    assert m["filtros"]["tipos"] == ["pliego", "acuerdo", "conflicto"]


async def test_new_fields_round_trip(client, make_user):
    await login(client, (await make_user(Rol.analista)).email)
    filtros = {
        "tipos": ["pliego"],
        "estado": "abierto",
        "fase": "f1",
        "sector": "s",
        "departamento": "LP",
    }
    popup = {"tipo": "punto", "id": "020101", "capa": None, "lng_lat": [-68.1, -16.5]}
    propias = ["semaforo", "proyectos", "calor_bloqueos"]
    body = _estado(propias=propias, filtros=filtros, popup=popup)
    body["tv2"] = {"modo": "detalle", "noticia_id": None, "desde": "2026-11-06T10:00:00Z"}
    assert (await client.put("/api/sala", json=body)).status_code == 200
    e = (await client.get("/api/sala")).json()["estado"]
    assert e["mapa"]["propias"] == propias
    assert e["mapa"]["filtros"] == filtros
    assert e["mapa"]["popup"] == popup
    assert e["tv2"]["modo"] == "detalle"


@pytest.mark.parametrize(
    "mapa",
    [
        {"propias": ["otra"]},
        {"tramos": [{"capa": "no_existe", "id": "1", "km": 1, "titulo": "Ruta 1"}]},
        {"tramos": [{"capa": "red_vial_fundamental", "id": "1", "km": -1, "titulo": "Ruta 1"}]},
        {"tramos": [{"capa": "departamentos", "id": "1", "km": 1, "titulo": "R"}] * 31},
        {"popup": {"tipo": "x", "id": "1", "capa": None, "lng_lat": [0, 0]}},
        {"popup": {"tipo": "capa", "id": "1", "capa": None, "lng_lat": [0, 0]}},
        {"popup": {"tipo": "capa", "id": "1", "capa": "no_existe", "lng_lat": [0, 0]}},
        {
            "filtros": {
                "tipos": [],
                "estado": "x" * 41,
                "fase": "",
                "sector": "",
                "departamento": "",
            }
        },
    ],
)
async def test_invalid_new_fields_are_422(client, make_user, mapa):
    await login(client, (await make_user(Rol.analista)).email)
    sel = {"origen": "medios", "id": str(uuid.uuid4())}
    assert (await client.put("/api/sala", json={**_estado(), "seleccion": sel})).status_code == 200
    assert (await client.put("/api/sala", json=_estado(**mapa))).status_code == 422
    assert (await client.get("/api/sala")).json()["estado"]["seleccion"] == sel


async def test_response_carries_sondeo_ms(client, make_user, monkeypatch):
    await login(client, (await make_user(Rol.pantalla)).email)
    assert (await client.get("/api/sala")).json()["sondeo_ms"] == 1000
    monkeypatch.setattr(settings, "sala_sondeo_ms", 3000)
    assert (await client.get("/api/sala")).json()["sondeo_ms"] == 3000


async def test_partial_pantallas_is_422(client, make_user):
    await login(client, (await make_user(Rol.analista)).email)
    r = await client.put("/api/sala", json={**_estado(), "pantallas": {"1": "mapa", "2": "medios"}})
    assert r.status_code == 422


def test_sondeo_ms_has_a_floor():
    from pydantic import ValidationError

    from app.core.config import Settings

    with pytest.raises(ValidationError):
        Settings(sala_sondeo_ms=100)
    assert Settings(sala_sondeo_ms=250).sala_sondeo_ms == 250


async def test_tv_scroll_and_department_default_and_round_trip(client, make_user):
    await login(client, (await make_user(Rol.analista)).email)
    r = await client.put("/api/sala", json=_estado())
    assert r.json()["estado"]["tv2"]["desplazamiento"] == 0
    assert r.json()["estado"]["tv3"]["departamento"] is None
    body = {
        **_estado(),
        "tv2": {"modo": "nota", "noticia_id": None, "desde": None, "desplazamiento": 3},
        "tv3": {"modo": "semaforo", "caso_id": None, "departamento": "La Paz"},
    }
    got = (await client.put("/api/sala", json=body)).json()["estado"]
    assert got["tv2"]["desplazamiento"] == 3 and got["tv3"]["departamento"] == "La Paz"


@pytest.mark.parametrize(
    "tv2,tv3",
    [
        ({"modo": "nota", "desplazamiento": -1}, {"modo": "auto"}),
        ({"modo": "nota", "desplazamiento": 51}, {"modo": "auto"}),
        ({"modo": "feed"}, {"modo": "semaforo", "departamento": "Atlántida"}),
    ],
)
async def test_tv_scroll_and_department_are_bounded(client, make_user, tv2, tv3):
    await login(client, (await make_user(Rol.analista)).email)
    r = await client.put("/api/sala", json={**_estado(), "tv2": tv2, "tv3": tv3})
    assert r.status_code == 422


async def test_road_segments_default_and_round_trip(client, make_user):
    from app.schemas.sala import EstadoSala
    from app.services.sala import ESTADO_DEFAULT

    assert ESTADO_DEFAULT["mapa"]["tramos"] == []
    assert EstadoSala.model_validate(ESTADO_DEFAULT).mapa.tramos == []
    await login(client, (await make_user(Rol.analista)).email)
    tramos = [
        {"capa": "red_vial_fundamental", "id": "12", "km": 74.8, "titulo": "Ruta 13 · A → B"},
        {"capa": "red_vial_fundamental", "id": "13", "km": 20.0, "titulo": "Ruta 13 · B → C"},
    ]
    assert (await client.put("/api/sala", json=_estado(tramos=tramos))).status_code == 200
    assert (await client.get("/api/sala")).json()["estado"]["mapa"]["tramos"] == tramos


# ---- block 4 review (B4-62, B4-63, B4-65) ---------------------------------------------------


async def test_b4_62_state_poll_is_not_logged_but_errors_and_other_routes_are(
    client, make_user, caplog
):
    import logging  # noqa: PLC0415

    await login(client, (await make_user(Rol.pantalla)).email)
    with caplog.at_level(logging.INFO, logger="sigc.http"):
        assert (await client.get("/api/sala")).status_code == 200
        await client.get("/api/sala/noticias")
        assert (await client.put("/api/sala", json=_estado())).status_code == 403
    vistos = [(r.method, r.path, r.status) for r in caplog.records if r.name == "sigc.http"]
    assert ("GET", "/api/sala", 200) not in vistos
    assert ("GET", "/api/sala/noticias", 200) in vistos
    assert ("PUT", "/api/sala", 403) in vistos


async def test_b4_63_state_carries_the_server_clock(client, make_user):
    from datetime import UTC, datetime  # noqa: PLC0415

    await login(client, (await make_user(Rol.pantalla)).email)
    ahora = datetime.fromisoformat((await client.get("/api/sala")).json()["ahora"])
    assert abs((datetime.now(UTC) - ahora).total_seconds()) < 60


async def test_b4_65_patch_writes_only_what_it_sends(client, make_user):
    await login(client, (await make_user(Rol.analista)).email)
    sel = {"origen": "abc", "id": str(uuid.uuid4())}
    await client.put("/api/sala", json={**_estado(), "seleccion": sel})
    r = await client.patch(
        "/api/sala", json={"tv3": {"modo": "semaforo"}, "pantallas": {"3": "plazos"}}
    )
    assert r.status_code == 200
    e = r.json()["estado"]
    assert e["seleccion"] == sel and e["mapa"]["zoom"] == 5.5  # untouched keys survive
    assert e["tv3"] == {"modo": "semaforo", "caso_id": None, "departamento": None}
    assert e["pantallas"] == {"1": "mapa", "2": "medios", "3": "plazos"}
    r = await client.patch("/api/sala", json={"seleccion": None, "mapa": {"zoom": 7}})
    e = r.json()["estado"]
    assert e["seleccion"] is None and e["mapa"]["zoom"] == 7 and e["mapa"]["capas"] == CAPAS
    assert e["tv3"]["modo"] == "semaforo"
    assert (await client.get("/api/sala")).json()["estado"] == e


async def test_b4_65_patch_without_row_starts_from_the_default(client, make_user):
    await login(client, (await make_user(Rol.analista)).email)
    r = await client.patch("/api/sala", json={"pantallas": {"3": "foco"}})
    assert r.status_code == 200
    e = r.json()["estado"]
    assert e["pantallas"] == {"1": "mapa", "2": "tablero", "3": "foco"}
    assert e["mapa"]["capas"] == CAPAS and e["tv2"]["modo"] == "feed"


async def test_b4_65_patch_invalid_is_422_and_keeps_previous(client, make_user):
    await login(client, (await make_user(Rol.analista)).email)
    await client.put("/api/sala", json=_estado())
    for malo in (
        {"mapa": {"capas": ["no_existe"]}},
        {"pantallas": {"4": "mapa"}},
        {"tv3": None},
        {"otra_cosa": 1},
    ):
        assert (await client.patch("/api/sala", json=malo)).status_code == 422, malo
    e = (await client.get("/api/sala")).json()["estado"]
    assert e["mapa"]["capas"] == CAPAS and set(e["pantallas"]) == {"1", "2", "3"}


async def test_b4_65_patch_requires_controlar_sala(client, make_user):
    for rol in (Rol.consulta, Rol.pantalla):
        await login(client, (await make_user(rol)).email)
        assert (await client.patch("/api/sala", json={"seleccion": None})).status_code == 403


async def test_rev_patch_stamps_the_write_not_the_start_of_its_transaction(make_user):
    """Two overlapping PATCHes: the one that commits last must carry the later `actualizado_at`
    (`now()` is the start of the transaction, so it could go backwards)."""
    import asyncio  # noqa: PLC0415
    from datetime import datetime  # noqa: PLC0415

    from sqlalchemy import func, select  # noqa: PLC0415

    from app.services import sala  # noqa: PLC0415

    user = await make_user(Rol.analista)
    async with SessionLocal() as s:
        inicio = await s.scalar(select(func.now()))  # the transaction starts here
        await asyncio.sleep(0.05)
        r = await sala.parchar(s, user, {"seleccion": None})
    assert datetime.fromisoformat(r["actualizado_at"]) > inicio


async def test_rev_patch_merges_the_map_filters_key_by_key(client, make_user):
    """A changes the sector, B (with a copy one poll old) changes the department: both stay."""
    await login(client, (await make_user(Rol.analista)).email)
    await client.put("/api/sala", json=_estado())
    assert (
        await client.patch("/api/sala", json={"mapa": {"filtros": {"sector": "agua"}}})
    ).status_code == 200
    r = await client.patch("/api/sala", json={"mapa": {"filtros": {"departamento": "Oruro"}}})
    f = r.json()["estado"]["mapa"]["filtros"]
    assert (f["sector"], f["departamento"]) == ("agua", "Oruro")
    assert f["tipos"] == ["pliego", "acuerdo", "conflicto"] and f["fase"] == ""


async def test_follow_up_map_filter_types_are_the_closed_catalogue(client, make_user):
    await login(client, (await make_user(Rol.analista)).email)
    assert (await client.put("/api/sala", json=_estado())).status_code == 200
    malo = {"mapa": {"filtros": {"tipos": ["nope"]}}}
    assert (await client.patch("/api/sala", json=malo)).status_code == 422
    assert (
        await client.put("/api/sala", json=_estado(filtros={"tipos": ["pliego", "nope"]}))
    ).status_code == 422
    r = await client.patch("/api/sala", json={"mapa": {"filtros": {"tipos": ["conflicto"]}}})
    assert r.status_code == 200
    assert r.json()["estado"]["mapa"]["filtros"]["tipos"] == ["conflicto"]
