"""Schools and health centres from the public GeoJSON layers, and the schools register
(data/catalogs/unidades_educativas.json: SIE code, name, INE municipality, point) when present."""

import json
import logging
from pathlib import Path

from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import Municipio

log = logging.getLogger("sigc.servicios")
# Bolivia's bounding box: a row outside it (or with lat == lon, a copy error) is skipped.
_LAT, _LON = (-23.5, -9.5), (-70.0, -57.0)

_SALUD = ("nivel", "tipo_establecimiento", "codsnis", "red_salud", "subsector")
_AMBITO = {"R": "rural", "U": "urbano"}
_INSERT = text(
    "INSERT INTO servicio (tipo, nombre, municipio, ambito, detalle, geom) VALUES "
    "(:tipo, :nombre, :municipio, :ambito, CAST(:detalle AS jsonb), "
    "ST_SetSRID(ST_MakePoint(:lon, :lat), 4326))"
)


def _filas(directorio: Path, tipo: str):
    fc = json.loads((directorio / f"{tipo}.geojson").read_text())
    for f in fc["features"]:
        g, p = f.get("geometry") or {}, f["properties"] or {}
        if g.get("type") != "Point":
            continue
        lon, lat = g["coordinates"][:2]
        if tipo == "salud":
            nombre, ambito = p.get("nombre"), None
            detalle = {k: p.get(k) for k in _SALUD}
        else:  # the public layer has no school names: `nombre` is the rural/urban flag
            nombre, ambito = None, _AMBITO.get(p.get("nombre"))
            detalle = {}
        yield {"tipo": tipo, "nombre": nombre, "municipio": p.get("municipio"), "ambito": ambito,
                "detalle": json.dumps(detalle), "lon": lon, "lat": lat}  # fmt: skip


async def cargar_servicios(
    session: AsyncSession, directorio: str, padron: str | None = None
) -> dict[str, int]:
    """TRUNCATE + INSERT in the caller's transaction (the caller commits). Counts per tipo.
    With `padron`, the schools come from the register instead of the anonymous layer."""
    filas = {t: list(_filas(Path(directorio), t)) for t in ("salud", "educacion")}
    await session.execute(text("TRUNCATE servicio RESTART IDENTITY"))
    for lista in filas.values():
        if lista:
            await session.execute(_INSERT, lista)
    cuenta = {t: len(v) for t, v in filas.items()}
    if padron:
        cuenta.update(await cargar_padron_educacion(session, padron))
    return cuenta


async def cargar_padron_educacion(session: AsyncSession, ruta: str) -> dict[str, int]:
    """Replaces the `educacion` rows with the register: name, SIE code and INE municipality."""
    nombres = dict((await session.execute(select(Municipio.codigo_ine, Municipio.nombre))).all())
    filas, omitidas = [], 0
    for r in json.loads(Path(ruta).read_text(encoding="utf-8")):
        lat, lon = r.get("latitud"), r.get("longitud")
        if not (
            isinstance(lat, int | float) and isinstance(lon, int | float) and lat != lon
            and _LAT[0] <= lat <= _LAT[1] and _LON[0] <= lon <= _LON[1]
        ):  # fmt: skip
            omitidas += 1
            continue
        ine = str(r.get("fidmun") or "").zfill(6)
        filas.append({
            "tipo": "educacion", "nombre": (r.get("name") or "").strip() or None,
            "municipio": nombres.get(ine), "ambito": None,
            "detalle": json.dumps({"codigo_sie": r.get("cod_ue"), "municipio_ine": ine}),
            "lon": lon, "lat": lat,
        })  # fmt: skip
    await session.execute(text("DELETE FROM servicio WHERE tipo = 'educacion'"))
    if filas:
        await session.execute(_INSERT, filas)
        # Rule 2: the municipality is the INE polygon the point falls in; the register's code
        # (kept in detalle.municipio_ine) is wrong for a few rows and only a fallback.
        await session.execute(text(
            "UPDATE servicio s SET municipio = m.nombre, "
            "detalle = s.detalle || jsonb_build_object('municipio_ine', m.codigo_ine) "
            "FROM municipio m WHERE s.tipo = 'educacion' AND m.geom IS NOT NULL "
            "AND ST_Within(s.geom, m.geom)"
        ))  # fmt: skip
    if omitidas:
        log.warning("padrón de educación: %d filas sin coordenadas válidas, omitidas", omitidas)
    return {"educacion": len(filas), "omitidas": omitidas}
