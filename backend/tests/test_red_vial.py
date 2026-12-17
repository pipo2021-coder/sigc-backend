import json
from datetime import UTC, datetime

from geoalchemy2 import WKTElement
from sqlalchemy import func, select, text

from app.core.db import SessionLocal
from app.models import Evento, TramoVial
from app.models.base import Origen
from app.services.bloqueos import reubicar_bloqueos, ubicar_evento
from app.services.red_vial import cargar_red_vial, ubicar

# ~0.1 deg of longitude at lat -17 is ~10.6 km; LONGITUD is the section's official length.


def _geojson(tmp_path):
    def f(ruta, tramo, de, a, lat, geom_type="LineString", coords=None):
        coords = coords or [[-66.0, lat], [-65.9, lat]]
        return {
            "type": "Feature",
            "properties": {
                "RUTA": ruta,
                "Tramo": tramo,
                "De": de,
                "A": a,
                "DEPTO": "ORURO",
                "LONGITUD": 10.6,
            },
            "geometry": {"type": geom_type, "coordinates": coords},
        }

    fc = {
        "type": "FeatureCollection",
        "features": [
            f(990001, "T1", "Alfa", "Beta", -17.0),
            f(
                990002,
                "T2",
                "Gama",
                "Delta",
                -17.5,
                "MultiLineString",
                [[[-66.0, -17.5], [-65.9, -17.5]]],
            ),
        ],
    }
    p = tmp_path / "red.geojson"
    p.write_text(json.dumps(fc))
    return p


async def _cargar(s, p):
    return await cargar_red_vial(s, json.loads(p.read_text()), p.parent)


async def _contar(s):
    return (await s.execute(select(func.count()).select_from(TramoVial))).scalar_one()


async def test_ubicar_snaps_to_nearest_section(tmp_path):
    async with SessionLocal() as s:
        assert await _cargar(s, _geojson(tmp_path)) == 2
        await s.commit()
        # 300 m north of the middle of section 1
        u = await ubicar(s, -65.95, -17.0 + 300 / 111_320)
    assert u is not None and u.ruta == 990001 and u.codigo == "T1"
    assert (u.de, u.a, u.departamento) == ("Alfa", "Beta", "ORURO")
    assert abs(u.km - 5.3) < 0.2
    assert abs(u.lat - -17.0) < 1e-6 and abs(u.lon - -65.95) < 1e-6
    assert 250 < u.distancia_m < 350


async def test_ubicar_multilinestring_section(tmp_path):
    async with SessionLocal() as s:
        await _cargar(s, _geojson(tmp_path))
        await s.commit()
        u = await ubicar(s, -65.975, -17.5 + 100 / 111_320)
    assert u.ruta == 990002 and abs(u.km - 2.65) < 0.2


async def test_ubicar_none_beyond_2km(tmp_path):
    async with SessionLocal() as s:
        await _cargar(s, _geojson(tmp_path))
        await s.commit()
        assert await ubicar(s, -65.95, -17.0 + 2500 / 111_320) is None


async def test_reload_replaces_rows(tmp_path):
    p = _geojson(tmp_path)
    async with SessionLocal() as s:
        await _cargar(s, p)
        n1 = await _contar(s)
        assert await _cargar(s, p) == 2
        assert await _contar(s) == n1 == 2
        await s.commit()


def _pt(nombre, lon, lat, clave="localidad"):
    return {
        "type": "Feature",
        "properties": {clave: nombre},
        "geometry": {"type": "Point", "coordinates": [lon, lat]},
    }


def _sec(ruta, de, a, coords):
    return {
        "type": "Feature",
        "properties": {
            "RUTA": ruta,
            "Tramo": "X",
            "De": de,
            "A": a,
            "DEPTO": "ORURO",
            "LONGITUD": 10.6,
        },
        "geometry": {"type": "LineString", "coordinates": coords},
    }


def _escribir(tmp_path, secciones, localidades=(), poblados=()):
    (tmp_path / "red.geojson").write_text(
        json.dumps({"type": "FeatureCollection", "features": secciones})
    )
    for nombre, feats in (("localidades", localidades), ("centros_poblados", poblados)):
        (tmp_path / f"{nombre}.geojson").write_text(
            json.dumps({"type": "FeatureCollection", "features": feats})
        )
    return tmp_path / "red.geojson"


async def test_orients_section_at_de_locality(tmp_path):
    # drawn A -> De (east to west); De "Última" is the west end, with accents and case noise
    sec = _sec(990003, "Ultima ", "Final", [[-65.9, -17.0], [-66.0, -17.0]])
    p = _escribir(tmp_path, [sec], localidades=[_pt("ÚLTIMA", -66.001, -17.0)])
    async with SessionLocal() as s:
        await _cargar(s, p)
        await s.commit()
        cerca_a = await ubicar(s, -65.9, -17.0)
        cerca_de = await ubicar(s, -66.0, -17.0)
    assert cerca_a.sentido_confirmado and cerca_a.km > 10.0
    assert cerca_de.km < 0.2


async def test_orients_by_a_when_only_a_found(tmp_path):
    sec = _sec(990004, "Nadie", "Destino", [[-66.0, -17.0], [-65.9, -17.0]])
    p = _escribir(tmp_path, [sec], poblados=[_pt("Destino", -65.899, -17.0, "nombre_com")])
    async with SessionLocal() as s:
        await _cargar(s, p)
        await s.commit()
        u = await ubicar(s, -65.9, -17.0)
    assert u.sentido_confirmado and u.km > 10.0  # A end is already last: kept


async def test_not_found_keeps_order_unconfirmed(tmp_path):
    sec = _sec(990005, "Nadie", "Nada", [[-65.9, -17.0], [-66.0, -17.0]])
    p = _escribir(tmp_path, [sec])
    async with SessionLocal() as s:
        await _cargar(s, p)
        await s.commit()
        u = await ubicar(s, -65.9, -17.0)
    assert not u.sentido_confirmado and u.km < 0.2


async def test_homonym_picks_nearest_to_section(tmp_path):
    # two "Pueblo": a far one near the east end, the right one at the west end
    sec = _sec(990006, "Pueblo", "Otro", [[-65.9, -17.0], [-66.0, -17.0]])
    p = _escribir(
        tmp_path, [sec], localidades=[_pt("Pueblo", -60.0, -17.0), _pt("Pueblo", -66.002, -17.0)]
    )
    async with SessionLocal() as s:
        await _cargar(s, p)
        await s.commit()
        u = await ubicar(s, -66.0, -17.0)
    assert u.km < 0.2


async def test_network_is_loaded_from_full_geometry(tmp_path):
    coords = [[-66.123456, -17.654321], [-66.100001, -17.654322], [-66.0789, -17.65433]]
    fc = {"type": "FeatureCollection", "features": [_sec(990010, "A", "B", coords)]}
    async with SessionLocal() as s:
        await cargar_red_vial(s, fc, tmp_path)
        await s.commit()
        g = json.loads(
            await s.scalar(text("SELECT ST_AsGeoJSON(geom, 6) FROM tramo_vial WHERE ruta = 990010"))
        )
    assert g["coordinates"][0] == coords  # 3 vertices, 6 decimals kept


def _red(lon0, lon1, lat, ruta=990020):
    km = (lon1 - lon0) * 106.5
    sec = _sec(ruta, "Nadie", "Nada", [[lon0, lat], [lon1, lat]])
    sec["properties"]["LONGITUD"] = km
    return {"type": "FeatureCollection", "features": [sec]}


async def _bloqueo(s, institucion, lon, lat, estado="activo", **extra):
    e = Evento(
        tipo_evento_id="bloqueo", estado=estado, institucion_id=institucion.id,
        origen=Origen.manual, inicio=datetime(2026, 11, 1, tzinfo=UTC), **extra,
    )  # fmt: skip
    s.add(e)
    await s.flush()
    if "progresiva_km" not in extra and "fusionado_en_id" not in extra:
        await ubicar_evento(s, e, lon, lat)
    else:  # typed km / merged duplicate: has a point but is not snapped
        e.geom = WKTElement(f"POINT({lon} {lat})", srid=4326)
        await s.flush()
    return e


async def _preparar(tmp_path, institucion):
    async with SessionLocal() as s:
        await cargar_red_vial(s, _red(-66.50, -66.40, -18.3), tmp_path)
        abierto = await _bloqueo(s, institucion, -66.45, -18.3)
        levantado = await _bloqueo(s, institucion, -66.45, -18.3, estado="levantado")
        manual = await _bloqueo(s, institucion, -66.45, -18.3, ruta="990020", progresiva_km=5)
        dup = await _bloqueo(s, institucion, -66.45, -18.3, fusionado_en_id=abierto.id)
        await s.commit()
        return abierto.id, levantado.id, manual.id, dup.id


async def test_reload_relocates_open_blockades_and_reports_moves(tmp_path, institucion):
    a, lev, man, dup = await _preparar(tmp_path, institucion)
    async with SessionLocal() as s:
        antes = float((await s.get(Evento, a)).km_tramo)
        await cargar_red_vial(s, _red(-66.53, -66.40, -18.3), tmp_path)  # De end moved 3 km west
        out = await reubicar_bloqueos(s)
        await s.commit()
    mov = {m["id"]: m for m in out}
    assert mov[a]["km_antes"] == antes and abs(mov[a]["km_despues"] - antes) > 1
    assert not mov[a]["fuera_de_red"] and mov[a]["ruta"] == "990020"
    assert lev not in mov and man not in mov and dup not in mov
    async with SessionLocal() as s:
        assert float((await s.get(Evento, lev)).km_tramo) == antes  # lifted: untouched
        m = await s.get(Evento, man)
        assert m.km_tramo is None and m.progresiva_km == 5 and m.ruta == "990020"
        d = await s.get(Evento, dup)
        assert d.km_tramo is None and not d.fuera_de_red


async def test_relocated_off_network_is_listed(tmp_path, institucion):
    a, *_ = await _preparar(tmp_path, institucion)
    async with SessionLocal() as s:
        await cargar_red_vial(s, _red(-66.50, -66.40, -19.5), tmp_path)  # road moved 130 km
        out = await reubicar_bloqueos(s)
        await s.commit()
    mov = {m["id"]: m for m in out}
    assert mov[a]["fuera_de_red"] is True and mov[a]["km_despues"] is None
    async with SessionLocal() as s:
        e = await s.get(Evento, a)
    assert e.fuera_de_red and e.geom is not None  # kept, flagged
