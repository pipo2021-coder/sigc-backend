"""Map queries (sprint 6, filters and project layer in 8b). Every per-case figure goes through
filtrar_casos (project rule); projects carry no coordinates, so they sit on their municipio."""

from datetime import date, timedelta

from sqlalchemy import Select, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import filtrar_casos
from app.core.config import settings
from app.core.dates import hoy_la_paz
from app.models import Caso, EstadoCaso, Fase, Municipio, Palanca, Proyecto, Sector, Usuario
from app.models.caso import TipoOrigen
from app.services.consultas import validar_catalogo
from app.services.panorama import trabas
from app.services.prisma import CONCLUIDOS, presente
from app.services.riesgo import riesgo_vigente_sql
from app.services.tablero import _FECHA_CASO, _lunes, _semana

SEMANAS = 52
GRAVES, ADMINS = {"paralizado", "fuera_de_plazo"}, {"desembolso", "licitacion"}
CATEGORIAS = ("trabado_grave", "trabado_admin", "sin_traba", "sin_dato")  # worst first
ITEMS_POR_MUNICIPIO = 5
INACTIVOS = ("cerrado", "vigilancia")
ACTIVO = Caso.estado.not_in(INACTIVOS)  # active, as the dashboard counts them


async def casos_filtrados(
    session: AsyncSession,
    user: Usuario,
    *,
    estado: str | None,
    fase: str | None,
    sector: str | None,
    departamento: str | None,
    tipos: list[TipoOrigen] | None,
    desde: date | None = None,
    hasta: date | None = None,
    todos_los_estados: bool = False,
) -> Select:
    """select(Caso) with the map's shared filters; unknown catalog values answer 422.
    `todos_los_estados`: without an `estado`, every case and not only the active ones."""
    casos = filtrar_casos(select(Caso), user)
    if estado is not None:
        await validar_catalogo(session, "estado", EstadoCaso.codigo, estado)
        casos = casos.where(Caso.estado == estado)
    elif not todos_los_estados:  # active, as the dashboard counts them
        casos = casos.where(ACTIVO)
    for nombre, modelo, valor, campo in (
        ("fase", Fase, fase, Caso.fase),
        ("sector", Sector, sector, Caso.sector_id),
    ):
        if valor is not None:
            await validar_catalogo(session, nombre, modelo.codigo, valor)
            casos = casos.where(campo == valor)
    if departamento is not None:
        await validar_catalogo(session, "departamento", Municipio.departamento, departamento)
        casos = casos.where(
            Caso.municipio_ine.in_(
                select(Municipio.codigo_ine).where(Municipio.departamento == departamento)
            )
        )
    if tipos:
        casos = casos.where(Caso.tipo_origen.in_(tipos))
    if desde is not None:
        casos = casos.where(_FECHA_CASO >= desde)
    if hasta is not None:
        casos = casos.where(_FECHA_CASO <= hasta)
    return casos


async def serie(session: AsyncSession, casos: Select) -> list[dict]:
    """Cases per week (by case date) over the last 52 weeks, Monday-based, zeros included.
    The last week is the one in course (`en_curso`): its bar is still filling."""
    primera = _lunes(hoy_la_paz()) - timedelta(weeks=SEMANAS - 1)
    ids = casos.with_only_columns(Caso.id).subquery()
    filas = await session.execute(
        select(_semana(_FECHA_CASO), func.count())
        .where(Caso.id.in_(select(ids.c.id)), _FECHA_CASO >= primera)
        .group_by(_semana(_FECHA_CASO))
    )
    por_semana = dict(filas.all())
    return [
        {"semana": (s := primera + timedelta(weeks=i)).isoformat(), "casos": por_semana.get(s, 0),
         "en_curso": i == SEMANAS - 1}
        for i in range(SEMANAS)
    ]  # fmt: skip


async def casos_de_municipio(
    session: AsyncSession, casos: Select, municipio: str, limite: int
) -> dict:
    """The cases behind a municipality's figure on the map: the same filters (B3-60), highest
    risk first, with the real total so a cut list says so."""
    from app.services.bloqueos import detalle_casos  # noqa: PLC0415  (bloqueos imports the api)

    sub = casos.where(Caso.municipio_ine == municipio).subquery()
    total = await session.scalar(select(func.count()).select_from(sub))
    filas = (
        await session.execute(
            select(sub.c.id, sub.c.codigo, sub.c.titulo, sub.c.fase, sub.c.estado)
            .order_by(riesgo_vigente_sql(sub.c).desc().nulls_last(), sub.c.codigo)
            .limit(limite)
        )
    ).all()
    detalle = await detalle_casos(session, {f.id for f in filas})
    return {
        "total": total,
        "items": [
            {"id": str(f.id), "codigo": f.codigo, "titulo": f.titulo, "fase": f.fase,
             "estado": f.estado, "organizacion": detalle.get(f.id, (None,))[0]}
            for f in filas
        ],
    }  # fmt: skip


def _categoria(estado: str | None, motivos: list[str]) -> str:
    # A null estado is never out of term (ruling of 12/11/2026, B5-06: bad data, not a late work),
    # so with a past fecha_conclusion and no other traba it is `sin_dato`, not trabado_grave.
    if GRAVES & set(motivos):
        return "trabado_grave"
    if ADMINS & set(motivos):
        return "trabado_admin"
    return "sin_dato" if estado is None else "sin_traba"


async def proyectos(
    session: AsyncSession, user: Usuario, departamento: str | None, solo_trabados: bool
) -> list[dict]:
    if departamento is not None:
        await validar_catalogo(session, "departamento", Municipio.departamento, departamento)
    # One point per municipio (not per project): only the municipios that hold projects.
    punto = func.ST_PointOnSurface(Municipio.geom)
    muni = select(Municipio.codigo_ine, Municipio.nombre, func.ST_X(punto).label("lon"),
                  func.ST_Y(punto).label("lat")).where(Municipio.geom.is_not(None))  # fmt: skip
    if departamento is not None:
        muni = muni.where(Municipio.departamento == departamento)
    muni = muni.where(
        Municipio.codigo_ine.in_(select(Proyecto.municipio_ine).where(presente()).distinct())
    ).subquery()
    consulta = (
        select(Proyecto, muni.c.nombre, muni.c.lon, muni.c.lat)
        .join(muni, muni.c.codigo_ine == Proyecto.municipio_ine)
        .where(presente(), or_(Proyecto.estado.is_(None), Proyecto.estado.not_in(CONCLUIDOS)))
    )
    filas = (await session.execute(consulta)).all()

    hoy, puntos = hoy_la_paz(), settings.prisma_desembolso_puntos
    por_ine: dict[str, dict] = {}
    for p, nombre, lon, lat in filas:
        motivos = trabas(p, hoy, puntos)
        cat = _categoria(p.estado, motivos)
        if solo_trabados and cat not in ("trabado_grave", "trabado_admin"):
            continue
        m = por_ine.setdefault(
            p.municipio_ine,
            {"codigo_ine": p.municipio_ine, "nombre": nombre, "lon": round(lon, 5),
             "lat": round(lat, 5), "n": 0, "categoria": cat, "_p": []},
        )  # fmt: skip
        m["n"] += 1
        m["categoria"] = min(m["categoria"], cat, key=CATEGORIAS.index)
        m["_p"].append((CATEGORIAS.index(cat), p, motivos))

    mostrados = {p.id for m in por_ine.values() for _, p, _ in sorted(m["_p"], key=_orden)[:5]}
    casos = {}  # most at-risk in-scope case per project
    if mostrados:
        alcance = filtrar_casos(select(Caso.id), user)
        cruce = await session.execute(
            select(
                Palanca.proyecto_id,
                Caso.id,
                Caso.codigo,
                Palanca.demanda_numero,
                Palanca.distancia_km,
            )
            .join(Caso, Caso.id == Palanca.caso_id)
            .where(
                Palanca.proyecto_id.in_(mostrados),
                Caso.id.in_(alcance),
                Caso.estado.not_in(("cerrado", "vigilancia")),
            )
            .order_by(
                Palanca.proyecto_id,
                riesgo_vigente_sql().desc().nulls_last(),
                Palanca.distancia_km,
                Caso.codigo,
            )
        )
        for pid, cid, codigo, numero, km in cruce.all():
            # highest effective risk first, then nearest
            casos.setdefault(
                pid,
                {
                    "id": str(cid),
                    "codigo": codigo,
                    "demanda_numero": numero,
                    "distancia_km": float(km) if km is not None else None,
                },
            )

    salida = []
    for m in sorted(por_ine.values(), key=lambda m: (-m["n"], m["nombre"])):
        items = sorted(m.pop("_p"), key=_orden)[:ITEMS_POR_MUNICIPIO]
        m["items"] = [
            {
                "id": str(p.id),
                "nombre": p.nombre,
                "sector": p.sector,
                "avance_fisico": float(p.avance_fisico) if p.avance_fisico is not None else None,
                "inversion_total": float(p.inversion_total) if p.inversion_total is not None
                else None,
                "trabas": motivos,
                "fecha_conclusion": p.fecha_conclusion.isoformat() if p.fecha_conclusion else None,
                "caso": casos.get(p.id),
            }
            for _, p, motivos in items
        ]  # fmt: skip
        salida.append(m)
    return salida


def _orden(t):
    cat, p, motivos = t
    return (cat, -(p.inversion_total or 0), p.nombre)
