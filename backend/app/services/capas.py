"""Map reference layers (roads, rivers, towns...) from the public YoViajo/geodatos repository.

Only data/capas/capas.json is versioned; `make capas` downloads each file at the pinned commit
and simplifies it in PostGIS, because some layers are too heavy for a browser as published.
"""

import json
import re
from pathlib import Path

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

ID_CAPA = re.compile(r"[a-z0-9_]{1,40}")
# Degrees: ~100 m for lines, ~200 m for areas; points are only rounded.
TOLERANCIA = {"punto": 0.0, "linea": 0.001, "poligono": 0.002}
DECIMALES = 4  # ~11 m

_SIMPLIFICAR = text(
    "SELECT ST_AsGeoJSON(ST_SimplifyPreserveTopology(ST_GeomFromGeoJSON(f->>'geometry'), :tol),"
    " :dec), f->'properties' "
    "FROM json_array_elements(CAST(:fc AS json)->'features') AS f "
    "WHERE json_typeof(f->'geometry') = 'object'"
)


def cargar_manifiesto(directorio: str) -> dict:
    return json.loads((Path(directorio) / "capas.json").read_text(encoding="utf-8"))


def archivo_capa(directorio: str, capa_id: str) -> Path:
    return Path(directorio) / f"{capa_id}.geojson"


async def simplificar(session: AsyncSession, fc: dict, tipo: str) -> dict:
    """Simplified copy of a FeatureCollection; features without geometry are dropped."""
    filas = await session.execute(
        _SIMPLIFICAR, {"fc": json.dumps(fc), "tol": TOLERANCIA[tipo], "dec": DECIMALES}
    )
    return {
        "type": "FeatureCollection",
        "features": [
            {"type": "Feature", "properties": props or {}, "geometry": json.loads(geom)}
            for geom, props in filas
            if geom
        ],
    }
