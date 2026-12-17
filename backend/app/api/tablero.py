"""General dashboard (sprint 4, enriched in 8b): routing only, aggregates in services.tablero."""

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy.ext.asyncio import AsyncSession

from app.agents.llm import contactos_para
from app.api.deps import get_current_user
from app.core.db import get_session
from app.models import Usuario
from app.services import tablero as svc

router = APIRouter(prefix="/tablero", tags=["tablero"])


@router.get("")
async def tablero(
    departamento: str | None = None,
    semanas: int = 13,
    session: AsyncSession = Depends(get_session),
    user: Usuario = Depends(get_current_user),
):
    if semanas not in (4, 13, 52):
        raise HTTPException(422, "semanas debe ser 4, 13 o 52.")
    return contactos_para(user.rol, await svc.tablero(session, user, departamento, semanas))


@router.get("/actividad")
async def actividad(
    limit: int = Query(8, ge=1, le=30),
    departamento: str | None = None,
    session: AsyncSession = Depends(get_session),
    user: Usuario = Depends(get_current_user),
):
    return contactos_para(user.rol, await svc.actividad(session, user, limit, departamento))
