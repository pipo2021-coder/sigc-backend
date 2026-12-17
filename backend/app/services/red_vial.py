import json
import unicodedata
from dataclasses import dataclass
from pathlib import Path

from sqlalchemy import text

from app.core.audit import audit_bulk

RADIO_M = 2000

_INSERT = text(
    "INSERT INTO tramo_vial (id, ruta, codigo, de, a, departamento, longitud_km, "
    "sentido_confirmado, geom) "
    "VALUES (:id, :ruta, :codigo, :de, :a, :depto, :km, :sc, "
    "ST_Multi(ST_SetSRID(ST_GeomFromGeoJSON(:g), 4326)))"
)

# Nearest section within RADIO_M; km counts from the De end (the line's first vertex).
# A MultiLineString that does not merge falls back to its closest part and that part's length.
_UBICAR = text("""
WITH p AS (SELECT ST_SetSRID(ST_MakePoint(:lon, :lat), 4326) AS g),
c AS (
    SELECT t.*, ST_LineMerge(t.geom) AS m, ST_Distance(t.geom::geography, p.g::geography) AS d
    FROM tramo_vial t, p
    WHERE ST_DWithin(t.geom::geography, p.g::geography, :radio)
    ORDER BY d LIMIT 1
),
l AS (
    SELECT c.*, (GeometryType(c.m) = 'LINESTRING') AS unida,
        CASE WHEN GeometryType(c.m) = 'LINESTRING' THEN c.m ELSE (
            SELECT dp.geom FROM ST_Dump(c.geom) dp
            ORDER BY ST_Distance(dp.geom::geography, p.g::geography) LIMIT 1
        ) END AS linea
    FROM c, p
)
SELECT l.id, l.ruta, l.codigo, l.de, l.a, l.departamento, l.d, l.sentido_confirmado,
    ST_X(ST_ClosestPoint(l.linea, p.g)) AS lon, ST_Y(ST_ClosestPoint(l.linea, p.g)) AS lat,
    ST_LineLocatePoint(l.linea, p.g)
        * CASE WHEN l.unida AND l.longitud_km IS NOT NULL THEN l.longitud_km
               ELSE ST_Length(l.linea::geography) / 1000 END AS km
FROM l, p
""")


@dataclass
class Ubicacion:
    tramo_id: int
    ruta: int
    codigo: str
    de: str
    a: str
    departamento: str
    km: float
    lon: float
    lat: float
    distancia_m: float
    sentido_confirmado: bool


# Locality layers used to orient each section (file stem -> name property).
_LOCALIDADES = {
    "capitales": "localidad",
    "localidades": "localidad",
    "centros_poblados": "nombre_com",
}


def _norm(nombre) -> str:
    n = unicodedata.normalize("NFKD", str(nombre or "")).encode("ascii", "ignore").decode()
    return " ".join(n.lower().split())


def _vertices(coords) -> list:
    if coords and isinstance(coords[0], int | float):
        return [coords[:2]]
    return [v for c in coords for v in _vertices(c)]


def _cargar_localidades(carpeta: Path) -> dict[str, list]:
    out: dict[str, list] = {}
    for stem, clave in _LOCALIDADES.items():
        f = carpeta / f"{stem}.geojson"
        if not f.exists():
            continue
        for ft in json.loads(f.read_text(encoding="utf-8"))["features"]:
            v = _vertices(ft["geometry"]["coordinates"])
            nombre = _norm((ft.get("properties") or {}).get(clave))
            if nombre and v:
                out.setdefault(nombre, []).append(v[0])
    return out


def _d2(a, b) -> float:
    return (a[0] - b[0]) ** 2 + (a[1] - b[1]) ** 2  # degrees: only used to rank nearby points


def _mas_cerca(nombre, verts, locs):
    """Nearest locality with this name to any vertex of the section, or None."""
    cands = locs.get(_norm(nombre))
    if not cands:
        return None
    return min(cands, key=lambda c: min(_d2(c, v) for v in verts))


def _orientar(geom: dict, de, a, locs) -> tuple[dict, bool]:
    """Orient the geometry so it starts at De (or ends at A). Returns (geom, confirmed)."""
    parts = [geom["coordinates"]] if geom["type"] == "LineString" else geom["coordinates"]
    verts = _vertices(parts)
    ini, fin = parts[0][0], parts[-1][-1]
    loc_de, loc_a = _mas_cerca(de, verts, locs), _mas_cerca(a, verts, locs)
    if loc_de is not None:
        invertir = _d2(loc_de, fin) < _d2(loc_de, ini)
    elif loc_a is not None:
        invertir = _d2(loc_a, ini) < _d2(loc_a, fin)
    else:
        return geom, False
    if invertir:
        parts = [list(reversed(p)) for p in reversed(parts)]
        geom = {
            "type": geom["type"],
            "coordinates": parts[0] if geom["type"] == "LineString" else parts,
        }
    return geom, True


async def cargar_red_vial(session, fc: dict, capas_dir: Path) -> int:
    """Replaces the network with the full-resolution FeatureCollection (never the simplified
    map file: snapping needs every vertex). Sections are oriented De -> A using the localities
    in `capas_dir`; unmatched sections keep the file's order, unconfirmed."""
    features = fc["features"]
    locs = _cargar_localidades(Path(capas_dir))
    await session.execute(text("DELETE FROM tramo_vial"))
    for i, f in enumerate(features):
        p = f["properties"]
        geom, confirmado = _orientar(f["geometry"], p.get("De"), p.get("A"), locs)
        await session.execute(
            _INSERT,
            {
                "id": i,
                "ruta": int(p["RUTA"]),
                "codigo": p.get("Tramo"),
                "de": p.get("De"),
                "a": p.get("A"),
                "depto": p.get("DEPTO"),
                "km": p.get("LONGITUD"),
                "sc": confirmado,
                "g": json.dumps(geom),
            },
        )
    audit_bulk(session, "tramo_vial", {"filas": len(features)})
    return len(features)


async def ubicar(session, lon: float, lat: float) -> Ubicacion | None:
    r = (await session.execute(_UBICAR, {"lon": lon, "lat": lat, "radio": RADIO_M})).first()
    if r is None:
        return None
    return Ubicacion(
        tramo_id=r.id, ruta=r.ruta, codigo=r.codigo, de=r.de, a=r.a, departamento=r.departamento,
        km=float(r.km), lon=r.lon, lat=r.lat, distancia_m=float(r.d),
        sentido_confirmado=r.sentido_confirmado,
    )  # fmt: skip
