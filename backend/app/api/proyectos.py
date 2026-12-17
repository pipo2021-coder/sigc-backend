"""Read-only view of PRISMA investment projects: any authenticated user, no institutional filter."""

import uuid
from datetime import date, datetime
from decimal import Decimal

from fastapi import APIRouter, Depends, HTTPException, Query, status
from pydantic import BaseModel
from sqlalchemy import func, not_, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import defer

from app.api.deps import get_current_user, require_permission
from app.core.audit import audit_bulk
from app.core.config import settings
from app.core.dates import hoy_la_paz
from app.core.db import get_session
from app.models import Municipio, Proyecto, Usuario
from app.services import prisma as prisma_svc
from app.services.consultas import literal_like, sin_tildes
from app.services.prisma import atrasado as _atrasado
from app.services.prisma import presente

router = APIRouter(prefix="/proyectos", tags=["proyectos"])


class ProyectoItem(BaseModel):
    id: uuid.UUID
    nombre: str
    municipio: str | None
    departamento: str | None
    sector: str | None
    estado: str | None
    avance_fisico: Decimal | None
    avance_financiero: Decimal | None
    inversion_total: Decimal | None
    fecha_conclusion: date | None
    atrasado: bool
    # fuera_de_plazo | recepcion_provisional (late, own label) | sin_estado (not late) | None
    atraso: str | None


class Resumen(BaseModel):
    proyectos: int
    en_ejecucion: int
    atrasados: int
    plazo_sin_estado: int  # end date passed but no state in PRISMA: bad data, not late (B5-06)
    inversion: float


class ProyectoLista(BaseModel):
    total: int
    resumen: Resumen
    items: list[ProyectoItem]


class ProyectoDetalle(BaseModel):
    id: uuid.UUID
    prisma_id: int
    sisin: str | None
    nombre: str
    objeto: str | None
    sector: str | None
    subsector: str | None
    programa: str | None
    municipio_ine: str | None
    municipio: str | None
    departamento: str | None
    comunidades: str | None
    avance_fisico: Decimal | None
    avance_financiero: Decimal | None
    estado: str | None
    fecha_inicio: date | None
    fecha_conclusion: date | None
    inversion_total: Decimal | None
    entidad_ejecutora: str | None
    entidad_financiadora: str | None
    fecha_actualizacion_prisma: datetime | None
    viceministerio: str | None
    beneficiarios: int | None
    origen: str
    calidad: str
    flags_calidad: dict | None
    atrasado: bool
    atraso: str | None


@router.get("", response_model=ProyectoLista)
async def listar(
    municipio_ine: str | None = None,
    departamento: str | None = None,
    sector: str | None = None,
    estado: str | None = None,
    atrasado: bool | None = None,
    q: str | None = Query(default=None, max_length=100),
    incluir_ausentes: bool = False,
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
    session: AsyncSession = Depends(get_session),
    _: Usuario = Depends(get_current_user),
):
    hoy = hoy_la_paz()
    es_atrasado = _atrasado(hoy)
    cond = []
    for col, valor in (
        (Proyecto.municipio_ine, municipio_ine),
        (Proyecto.departamento, departamento),
    ):
        if valor:
            cond.append(col == valor)
    if sector:
        cond.append(prisma_svc.mismo_sector(sector))
    if q and q.strip():
        patron = func.unaccent(func.lower(literal_like(q.strip())))
        coincide = lambda col: sin_tildes(func.coalesce(col, "")).like(patron, escape="\\")  # noqa: E731
        cond.append(
            or_(
                coincide(Proyecto.nombre),
                coincide(Proyecto.objeto),
                coincide(Proyecto.sisin),
                Proyecto.municipio_ine.in_(
                    select(Municipio.codigo_ine).where(coincide(Municipio.nombre))
                ),
            )
        )
    if not incluir_ausentes:
        cond.append(presente())
    # The summary tiles filter by state and overdue, so their numbers ignore those two filters.
    fila = (
        await session.execute(
            select(
                func.count(),
                func.count().filter(Proyecto.estado == "ejecucion"),
                func.count().filter(es_atrasado),
                func.count().filter(prisma_svc.plazo_sin_estado(hoy)),
                func.coalesce(func.sum(Proyecto.inversion_total), 0),
            ).where(*cond)
        )
    ).one()
    resumen = Resumen(
        proyectos=fila[0],
        en_ejecucion=fila[1],
        atrasados=fila[2],
        plazo_sin_estado=fila[3],
        inversion=fila[4],
    )
    if estado:
        cond.append(Proyecto.estado == estado)
    if atrasado is not None:
        cond.append(es_atrasado if atrasado else not_(func.coalesce(es_atrasado, False)))
    total = await session.scalar(select(func.count()).select_from(Proyecto).where(*cond))
    rows = await session.execute(
        select(
            Proyecto, Municipio.nombre, func.coalesce(es_atrasado, False), prisma_svc.atraso(hoy)
        )
        .options(defer(Proyecto.embedding))
        .outerjoin(Municipio, Municipio.codigo_ine == Proyecto.municipio_ine)
        .where(*cond)
        .order_by(Proyecto.nombre, Proyecto.id)
        .limit(limit)
        .offset(offset)
    )
    items = [
        ProyectoItem(
            **{k: getattr(p, k) for k in ProyectoItem.model_fields if hasattr(p, k)},
            municipio=mun,
            atrasado=atras,
            atraso=atraso,
        )
        for p, mun, atras, atraso in rows.all()
    ]
    return ProyectoLista(total=total, resumen=resumen, items=items)


@router.get("/filtros")
async def filtros(
    session: AsyncSession = Depends(get_session), _: Usuario = Depends(get_current_user)
):
    # Only of projects still in PRISMA, one option per sector (rule 4, B5-08).
    estados = await session.scalars(
        select(Proyecto.estado)
        .where(Proyecto.estado.is_not(None), presente())
        .distinct()
        .order_by(Proyecto.estado)
    )
    # B5-05: the municipio filter lists only the municipios that have a project.
    municipios = await session.execute(
        select(Municipio.codigo_ine, Municipio.nombre, Municipio.departamento)
        .where(Municipio.codigo_ine.in_(select(Proyecto.municipio_ine).where(presente())))
        .order_by(Municipio.nombre, Municipio.codigo_ine)
    )
    return {
        "sectores": await prisma_svc.sectores(session),
        "estados": list(estados),
        "municipios": [{"codigo_ine": c, "nombre": n, "departamento": d} for c, n, d in municipios],
    }


@router.get("/carga")
async def carga(
    session: AsyncSession = Depends(get_session), _: Usuario = Depends(get_current_user)
):
    """The last PRISMA load: when, and whether it came incomplete (B5-04)."""
    return await prisma_svc.ultima_carga(session)


@router.post("/carga/aceptar", status_code=status.HTTP_202_ACCEPTED)
async def aceptar_carga(
    session: AsyncSession = Depends(get_session),
    _: Usuario = Depends(require_permission("administrar")),
):
    """The administrator confirms that PRISMA really dropped the missing projects: PRISMA is read
    again and, if about as many rows arrive, the missing ones are marked absent."""
    from app.workers.prisma_tasks import importar_prisma  # noqa: PLC0415  worker import order

    ultima = await prisma_svc.ultima_carga(session)
    if not ultima or not ultima["incompleta"] or ultima["aceptada"]:
        raise HTTPException(409, "La última carga de PRISMA no está pendiente de aceptar.")
    if not ultima["leidos"]:  # accepting «0 de N» would mark every project absent
        raise HTTPException(409, "La última carga llegó vacía: revise la conexión con PRISMA.")
    if not settings.prisma_db_host:
        raise HTTPException(409, "PRISMA no está configurado en este entorno.")
    try:
        importar_prisma.delay(aceptar_desde=ultima["leidos"])
    except Exception as e:
        raise HTTPException(503, "No se pudo encolar la carga. Intente de nuevo.") from e
    detalle = {k: ultima[k] for k in ("fecha", "leidos", "vigentes", "faltan")}
    audit_bulk(session, Proyecto.__tablename__, detalle, accion=prisma_svc.ACEPTAR_CARGA)
    await session.commit()
    return {"encolada": True}


@router.get("/{proyecto_id}", response_model=ProyectoDetalle)
async def detalle(
    proyecto_id: uuid.UUID,
    session: AsyncSession = Depends(get_session),
    _: Usuario = Depends(get_current_user),
):
    hoy = hoy_la_paz()
    row = (
        await session.execute(
            select(
                Proyecto,
                Municipio.nombre,
                func.coalesce(_atrasado(hoy), False),
                prisma_svc.atraso(hoy),
            )
            .options(defer(Proyecto.embedding))
            .outerjoin(Municipio, Municipio.codigo_ine == Proyecto.municipio_ine)
            .where(Proyecto.id == proyecto_id)
        )
    ).first()
    if not row:
        raise HTTPException(404, "Proyecto no encontrado.")
    p, mun, atrasado, atraso = row
    campos = {k: getattr(p, k) for k in ProyectoDetalle.model_fields if hasattr(p, k)}
    return ProyectoDetalle(
        **{**campos, "municipio": mun, "origen": p.origen.value, "calidad": p.calidad.value},
        atrasado=atrasado,
        atraso=atraso,
    )
