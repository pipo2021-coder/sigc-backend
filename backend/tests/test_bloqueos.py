import itertools
import json
import uuid
from datetime import UTC, date, datetime

import pytest
from geoalchemy2.types import Geography
from sqlalchemy import cast, func, select, text

from app.core.db import SessionLocal
from app.models import Caso, Entidad, Evento, Municipio, Propuesta, Proyecto, Servicio
from app.models.base import Alcance, Calidad, Origen, Rol
from app.models.caso import TipoOrigen
from app.models.demanda import Demanda
from app.services import bloqueos
from app.services.prisma import CONCLUIDOS, presente
from app.services.red_vial import cargar_red_vial
from app.services.servicios import cargar_servicios
from tests.conftest import codigo_caso, login

_ids = itertools.count(9_500_000)
RUTA = 990104
KM = 1 / 106.5  # ~1 km of longitude at this latitude, in degrees (rough)


@pytest.fixture
async def mundo(tmp_path):
    """A 10 km section through a real municipality, one project there, one far away."""
    async with SessionLocal() as s:
        ine, lon, lat = (
            await s.execute(
                text(
                    "SELECT codigo_ine, ST_X(ST_PointOnSurface(geom)), "
                    "ST_Y(ST_PointOnSurface(geom)) FROM municipio WHERE geom IS NOT NULL "
                    "ORDER BY codigo_ine LIMIT 1"
                )
            )
        ).one()
        lejos = await s.scalar(
            text(
                "SELECT codigo_ine FROM municipio WHERE geom IS NOT NULL AND ST_Distance("
                "geom::geography, ST_SetSRID(ST_MakePoint(:x, :y), 4326)::geography) > 40000 "
                "ORDER BY codigo_ine LIMIT 1"
            ),
            {"x": lon, "y": lat},
        )
        f = {
            "type": "Feature",
            "properties": {
                "RUTA": RUTA, "Tramo": "TX", "De": "Alfa", "A": "Beta", "DEPTO": "Oruro",
                "LONGITUD": 10.0,
            },
            "geometry": {
                "type": "LineString",
                "coordinates": [[lon - 5 * KM, lat], [lon + 5 * KM, lat]],
            },
        }  # fmt: skip
        p = tmp_path / "red.geojson"
        p.write_text(json.dumps({"type": "FeatureCollection", "features": [f]}))
        await cargar_red_vial(s, json.loads(p.read_text()), p.parent)
        await s.commit()
    return {"ine": ine, "lon": lon, "lat": lat, "lejos": lejos}


async def _proyecto(ine, estado="ejecucion", avance=40):
    async with SessionLocal() as s:
        p = Proyecto(
            prisma_id=next(_ids), nombre=f"Proyecto {uuid.uuid4().hex[:6]}",
            municipio_ine=ine, estado=estado, avance_fisico=avance,
            origen=Origen.prisma, calidad=Calidad.original,
        )  # fmt: skip
        s.add(p)
        await s.commit()
        return str(p.id)


async def _caso(institucion):
    async with SessionLocal() as s:
        c = Caso(
            id=uuid.uuid4(), codigo=codigo_caso(), tipo_origen=TipoOrigen.conflicto,
            titulo="Caso", estado="en_atencion", alcance=Alcance.nacional,
            institucion_propietaria_id=institucion.id, origen=Origen.simat,
            calidad=Calidad.original,
        )  # fmt: skip
        s.add(c)
        await s.commit()
        return c


def _body(m, dx_km=0.0, dy_km=0.0, **extra):
    return {
        "estado": "activo",
        "inicio": "2026-10-30T12:00:00Z",
        "lon": m["lon"] + dx_km * KM,
        "lat": m["lat"] + dy_km * KM,
        **extra,
    }


async def _fusiones(*ids):
    async with SessionLocal() as s:
        return list(
            await s.scalars(
                select(Propuesta).where(
                    Propuesta.objeto_tipo == "fusion_bloqueo",
                    Propuesta.objeto_id.in_([uuid.UUID(i) for i in ids]),
                )
            )
        )


async def test_create_without_case_is_located(client, institucion, make_user, mundo):
    await login(client, (await make_user(Rol.analista)).email)
    r = await client.post("/api/bloqueos", json=_body(mundo, fuente="https://noticia/1"))
    assert r.status_code == 201, r.text
    b = r.json()
    assert b["caso"] is None and b["fuentes"] == ["https://noticia/1"]
    u = b["ubicacion"]
    assert u["texto"].startswith(f"Ruta {RUTA} · tramo Alfa – Beta (Oruro) · km 5.0 del tramo")
    assert u["texto"].endswith("(sentido sin confirmar)")
    assert (u["ruta"], u["km_manual"], u["fuera_de_red"]) == (str(RUTA), False, False)
    async with SessionLocal() as s:
        e = await s.get(Evento, uuid.UUID(b["id"]))
        assert e.institucion_id == institucion.id and e.caso_id is None and e.tramo_id is not None
    assert (await client.get(f"/api/bloqueos/{b['id']}")).json()["id"] == b["id"]
    assert b["id"] in {x["id"] for x in (await client.get("/api/bloqueos")).json()}


async def test_hand_typed_km_wins(client, make_user, mundo):
    await login(client, (await make_user(Rol.analista)).email)
    b = (await client.post("/api/bloqueos", json=_body(mundo, progresiva_km=37))).json()
    u = b["ubicacion"]
    assert u["km_manual"] is True and u["km"] == 37
    assert u["texto"].endswith("km 37 (cargado a mano)") and u["ruta"] == str(RUTA)


async def test_off_network_point_saved_flagged_no_proposal_impact_by_distance(
    client, make_user, mundo
):
    await _proyecto(mundo["ine"])
    concluido = await _proyecto(mundo["ine"], estado="conclusion")
    lejos = await _proyecto(mundo["lejos"])
    await login(client, (await make_user(Rol.analista)).email)
    ya = (await client.post("/api/bloqueos", json=_body(mundo))).json()
    r = await client.post("/api/bloqueos", json=_body(mundo, dx_km=1, dy_km=2.5 * 106.5 / 111))
    assert r.status_code == 201
    b = r.json()
    assert b["ubicacion"]["fuera_de_red"] is True and b["ubicacion"]["ruta"] is None
    assert b["ubicacion"]["lat"] is not None
    assert await _fusiones(ya["id"], b["id"]) == []
    ids = {p["id"] for p in b["impacto"]["proyectos"]}
    assert b["impacto"]["proyectos_total"] >= 1
    # the 5-project cap can hide ours behind others in a shared DB: check through the service
    async with SessionLocal() as s:
        e = await s.get(Evento, uuid.UUID(b["id"]))
        i = await bloqueos.impacto(s, e, date(2026, 11, 2))
    assert i["proyectos_total"] >= 1 and len(i["proyectos"]) <= 5
    assert concluido not in ids and lejos not in ids


async def test_impact_includes_zone_excludes_concluded_and_far(make_user, institucion, mundo):
    cerca = await _proyecto(mundo["ine"])
    concluido = await _proyecto(mundo["ine"], estado="conclusion")
    lejos = await _proyecto(mundo["lejos"])
    async with SessionLocal() as s:
        e = Evento(
            tipo_evento_id="bloqueo", estado="activo", institucion_id=institucion.id,
            municipio_ine=mundo["ine"], origen=Origen.manual,
        )  # fmt: skip
        s.add(e)
        await s.flush()
        await bloqueos.ubicar_evento(s, e, mundo["lon"], mundo["lat"])
        mio = select(Evento.geom).where(Evento.id == e.id).scalar_subquery()
        filas = (
            await s.execute(
                select(Proyecto.id)
                .join(Municipio, Municipio.codigo_ine == Proyecto.municipio_ine)
                .where(
                    func.coalesce(Proyecto.estado, "").not_in(CONCLUIDOS),
                    presente(),
                    func.ST_DWithin(cast(Municipio.geom, Geography), cast(mio, Geography), 30000),
                )
            )
        ).all()
        i = await bloqueos.impacto(s, e, date(2026, 11, 2))
        await s.rollback()
    en_zona = {str(f[0]) for f in filas}
    assert cerca in en_zona and concluido not in en_zona and lejos not in en_zona
    assert i["proyectos_total"] == len(en_zona)
    assert {p["id"] for p in i["proyectos"]} <= en_zona and len(i["proyectos"]) <= 5


async def test_other_institution_gets_404(client, make_user, mundo):
    await login(client, (await make_user(Rol.analista)).email)
    b = (await client.post("/api/bloqueos", json=_body(mundo))).json()
    async with SessionLocal() as s:
        otra = Entidad(nombre="Otra", nivel=Alcance.nacional, origen=Origen.manual)
        s.add(otra)
        await s.commit()
    await login(client, (await make_user(Rol.analista, institucion_id=otra.id)).email)
    assert (await client.get(f"/api/bloqueos/{b['id']}")).status_code == 404
    assert b["id"] not in {x["id"] for x in (await client.get("/api/bloqueos")).json()}
    r = await client.patch(f"/api/bloqueos/{b['id']}", json={"estado": "levantado"})
    assert r.status_code == 404
    r = await client.patch(f"/api/eventos/{b['id']}", json={"estado": "levantado"})
    assert r.status_code == 404


async def test_patch_loose_event_via_eventos_endpoint(client, make_user, mundo):
    await login(client, (await make_user(Rol.analista)).email)
    b = (await client.post("/api/bloqueos", json=_body(mundo))).json()
    r = await client.patch(
        f"/api/eventos/{b['id']}", json={"estado": "levantado", "fin": "2026-11-01T12:00:00Z"}
    )
    assert r.status_code == 200
    b2 = (await client.get(f"/api/bloqueos/{b['id']}")).json()
    assert b2["estado"] == "levantado" and b2["dias"].startswith("duró")
    # lifted: only listed when asked (recent)
    assert b["id"] not in {x["id"] for x in (await client.get("/api/bloqueos")).json()}
    sel = (await client.get("/api/bloqueos", params={"levantados": "true"})).json()
    assert b["id"] in {x["id"] for x in sel}


async def test_link_and_unlink_case(client, institucion, make_user, mundo):
    await login(client, (await make_user(Rol.analista)).email)
    caso = await _caso(institucion)
    b = (await client.post("/api/bloqueos", json=_body(mundo))).json()
    r = await client.patch(f"/api/bloqueos/{b['id']}", json={"caso_id": str(caso.id)})
    assert r.json()["caso"]["codigo"] == caso.codigo
    r = await client.patch(f"/api/bloqueos/{b['id']}", json={"caso_id": None})
    assert r.json()["caso"] is None


@pytest.mark.usefixtures("sin_aplicacion_automatica")
async def test_duplicate_proposes_merge_and_approval_merges(client, make_user, mundo):
    await login(client, (await make_user(Rol.analista)).email)
    a = (await client.post("/api/bloqueos", json=_body(mundo, fuente="fuente A"))).json()
    b = (
        await client.post(
            "/api/bloqueos",
            json=_body(mundo, dx_km=3, inicio="2026-10-31T12:00:00Z", fuente="fuente B"),
        )
    ).json()
    props = await _fusiones(a["id"], b["id"])
    assert len(props) == 1
    p = props[0]
    assert p.contenido["sobrevive_id"] == a["id"] and p.contenido["fusionar_id"] == b["id"]
    det = (await client.get(f"/api/propuestas/{p.id}")).json()
    ctx = det["contexto"]
    assert {ctx["sobrevive"]["id"], ctx["fusionar"]["id"]} == {a["id"], b["id"]}
    r = await client.post(
        f"/api/propuestas/{p.id}/corregir", json={"correccion": {}, "motivo": "xxx"}
    )
    assert r.status_code == 422
    assert (await client.post(f"/api/propuestas/{p.id}/aprobar")).status_code == 200
    survivor = (await client.get(f"/api/bloqueos/{a['id']}")).json()
    assert survivor["fuentes"] == ["fuente A", "fuente B"]
    ids = {x["id"] for x in (await client.get("/api/bloqueos")).json()}
    assert a["id"] in ids and b["id"] not in ids
    async with SessionLocal() as s:
        otro = await s.get(Evento, uuid.UUID(b["id"]))
        assert str(otro.fusionado_en_id) == a["id"]


async def test_different_cases_no_merge_proposal(client, institucion, make_user, mundo):
    await login(client, (await make_user(Rol.analista)).email)
    c1, c2 = await _caso(institucion), await _caso(institucion)
    a = (await client.post("/api/bloqueos", json=_body(mundo, caso_id=str(c1.id)))).json()
    b = (await client.post("/api/bloqueos", json=_body(mundo, dx_km=3, caso_id=str(c2.id)))).json()
    assert await _fusiones(a["id"], b["id"]) == []


def _ev(inicio, estado="activo", fin=None):
    return Evento(inicio=inicio, fin=fin, estado=estado)


def test_day_count():
    ini = datetime(2026, 11, 1, 3, 0, tzinfo=UTC)  # 23:00 of Oct 31 in La Paz
    e = _ev(ini)
    assert bloqueos.dia_n(e, date(2026, 10, 31)) == 1
    assert bloqueos.texto_dias(e, date(2026, 11, 2)) == "día 3"
    lev = _ev(ini, "levantado", datetime(2026, 11, 5, 16, 0, tzinfo=UTC))
    assert bloqueos.texto_dias(lev, date(2026, 12, 1)) == "duró 6 días"
    uno = _ev(ini, "levantado", ini)
    assert bloqueos.texto_dias(uno, date(2026, 12, 1)) == "duró 1 día"


def test_announced_blockade_has_no_day_count():
    # An announced blockade has not started: its date is the letter's or the one announced.
    pasado = _ev(datetime(2026, 11, 2, 4, 0, tzinfo=UTC), "anunciado")
    # B3-38: its date passed and nobody said whether it started
    assert bloqueos.texto_dias(pasado, date(2026, 11, 5)) == "anunciado (02/11): ¿empezó?"
    assert bloqueos.texto_dias(pasado, date(2026, 11, 2)) == "por iniciar"
    futuro = _ev(datetime(2026, 11, 7, 10, 0, tzinfo=UTC), "anunciado")
    assert bloqueos.texto_dias(futuro, date(2026, 11, 5)) == "desde el 07/11"


async def test_non_blockade_event_keeps_typed_point_unsnapped(
    client, institucion, make_user, mundo
):
    await login(client, (await make_user(Rol.analista)).email)
    caso = await _caso(institucion)
    r = await client.post(
        f"/api/casos/{caso.id}/eventos",
        json={
            "tipo_evento": "marcha",
            "estado": "activo",
            "lon": mundo["lon"],
            "lat": mundo["lat"],
        },
    )
    assert r.status_code == 201
    async with SessionLocal() as s:
        e = await s.get(Evento, uuid.UUID(r.json()["id"]))
        x, y = (
            await s.execute(select(func.ST_X(Evento.geom), func.ST_Y(Evento.geom)).where(
                Evento.id == e.id))
        ).one()  # fmt: skip
        assert (x, y) == pytest.approx((mundo["lon"], mundo["lat"]))
        assert e.tramo_id is None and e.ruta is None and e.fuera_de_red is False


@pytest.mark.usefixtures("sin_aplicacion_automatica")
async def test_approving_merge_after_lifting_is_409(client, make_user, mundo):
    await login(client, (await make_user(Rol.analista)).email)
    a = (await client.post("/api/bloqueos", json=_body(mundo))).json()
    b = (await client.post("/api/bloqueos", json=_body(mundo, dx_km=3))).json()
    (p,) = await _fusiones(a["id"], b["id"])
    lev = await client.patch(
        f"/api/bloqueos/{a['id']}", json={"estado": "levantado", "fin": "2026-11-01T12:00:00Z"}
    )
    r = await client.post(f"/api/propuestas/{p.id}/aprobar")
    assert r.status_code == 409, (lev.text, r.text)
    ids = {x["id"]: x for x in (await client.get("/api/bloqueos")).json()}
    assert b["id"] in ids and ids[b["id"]]["estado"] == "activo"
    async with SessionLocal() as s:
        assert (await s.get(Evento, uuid.UUID(b["id"]))).fusionado_en_id is None


async def test_off_network_keeps_typed_route(client, make_user, mundo):
    await login(client, (await make_user(Rol.analista)).email)
    b = (
        await client.post("/api/bloqueos", json=_body(mundo, dy_km=30, ruta="Camino vecinal X"))
    ).json()
    assert b["ubicacion"]["fuera_de_red"] is True and b["ubicacion"]["ruta"] == "Camino vecinal X"


async def test_lifting_without_fin_sets_fin(client, make_user, mundo):
    await login(client, (await make_user(Rol.analista)).email)
    b = (await client.post("/api/bloqueos", json=_body(mundo))).json()
    r = await client.patch(f"/api/bloqueos/{b['id']}", json={"estado": "levantado"})
    assert r.json()["fin"] is not None
    sel = (await client.get("/api/bloqueos", params={"levantados": "true"})).json()
    assert b["id"] in {x["id"] for x in sel}


async def test_merged_event_gets_no_proposal(institucion, make_user, mundo):
    async with SessionLocal() as s:
        base = dict(tipo_evento_id="bloqueo", estado="activo", institucion_id=institucion.id,
                    origen=Origen.manual, inicio=datetime(2026, 10, 30, tzinfo=UTC))  # fmt: skip
        a, b = Evento(**base), Evento(**base)
        s.add_all([a, b])
        await s.flush()
        await bloqueos.ubicar_evento(s, a, mundo["lon"], mundo["lat"])
        await bloqueos.ubicar_evento(s, b, mundo["lon"] + 2 * KM, mundo["lat"])
        b.fusionado_en_id = a.id
        await s.flush()
        assert await bloqueos.proponer_fusion(s, b) is None
        await s.rollback()


async def test_linking_case_triggers_creation_effects_once(
    client, institucion, make_user, mundo, monkeypatch
):
    from app.services import escalamiento, riesgo_cola

    subidas, marcas = [], []

    async def subir(session, caso_id, evento_id, ahora):
        subidas.append((caso_id, evento_id))

    monkeypatch.setattr(escalamiento, "subir_evento", subir)
    monkeypatch.setattr(riesgo_cola, "marcar", lambda session, cid: marcas.append(cid))
    await login(client, (await make_user(Rol.analista)).email)
    caso = await _caso(institucion)
    b = (await client.post("/api/bloqueos", json=_body(mundo))).json()
    assert subidas == [] and marcas == []
    await client.patch(f"/api/bloqueos/{b['id']}", json={"caso_id": str(caso.id)})
    assert [c for c, _ in subidas] == [caso.id] and marcas == [caso.id]
    await client.patch(f"/api/bloqueos/{b['id']}", json={"caso_id": None})
    assert len(subidas) == 1 and len(marcas) == 1


async def test_times_are_serialized_in_la_paz(client, make_user, mundo):
    await login(client, (await make_user(Rol.analista)).email)
    b = (await client.post("/api/bloqueos", json=_body(mundo))).json()
    assert b["inicio"] == "2026-10-30T08:00:00-04:00"  # stored at 12:00 UTC
    r = await client.patch(
        f"/api/bloqueos/{b['id']}", json={"estado": "levantado", "fin": "2026-11-01T12:00:00Z"}
    )
    assert r.json()["fin"] == "2026-11-01T08:00:00-04:00"


@pytest.mark.usefixtures("sin_aplicacion_automatica")
async def test_merge_survivor_takes_livelier_estado_and_enters_daily_run(client, make_user, mundo):
    from app.services import aviso_bloqueos

    await login(client, (await make_user(Rol.analista)).email)
    a = (await client.post("/api/bloqueos", json=_body(mundo, estado="anunciado"))).json()
    b = (
        await client.post(
            "/api/bloqueos", json=_body(mundo, dx_km=3, inicio="2026-10-31T12:00:00Z")
        )
    ).json()
    [p] = await _fusiones(a["id"], b["id"])
    assert (await client.post(f"/api/propuestas/{p.id}/aprobar")).status_code == 200
    assert (await client.get(f"/api/bloqueos/{a['id']}")).json()["estado"] == "activo"
    async with SessionLocal() as s:  # what the daily run selects: not merged, in _VIVOS
        e = await s.get(Evento, uuid.UUID(a["id"]))
        assert e.estado in aviso_bloqueos._VIVOS and e.fusionado_en_id is None


async def test_fuentes_only_for_roles_that_validate(client, make_user, mundo):
    await login(client, (await make_user(Rol.analista)).email)
    b = (await client.post("/api/bloqueos", json=_body(mundo, fuente="https://n/1"))).json()
    assert b["fuentes"] == ["https://n/1"]
    for rol, esperado in (
        (Rol.admin, ["https://n/1"]), (Rol.analista, ["https://n/1"]),
        (Rol.autoridad, []), (Rol.consulta, []),
    ):  # fmt: skip
        await login(client, (await make_user(rol)).email)
        r = await client.get(f"/api/bloqueos/{b['id']}")
        assert r.json()["fuentes"] == esperado, rol
        lista = {x["id"]: x for x in (await client.get("/api/bloqueos")).json()}
        assert lista[b["id"]]["fuentes"] == esperado, rol


async def test_moving_link_from_case_a_to_b_runs_effects_on_b(
    client, institucion, make_user, mundo, monkeypatch
):
    from app.services import escalamiento, riesgo_cola

    subidas = []

    async def subir(session, caso_id, evento_id, ahora):
        subidas.append(caso_id)

    monkeypatch.setattr(escalamiento, "subir_evento", subir)
    monkeypatch.setattr(riesgo_cola, "marcar", lambda session, cid: None)
    await login(client, (await make_user(Rol.analista)).email)
    ca, cb = await _caso(institucion), await _caso(institucion)
    b = (await client.post("/api/bloqueos", json=_body(mundo))).json()
    await client.patch(f"/api/bloqueos/{b['id']}", json={"caso_id": str(ca.id)})
    await client.patch(f"/api/bloqueos/{b['id']}", json={"caso_id": str(cb.id)})
    assert subidas == [ca.id, cb.id]


async def _alertas_de(bid, tipo):
    from app.models import Alerta

    async with SessionLocal() as s:
        return list(
            await s.scalars(
                select(Alerta).where(Alerta.objeto_id == uuid.UUID(bid), Alerta.tipo == tipo)
            )
        )


async def test_reopening_clears_fin_and_second_lift_sends_no_new_notice(client, make_user, mundo):
    from app.models.alerta import TipoAlerta

    await login(client, (await make_user(Rol.analista)).email)
    b = (await client.post("/api/bloqueos", json=_body(mundo))).json()
    url = f"/api/bloqueos/{b['id']}"
    assert (await client.patch(url, json={"estado": "levantado"})).json()["fin"] is not None
    r = await client.patch(url, json={"estado": "activo"})
    assert r.json()["estado"] == "activo" and r.json()["fin"] is None
    r = await client.patch(url, json={"estado": "levantado"})
    assert r.json()["fin"] is not None
    assert len(await _alertas_de(b["id"], TipoAlerta.bloqueo_levantado)) == 1


async def test_reopening_from_the_edit_form_clears_the_old_fin(client, make_user, mundo):
    # The edit form resends the fin it was loaded with: reopening must still clear it.
    await login(client, (await make_user(Rol.analista)).email)
    b = (await client.post("/api/bloqueos", json=_body(mundo))).json()
    url = f"/api/bloqueos/{b['id']}"
    fin = (await client.patch(url, json={"estado": "levantado"})).json()["fin"]
    r = await client.patch(url, json={"estado": "activo", "fin": fin[:16]})
    assert r.status_code == 200 and r.json()["estado"] == "activo" and r.json()["fin"] is None


async def test_created_as_levantado_sends_no_levantado_notice(client, make_user, mundo):
    from app.models.alerta import TipoAlerta

    await login(client, (await make_user(Rol.analista)).email)
    r = await client.post(
        "/api/bloqueos", json=_body(mundo, estado="levantado", fin="2026-10-31T12:00:00Z")
    )
    assert r.status_code == 201, r.text
    assert await _alertas_de(r.json()["id"], TipoAlerta.bloqueo_levantado) == []


def test_ubicacion_texto_is_public():
    assert bloqueos.ubicacion_texto(Evento(ruta="4")) == "Ruta 4"


async def test_vista_carries_who_why_and_press_notes_for_every_role(
    client, institucion, make_user, mundo
):
    from app.models import CasoActor, Organizacion  # noqa: PLC0415
    from app.models.caso import RolActor  # noqa: PLC0415
    from app.models.catalogs import Sector  # noqa: PLC0415
    from app.models.medios import FuenteMedio, Noticia  # noqa: PLC0415

    async with SessionLocal() as s:
        sector = (await s.scalars(select(Sector))).first()
        caso = Caso(id=uuid.uuid4(), codigo=codigo_caso(), tipo_origen=TipoOrigen.conflicto,
                    titulo="C", estado="en_atencion", alcance=Alcance.nacional,
                    descripcion="d" * 400, institucion_propietaria_id=institucion.id,
                    sector_id=sector.codigo, origen=Origen.manual,
                    calidad=Calidad.original)  # fmt: skip
        org = Organizacion(nombre_normalizado=f"Org {uuid.uuid4().hex[:6]}", origen=Origen.manual)
        medio = f"Medio {uuid.uuid4().hex[:6]}"  # unique: the test DB is shared
        f = FuenteMedio(nombre=medio, url_base="https://x.test", estrategia="rss",
                        url_listado="https://x.test/f")  # fmt: skip
        s.add_all([caso, org, f])
        await s.flush()
        s.add(CasoActor(caso_id=caso.id, organizacion_id=org.id, rol=RolActor.demandante))
        vieja = Noticia(fuente_id=f.id, url=f"https://x.test/{uuid.uuid4().hex}", titulo="Tv",
                        publicada_at=datetime(2026, 11, 5, 8, tzinfo=UTC))  # fmt: skip
        nueva = Noticia(fuente_id=f.id, url=f"https://x.test/{uuid.uuid4().hex}", titulo="Tn",
                        publicada_at=datetime(2026, 11, 5, 12, tzinfo=UTC), cuerpo="c" * 900,
                        imagen_url="https://x.test/n.jpg")  # fmt: skip
        s.add_all([vieja, nueva])
        await s.flush()
        # what the media detector read: the proposal behind the newest note
        prop = Propuesta(agente="medios", objeto_tipo="evento_medios", contenido={
            "institucion_id": str(institucion.id),
            "evento": {"resumen": "Comunarios cierran la ruta", "organizacion": "Los Comunarios"},
            "notas": [{"noticia_id": str(nueva.id), "cita": "Cerramos la ruta"}],
        })  # fmt: skip
        s.add(prop)
        await s.flush()
        nueva.evento_propuesta_id = prop.id
        await s.commit()
        caso_id, org_nombre, sector_nombre = caso.id, org.nombre_normalizado, sector.nombre
        urls = [vieja.url, nueva.url]
    assert medio
    await login(client, (await make_user(Rol.analista)).email)
    b = (await client.post("/api/bloqueos", json=_body(mundo, fuente=urls[0]))).json()
    assert (
        b["caso"] is None and len(b["notas"]) == 1 and b["imagen"] is None and b["sinopsis"] is None
    )
    async with SessionLocal() as s:  # a press-born blockade keeps every note it came from
        e = await s.get(Evento, uuid.UUID(b["id"]))
        e.fuentes = ["ABC", *urls]
        await s.commit()
    r = await client.patch(f"/api/bloqueos/{b['id']}", json={"caso_id": str(caso_id)})
    v = r.json()
    assert v["caso"]["organizacion"] == org_nombre and v["caso"]["sector"] == sector_nombre
    assert v["caso"]["descripcion"] == "d" * 300
    assert [n["titulo"] for n in v["notas"]] == ["Tn", "Tv"]  # newest first
    assert set(v["notas"][0]) == {
        "noticia_id", "medio", "titulo", "url", "publicada_at", "resumen", "cita"
    }  # fmt: skip
    assert v["notas"][0]["resumen"] == "c" * 600 and v["notas"][0]["cita"] == "Cerramos la ruta"
    assert v["notas"][1]["cita"] is None
    assert v["sinopsis"] == "Comunarios cierran la ruta" and v["organizacion"] == "Los Comunarios"
    assert v["notas"][0]["medio"] == medio and v["imagen"] == "https://x.test/n.jpg"
    # press notes are public: a role without `validar` sees them while `fuentes` stays hidden
    await login(client, (await make_user(Rol.consulta)).email)
    v = (await client.get(f"/api/bloqueos/{b['id']}")).json()
    assert v["fuentes"] == [] and len(v["notas"]) == 2 and v["imagen"] == "https://x.test/n.jpg"


async def _servicio(tipo, lon, lat, nombre=None, ambito=None, municipio=None, detalle=None):
    # raw SQL: the audit hook assigns UUID ids to ORM inserts, `servicio` has a serial id
    async with SessionLocal() as s:
        i = await s.scalar(
            text(
                "INSERT INTO servicio (tipo, nombre, municipio, ambito, detalle, geom) VALUES "
                "(:t, :n, :m, :a, CAST(:d AS jsonb), ST_SetSRID(ST_MakePoint(:x, :y), 4326)) "
                "RETURNING id"
            ),
            {"t": tipo, "n": nombre, "m": municipio, "a": ambito,
             "d": json.dumps(detalle or {}), "x": lon, "y": lat},
        )  # fmt: skip
        await s.commit()
        return i


async def _borrar_servicios(*ids):
    async with SessionLocal() as s:
        await s.execute(text("DELETE FROM servicio WHERE id = ANY(:i)"), {"i": list(ids)})
        await s.commit()


def _fc(*props_xy):
    return json.dumps(
        {"type": "FeatureCollection", "features": [
            {"type": "Feature", "properties": p,
             "geometry": {"type": "Point", "coordinates": [x, y]}}
            for p, x, y in props_xy
        ]}
    )  # fmt: skip


async def test_cargar_servicios_from_files(tmp_path):
    (tmp_path / "salud.geojson").write_text(_fc(
        ({"nombre": "Posta Uno", "codsnis": "1", "municipio": "Oruro", "red_salud": "R1",
          "nivel": "Primer nivel", "tipo_establecimiento": "Puesto de salud",
          "subsector": "Publico"}, -67.1, -17.9),
    ))  # fmt: skip
    (tmp_path / "educacion.geojson").write_text(_fc(
        ({"nombre": "R", "municipio": "Oruro"}, -67.2, -17.9),
        ({"nombre": "U", "municipio": "Oruro"}, -67.3, -17.9),
    ))  # fmt: skip
    async with SessionLocal() as s:
        assert await cargar_servicios(s, str(tmp_path)) == {"salud": 1, "educacion": 2}
        await s.commit()
    async with SessionLocal() as s:
        filas = (await s.scalars(select(Servicio).order_by(Servicio.id))).all()
        await s.execute(text("TRUNCATE servicio"))
        await s.commit()
    salud, *edu = filas
    assert salud.nombre == "Posta Uno" and salud.ambito is None
    assert salud.detalle["nivel"] == "Primer nivel" and salud.detalle["codsnis"] == "1"
    assert [(x.nombre, x.ambito, x.detalle) for x in edu] == [
        (None, "rural", {}),
        (None, "urbano", {}),
    ]


async def test_padron_replaces_the_anonymous_schools(tmp_path, mundo):
    from app.services.servicios import cargar_padron_educacion  # noqa: PLC0415

    (tmp_path / "padron.json").write_text(json.dumps([
        {"cod_ue": "1", "name": "  Colegio Uno ", "latitud": mundo["lat"], "longitud": mundo["lon"],
         "fidmun": int(mundo["lejos"])},  # wrong code in the register: the polygon wins
        {"cod_ue": "2", "name": "Mal", "latitud": -64.3, "longitud": -64.3, "fidmun": 10101},
    ]))  # fmt: skip
    async with SessionLocal() as s:
        assert await cargar_padron_educacion(s, str(tmp_path / "padron.json")) == {
            "educacion": 1,
            "omitidas": 1,
        }
        fila = await s.scalar(select(Servicio).where(Servicio.nombre == "Colegio Uno"))
        assert fila.detalle == {"codigo_sie": "1", "municipio_ine": mundo["ine"]}
        nombre = await s.scalar(
            select(Municipio.nombre).where(Municipio.codigo_ine == mundo["ine"])
        )
        assert fila.municipio == nombre and fila.ambito is None
        await s.rollback()


async def test_impact_counts_services_within_radius(institucion, mundo):
    lon, lat = mundo["lon"], mundo["lat"]
    ids = [
        await _servicio("educacion", lon + KM, lat, ambito="rural", municipio="X"),
        await _servicio("educacion", lon, lat + KM, ambito="urbano", municipio="X"),
        await _servicio("educacion", lon + 100 * KM, lat, ambito="rural", municipio="X"),
        await _servicio("salud", lon + 3 * KM, lat, "Lejano-3", municipio="X"),
        await _servicio("salud", lon + KM, lat, "Cercano-1", municipio="X",
                        detalle={"nivel": "N1", "tipo_establecimiento": "Posta"}),
        await _servicio("salud", lon + 2 * KM, lat, "Medio-2", municipio="X"),
        await _servicio("salud", lon + 4 * KM, lat, "Cuarto-4", municipio="X"),
        await _servicio("salud", lon + 100 * KM, lat, "Fuera-100", municipio="X"),
    ]  # fmt: skip
    try:
        async with SessionLocal() as s:
            e = Evento(
                tipo_evento_id="bloqueo", estado="activo", institucion_id=institucion.id,
                municipio_ine=mundo["ine"], origen=Origen.manual,
            )  # fmt: skip
            s.add(e)
            await s.flush()
            await bloqueos.ubicar_evento(s, e, lon, lat)
            i = await bloqueos.impacto(s, e, date(2026, 11, 2))
            await s.rollback()
    finally:
        await _borrar_servicios(*ids)
    assert i["educacion_total"] >= 2 and i["educacion_rural"] >= 1
    assert i["educacion_urbana"] == i["educacion_total"] - i["educacion_rural"]
    assert i["salud_total"] >= 4
    assert [x["nombre"] for x in i["salud"]][:3] == ["Cercano-1", "Medio-2", "Lejano-3"]
    assert len(i["educacion"]) <= 3 and all(
        {"nombre", "codigo", "distancia_km"} <= set(x) for x in i["educacion"]
    )
    assert len(i["salud"]) == 3
    primero = i["salud"][0]
    assert primero["distancia_km"] == pytest.approx(1.0, abs=0.3)
    assert (primero["tipo"], primero["nivel"]) == ("Posta", "N1")


async def test_impact_detail_endpoint(client, institucion, make_user, mundo):
    lon, lat = mundo["lon"], mundo["lat"]
    proy = await _proyecto(mundo["ine"])
    ids = [
        await _servicio("educacion", lon + KM, lat, ambito="rural", municipio="Zeta-Muni"),
        await _servicio("educacion", lon, lat + KM, ambito="urbano", municipio="Zeta-Muni"),
        await _servicio(
            "educacion", lon - KM, lat, ambito=None, municipio="Zeta-Muni"
        ),  # register row
        await _servicio("salud", lon + KM, lat, "Posta-Zeta", municipio="Zeta-Muni"),
    ]
    caso = await _caso(institucion)
    async with SessionLocal() as s:
        s.add(Demanda(
            caso_id=caso.id, numero=1, texto="Vencido-Zeta", plazo=date(2026, 1, 1),
            estado="pendiente", origen=Origen.manual,
        ))  # fmt: skip
        await s.commit()
    try:
        await login(client, (await make_user(Rol.analista)).email)
        b = (await client.post("/api/bloqueos", json=_body(mundo, caso_id=str(caso.id)))).json()
        r = await client.get(f"/api/bloqueos/{b['id']}/impacto")
    finally:
        await _borrar_servicios(*ids)
    assert r.status_code == 200, r.text
    d = r.json()
    assert d["radio_km"] == 30 and d["radio_servicios_km"] == 5 and d["bloqueo"]["id"] == b["id"]
    cercano = d["salud"]["items"][0]
    assert {"red", "subsector", "codsnis"} <= set(cercano)  # the layer's detail travels along
    assert d["bloqueo"]["caso"]["id"] == str(caso.id)
    assert mundo["ine"] in {z["codigo_ine"] for z in d["zona"]}
    assert d["zona"] == sorted(d["zona"], key=lambda z: z["distancia_km"])
    assert proy in {p["id"] for p in d["proyectos"]["items"]}
    assert d["proyectos"]["total"] == len(d["proyectos"]["items"])
    assert "Posta-Zeta" in {x["nombre"] for x in d["salud"]["items"]}
    assert {"municipio": "Zeta-Muni", "rural": 1, "urbana": 1, "total": 3} in d["educacion"][
        "por_municipio"
    ]
    assert d["educacion"]["total"] >= 3
    assert "Vencido-Zeta" in {p["texto"] for p in d["puntos_vencidos"]}
    assert next(p for p in d["puntos_vencidos"] if p["texto"] == "Vencido-Zeta")["plazo"] == (
        "2026-01-01"
    )
    assert d["compromisos_vencidos"] == []


async def test_impact_detail_other_institution_gets_404(client, make_user, mundo):
    await login(client, (await make_user(Rol.analista)).email)
    b = (await client.post("/api/bloqueos", json=_body(mundo))).json()
    async with SessionLocal() as s:
        otra = Entidad(nombre="Otra imp", nivel=Alcance.nacional, origen=Origen.manual)
        s.add(otra)
        await s.commit()
    await login(client, (await make_user(Rol.analista, institucion_id=otra.id)).email)
    assert (await client.get(f"/api/bloqueos/{b['id']}/impacto")).status_code == 404


async def test_blockade_merge_applies_as_system(client, make_user, mundo):
    from app.models.propuesta import EstadoPropuesta

    await login(client, (await make_user(Rol.analista)).email)
    a = (await client.post("/api/bloqueos", json=_body(mundo, fuente="fuente A"))).json()
    b = (
        await client.post(
            "/api/bloqueos",
            json=_body(mundo, dx_km=3, inicio="2026-10-31T12:00:00Z", fuente="fuente B"),
        )
    ).json()
    (p,) = await _fusiones(a["id"], b["id"])
    assert p.estado == EstadoPropuesta.aprobada and p.aprobada_por_sistema
    async with SessionLocal() as s:
        assert str((await s.get(Evento, uuid.UUID(b["id"]))).fusionado_en_id) == a["id"]
