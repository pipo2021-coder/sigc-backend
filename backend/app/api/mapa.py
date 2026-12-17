"""Map (sprint 6): cases per municipality for the heat and point layers. Points come from the
INE municipality geometry in PostGIS, never from invented coordinates (project rule), and
every count is scoped by filtrar_casos (rule 8)."""

import asyncio
import json
from datetime import date, timedelta

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from fastapi.responses import FileResponse, JSONResponse
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.agents.llm import contactos_para
from app.agents.riesgo.rubrica import NIVELES, nivel_de
from app.api.deps import get_current_user
from app.core.config import settings
from app.core.dates import hoy_la_paz
from app.core.db import get_session
from app.core.memo import memo
from app.models import Fase, Municipio, Propuesta, SemaforoMunicipio, Usuario
from app.models.base import Rol
from app.models.caso import TipoOrigen
from app.services import mapa as svc
from app.services.capas import ID_CAPA, archivo_capa, cargar_manifiesto
from app.services.consultas import en_conflicto_sql
from app.services.mapa import casos_filtrados
from app.services.riesgo import riesgo_vigente_sql
from app.services.riesgo_caso import provisional_sql

router = APIRouter(prefix="/mapa", tags=["mapa"])

PROYECTOS_TTL_S = 300


def _unidad(user: Usuario):
    return user.entidad_id if user.rol == Rol.entidad else None


# ~500 m tolerance: enough for a country-wide view, a fraction of the full geometry's size.
SIMPLIFICAR = 0.005
_limites: bytes | None = None  # municipality boundaries never change while the process runs


@router.get("")
async def mapa(
    estado: str | None = None,
    fase: str | None = None,
    sector: str | None = None,
    departamento: str | None = None,
    tipo: list[TipoOrigen] | None = Query(None),
    desde: date | None = None,
    hasta: date | None = None,
    session: AsyncSession = Depends(get_session),
    user: Usuario = Depends(get_current_user),
):
    casos = (
        await casos_filtrados(
            session,
            user,
            estado=estado,
            fase=fase,
            sector=sector,
            departamento=departamento,
            tipos=tipo,
            desde=desde,
            hasta=hasta,
        )  # fmt: skip
    ).subquery()

    riesgo = riesgo_vigente_sql(casos.c)
    punto = func.ST_PointOnSurface(Municipio.geom)
    consulta = (
        select(
            Municipio.codigo_ine,
            Municipio.nombre,
            Municipio.departamento,
            func.ST_X(punto),
            func.ST_Y(punto),
            func.count(),
            func.max(Fase.orden),
            func.max(riesgo),
        )
        .select_from(casos)
        .join(Municipio, Municipio.codigo_ine == casos.c.municipio_ine)
        .outerjoin(Fase, Fase.codigo == casos.c.fase)
        .where(Municipio.geom.is_not(None))
        .group_by(Municipio.codigo_ine)
        .order_by(func.count().desc(), Municipio.nombre)
    )
    if departamento is not None:
        consulta = consulta.where(Municipio.departamento == departamento)
    fases = dict((await session.execute(select(Fase.orden, Fase.codigo))).all())
    filas = await session.execute(consulta)
    filas = filas.all()
    conflictos = await _conflictos(session, casos)
    sin_municipio = 0
    if departamento is None:
        sin_municipio = await session.scalar(
            select(func.count()).select_from(casos).where(casos.c.municipio_ine.is_(None))
        )
    return {
        "municipios": [
            {
                "codigo_ine": ine,
                "nombre": nombre,
                "departamento": dep,
                "lon": round(lon, 5),
                "lat": round(lat, 5),
                "casos": n,
                "fase_max": fases.get(orden),
                "riesgo_max": float(r) if r is not None else None,
                "riesgo_max_nivel": nivel_de(float(r)) if r is not None else None,
                "conflictos": conflictos.get(ine, 0),
            }
            for ine, nombre, dep, lon, lat, n, orden, r in filas
        ],
        "sin_municipio": sin_municipio,
    }


async def _conflictos(session: AsyncSession, casos) -> dict[str, int]:
    """Cases per municipio in estado conflicto or with a live conflict mark (as en_conflicto)."""
    filas = await session.execute(
        select(casos.c.municipio_ine, func.count())
        .where(casos.c.municipio_ine.is_not(None), en_conflicto_sql(casos.c))
        .group_by(casos.c.municipio_ine)
    )
    return dict(filas.all())


@router.get("/semaforo")
async def semaforo(
    departamento: str | None = None,
    session: AsyncSession = Depends(get_session),
    user: Usuario = Depends(get_current_user),
):
    """Risk level per municipio from the viewer's own cases; the snapshot only gives yesterday."""
    casos = (
        await casos_filtrados(
            session,
            user,
            estado=None,
            fase=None,
            sector=None,
            departamento=departamento,
            tipos=None,
        )  # fmt: skip
    ).subquery()
    riesgo = riesgo_vigente_sql(casos.c)
    # Per case: the level comes from the vigente risk, the mark from the agent's proposal.
    filas = (
        await session.execute(
            select(
                casos.c.id,
                casos.c.codigo,
                casos.c.titulo,
                casos.c.municipio_ine,
                riesgo,
                provisional_sql(casos.c),
                Municipio.nombre,
                Municipio.departamento,
            )
            .select_from(casos)
            .outerjoin(Propuesta, Propuesta.id == casos.c.riesgo_propuesta_id)
            .outerjoin(Municipio, Municipio.codigo_ine == casos.c.municipio_ine)
        )  # fmt: skip
    ).all()
    hoy = hoy_la_paz()
    ayer = {}
    # The snapshot is institution-wide; an entity sees fewer cases, so yesterday's level would leak.
    if user.institucion_id is not None and user.rol != Rol.entidad:
        ayer = dict(
            (
                await session.execute(
                    select(SemaforoMunicipio.codigo_ine, SemaforoMunicipio.nivel).where(
                        SemaforoMunicipio.fecha == hoy - timedelta(days=1),
                        SemaforoMunicipio.institucion_id == user.institucion_id,
                    )
                )
            ).all()
        )
    por_ine: dict[str, list] = {}
    sin_municipio = []
    for i, codigo, titulo, ine, r, prov, nombre, dep in filas:
        if ine is None:  # Caso has no departamento: with ?departamento= these never match
            sin_municipio.append(
                {"id": str(i), "codigo": codigo, "titulo": titulo,
                 "nivel": None if r is None else nivel_de(float(r)), "provisional": prov}
            )  # fmt: skip
        else:
            por_ine.setdefault(ine, []).append((r, prov, nombre, dep))
    municipios = []
    for ine, casos_m in por_ine.items():
        puntuados = [(float(r), prov) for r, prov, _, _ in casos_m if r is not None]
        tope = max(puntuados, default=None)  # the case that sets the level (provisional on ties)
        municipios.append({
            "codigo_ine": ine, "nombre": casos_m[0][2], "departamento": casos_m[0][3],
            "nivel": tope and nivel_de(tope[0]), "casos": len(casos_m),
            "nivel_ayer": ayer.get(ine), "provisional": bool(tope and tope[1]),
        })  # fmt: skip
    municipios.sort(key=lambda m: m["nombre"])
    alerta = sorted(
        (m for m in municipios if m["nivel"] in ("alto", "critico")),
        key=lambda m: m["nivel"] != "critico",
    )
    sin_municipio.sort(key=lambda x: NIVELES.index(x["nivel"]) if x["nivel"] else -1, reverse=True)
    datos = {"fecha": hoy.isoformat(), "municipios": municipios, "alerta": alerta,
             "sin_municipio": sin_municipio}  # fmt: skip
    return contactos_para(user.rol, datos)  # rule 3 (B2-01): case titles


@router.get("/serie")
async def serie_mapa(
    estado: str | None = None,
    fase: str | None = None,
    sector: str | None = None,
    departamento: str | None = None,
    tipo: list[TipoOrigen] | None = Query(None),
    session: AsyncSession = Depends(get_session),
    user: Usuario = Depends(get_current_user),
):
    # Álvaro, 11/11/2026 (B3-62): the series counts every case of each week, closed ones too;
    # with "Activos" it used to show only when the cases still alive today had started.
    casos = await casos_filtrados(
        session, user, estado=estado, fase=fase, sector=sector, departamento=departamento,
        tipos=tipo, todos_los_estados=True,
    )  # fmt: skip
    return {"semanas": await svc.serie(session, casos)}


@router.get("/casos")
async def casos_mapa(
    municipio: str = Query(min_length=1, max_length=10),
    estado: str | None = None,
    fase: str | None = None,
    sector: str | None = None,
    tipo: list[TipoOrigen] | None = Query(None),
    desde: date | None = None,
    hasta: date | None = None,
    limit: int = Query(default=20, ge=1, le=200),
    session: AsyncSession = Depends(get_session),
    user: Usuario = Depends(get_current_user),
):
    """The list behind a municipality's count: the map's own filters, type and period included."""
    casos = await casos_filtrados(
        session, user, estado=estado, fase=fase, sector=sector, departamento=None,
        tipos=tipo, desde=desde, hasta=hasta,
    )  # fmt: skip
    datos = await svc.casos_de_municipio(session, casos, municipio, limit)
    return contactos_para(user.rol, datos)  # rule 3: case titles


@router.get("/proyectos")
async def proyectos_mapa(
    departamento: str | None = None,
    solo_trabados: bool = False,
    session: AsyncSession = Depends(get_session),
    user: Usuario = Depends(get_current_user),
):
    # PRISMA syncs daily and the query takes seconds: TVs and /mapa share a 5-minute copy per scope.
    clave = ("proyectos", user.institucion_id, user.rol, _unidad(user), departamento, solo_trabados)
    datos = await memo(
        clave, PROYECTOS_TTL_S, lambda: svc.proyectos(session, user, departamento, solo_trabados)
    )
    return {"municipios": datos}


@router.get("/limites")
async def limites(
    session: AsyncSession = Depends(get_session), _: Usuario = Depends(get_current_user)
):
    """Simplified INE boundaries as GeoJSON: the map's own base layer, no third-party tiles."""
    global _limites
    if _limites is None:
        filas = await session.execute(
            select(
                Municipio.codigo_ine,
                Municipio.nombre,
                Municipio.departamento,
                func.ST_AsGeoJSON(func.ST_SimplifyPreserveTopology(Municipio.geom, SIMPLIFICAR), 4),
            ).where(Municipio.geom.is_not(None))
        )
        features = [
            {
                "type": "Feature",
                "properties": {"codigo_ine": ine, "nombre": nombre, "departamento": dep},
                "geometry": json.loads(g),
            }
            for ine, nombre, dep, g in filas
        ]
        _limites = json.dumps({"type": "FeatureCollection", "features": features}).encode()
    return Response(
        _limites, media_type="application/json", headers={"Cache-Control": "private, max-age=86400"}
    )


@router.get("/capas")
async def capas(_: Usuario = Depends(get_current_user)):
    """Reference layers that were downloaded (make capas), in the manifest's order."""
    m = cargar_manifiesto(settings.capas_dir)
    return {
        "fuente": m["fuente"],
        "capas": [
            {k: v for k, v in c.items() if k != "archivo"}
            for c in m["capas"]
            if archivo_capa(settings.capas_dir, c["id"]).exists()
        ],
    }


CAPA_TTL_S = 24 * 3600
CACHE_CAPA = "private, max-age=86400"


def _ruta_capa(capa_id: str):
    ids = {c["id"] for c in cargar_manifiesto(settings.capas_dir)["capas"]}
    ruta = archivo_capa(settings.capas_dir, capa_id)
    if not ID_CAPA.fullmatch(capa_id) or capa_id not in ids or not ruta.exists():
        raise HTTPException(404, "Capa no disponible.")
    return ruta


def _etag(ruta, variante: str) -> str:
    st = ruta.stat()
    return f'"{variante}-{st.st_mtime_ns:x}-{st.st_size:x}"'


def _no_modificado(request: Request, etag: str) -> Response | None:
    if etag in [e.strip() for e in request.headers.get("if-none-match", "").split(",")]:
        return Response(status_code=304, headers={"ETag": etag, "Cache-Control": CACHE_CAPA})
    return None


def _redondear(c, n=5):
    # real files mix ints, floats and the odd null inside coordinate arrays
    if c is None or isinstance(c, int | float):
        return c if c is None or isinstance(c, int) else round(c, n)
    return [_redondear(x, n) for x in c]


def _leer_capa(ruta) -> dict:
    return json.loads(ruta.read_text(encoding="utf-8"))


async def _capa_completa(ruta) -> dict:
    # Not memoised: parsed layers are ~10x their JSON size and kept for every layer they OOM-killed
    # the backend; parse off the event loop instead (only /rasgo needs it, and that is rare).
    return await asyncio.to_thread(_leer_capa, ruta)


@router.get("/capas/{capa_id}")
async def capa(
    capa_id: str, request: Request, liviana: bool = False, _: Usuario = Depends(get_current_user)
):
    ruta = _ruta_capa(capa_id)
    etag = _etag(ruta, "l" if liviana else "c")
    if (r := _no_modificado(request, etag)) is not None:
        return r
    cache = {"Cache-Control": CACHE_CAPA, "ETag": etag}
    if not liviana:
        return FileResponse(ruta, media_type="application/json", headers=cache)

    def armar() -> bytes:  # TV boxes: no properties (see /rasgo), coordinates at ~1 m
        feats = []
        for f in _leer_capa(ruta)["features"]:
            g = f.get("geometry")
            if g and "coordinates" in g:
                g = {**g, "coordinates": _redondear(g["coordinates"])}
            feats.append({"type": "Feature", "properties": {}, "geometry": g})
        fc = {"type": "FeatureCollection", "features": feats}
        return json.dumps(fc, separators=(",", ":")).encode()

    async def calcular():  # only the encoded bytes stay in memory
        return await asyncio.to_thread(armar)

    cuerpo = await memo(("capa-liviana", capa_id, ruta.stat().st_mtime_ns), CAPA_TTL_S, calcular)
    return Response(cuerpo, media_type="application/json", headers=cache)


@router.get("/capas/{capa_id}/rasgo/{indice}")
async def rasgo(
    capa_id: str, indice: int, request: Request, _: Usuario = Depends(get_current_user)
):
    ruta = _ruta_capa(capa_id)
    feats = (await _capa_completa(ruta))["features"]
    if not 0 <= indice < len(feats):
        raise HTTPException(404, "Rasgo no disponible.")
    etag = _etag(ruta, "r")
    if (r := _no_modificado(request, etag)) is not None:
        return r
    return JSONResponse(
        {"properties": feats[indice].get("properties") or {}},
        headers={"Cache-Control": CACHE_CAPA, "ETag": etag},
    )
