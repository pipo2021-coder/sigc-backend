"""Closed catalogs for the UI selects (project rule)."""

from fastapi import APIRouter, Depends, Query
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.agents.normalizer.rules import canon
from app.api.deps import get_current_user
from app.core.db import get_session
from app.models import (
    EstadoCaso,
    EvaluacionRespuesta,
    Fase,
    FuenteSeguimiento,
    MedidaPresion,
    Ministerio,
    MotivoDevolucion,
    MotivoIncumplimiento,
    Municipio,
    Sector,
    Tendencia,
    TipoEvento,
    Usuario,
)

router = APIRouter(prefix="/catalogos", tags=["catalogos"])
CATALOGOS = {
    "sectores": Sector,
    "fases": Fase,
    "tendencias": Tendencia,
    "estados_caso": EstadoCaso,
    "medidas_presion": MedidaPresion,
    "motivos_devolucion": MotivoDevolucion,
    "evaluaciones_respuesta": EvaluacionRespuesta,
    "fuentes_seguimiento": FuenteSeguimiento,
    "motivos_incumplimiento": MotivoIncumplimiento,
    "tipos_evento": TipoEvento,
    "ministerios": Ministerio,
}


@router.get("")
async def catalogos(
    session: AsyncSession = Depends(get_session), _: Usuario = Depends(get_current_user)
):
    out = {}
    for nombre, model in CATALOGOS.items():
        rows = await session.execute(select(model.codigo, model.nombre).order_by(model.orden))
        out[nombre] = [{"codigo": c, "nombre": n} for c, n in rows.all()]
    return out


@router.get("/municipios")
async def municipios(
    q: str = Query(min_length=2, max_length=60),
    session: AsyncSession = Depends(get_session),
    _: Usuario = Depends(get_current_user),
):
    # 343 rows: matching accent-insensitively in Python avoids a new Postgres extension.
    buscado = canon(q)
    rows = await session.execute(
        select(Municipio.codigo_ine, Municipio.nombre, Municipio.departamento).order_by(
            Municipio.nombre
        )
    )
    return [
        {"codigo_ine": c, "nombre": n, "departamento": d}
        for c, n, d in rows.all()
        if buscado in canon(n)
    ][:20]
