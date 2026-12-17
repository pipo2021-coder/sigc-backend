"""Ministry-wide levers: stalled PRISMA projects near a case (the `palanca` table), scoped by
filtrar_casos (project rule)."""

from fastapi import HTTPException
from sqlalchemy import Text, cast, distinct, func, select
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from app.api.deps import filtrar_casos
from app.models import Caso, Municipio, Proyecto, Usuario
from app.models.analisis import AnalisisProyectos
from app.models.historial import Palanca
from app.services.consultas import caso_activo_sql, en_conflicto_sql, validar_catalogo
from app.services.prisma import mismo_sector
from app.services.riesgo import nivel_vigente, riesgo_vigente_sql

# Who unblocks each traba, in priority order; None means the project's executing entity.
DESTRABA: dict[str, str | None] = {
    "desembolso": "Área financiera del ministerio",
    "licitacion": "Área de contrataciones",
    "paralizado": None,
    "fuera_de_plazo": None,
}


def destraba(trabas: list[str], entidad_ejecutora: str | None) -> str:
    for traba, quien in DESTRABA.items():
        if traba in trabas:
            return quien or entidad_ejecutora or "Entidad ejecutora"
    return entidad_ejecutora or "Entidad ejecutora"


def _afin():
    """The reading of the case suggests this work for one of its points: `foto` holds exactly
    the suggested ids. Not the embedding similarity, which the reading replaced (B5-10)."""
    return func.coalesce(AnalisisProyectos.foto.has_key(cast(Palanca.proyecto_id, Text)), False)


def _punto(lectura: dict | None, proyecto_id: str) -> tuple[int | None, str | None]:
    """(point number, role) the reading gave the work; its first point wins."""
    for punto in (lectura or {}).get("puntos", []):
        for s in punto.get("proyectos", []):
            if s["proyecto_id"] == proyecto_id:
                return punto["numero"], s["papel"]
    return None, None


async def _filtros(session, user, departamento, sector, trabas, solo_afines) -> list:
    if departamento is not None:
        await validar_catalogo(session, "departamento", Municipio.departamento, departamento)
    desconocidas = set(trabas or ()) - DESTRABA.keys()
    if desconocidas:
        raise HTTPException(422, "Valor de traba desconocido.")
    filtros = [
        Caso.id.in_(filtrar_casos(select(Caso.id), user)),
        caso_activo_sql(),  # active, as everywhere else
    ]
    if departamento is not None:
        filtros.append(Municipio.departamento == departamento)
    if sector is not None:
        filtros.append(mismo_sector(sector))
    if trabas:
        filtros.append(Palanca.trabas.op("&&")(cast(trabas, ARRAY(Text))))
    if solo_afines:
        filtros.append(_afin())
    return filtros


def _desde(stmt):
    return (
        stmt.select_from(Palanca)
        .join(Caso, Caso.id == Palanca.caso_id)
        .join(Proyecto, Proyecto.id == Palanca.proyecto_id)
        .outerjoin(Municipio, Municipio.codigo_ine == Caso.municipio_ine)
        .outerjoin(AnalisisProyectos, AnalisisProyectos.caso_id == Palanca.caso_id)
    )


async def resumen(
    session: AsyncSession,
    user: Usuario,
    *,
    departamento: str | None = None,
    sector: str | None = None,
    trabas: list[str] | None = None,
    solo_afines: bool = False,
) -> dict:
    """Counts over the filtered levers (ignores pagination)."""
    filtros = await _filtros(session, user, departamento, sector, trabas, solo_afines)
    return await _resumen(session, filtros)


async def _resumen(session: AsyncSession, filtros: list) -> dict:
    fila = (
        await session.execute(
            _desde(
                select(
                    func.count(),
                    func.count(distinct(Palanca.caso_id)),
                    func.count(distinct(Palanca.caso_id)).filter(en_conflicto_sql()),
                    func.count().filter(_afin()),
                )
            ).where(*filtros)
        )
    ).one()
    # each project counts once, even when it is a lever for several cases
    obras = _desde(select(Proyecto.id, Proyecto.inversion_total)).where(*filtros).distinct()
    inversion = await session.scalar(
        select(func.coalesce(func.sum(obras.subquery().c.inversion_total), 0))
    )
    return {
        "palancas": fila[0],
        "casos": fila[1],
        "en_conflicto": fila[2],
        "inversion": float(inversion),
        "afines": fila[3],
    }


async def listar(
    session: AsyncSession,
    user: Usuario,
    *,
    departamento: str | None = None,
    sector: str | None = None,
    trabas: list[str] | None = None,
    solo_afines: bool = False,
    limit: int = 50,
    offset: int = 0,
) -> dict:
    filtros = dict(departamento=departamento, sector=sector, trabas=trabas, solo_afines=solo_afines)
    condiciones = await _filtros(session, user, **filtros)
    res = await _resumen(session, condiciones)
    riesgo = riesgo_vigente_sql()
    mun_proyecto = aliased(Municipio)
    filas = (
        await session.execute(
            _desde(
                select(
                    Palanca, Caso, Proyecto, riesgo, mun_proyecto.nombre, AnalisisProyectos.lectura
                )
            )
            .outerjoin(mun_proyecto, mun_proyecto.codigo_ine == Proyecto.municipio_ine)
            .where(*condiciones)
            .order_by(riesgo.desc().nulls_last(), Palanca.distancia_km, Proyecto.nombre)
            .limit(limit)
            .offset(offset)
        )
    ).all()
    items = []
    for pal, c, p, r, mun, lectura in filas:
        numero, papel = _punto(lectura, str(p.id))
        items.append(
            {
                "caso": {
                    "id": str(c.id),
                    "codigo": c.codigo,
                    "titulo": c.titulo,
                    "estado": c.estado,
                    "riesgo": None if r is None else float(r),
                    "riesgo_nivel": nivel_vigente(c),
                },
                "proyecto": {
                    "id": str(p.id),
                    "nombre": p.nombre,
                    "sector": p.sector,
                    "municipio": mun,
                    "estado": p.estado,
                    "avance_fisico": None if p.avance_fisico is None else float(p.avance_fisico),
                    "inversion_total": None
                    if p.inversion_total is None
                    else float(p.inversion_total),
                    "fecha_conclusion": p.fecha_conclusion.isoformat()
                    if p.fecha_conclusion
                    else None,
                },
                "distancia_km": pal.distancia_km,
                "trabas": list(pal.trabas),
                "demanda_numero": numero,
                "papel": papel,
                "destraba": destraba(list(pal.trabas), p.entidad_ejecutora),
            }
        )
    return {"resumen": res, "total": res["palancas"], "items": items}
