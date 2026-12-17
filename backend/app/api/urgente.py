"""What the authority must see now: urgent items, observation and yesterday."""

from fastapi import APIRouter, Depends
from sqlalchemy.ext.asyncio import AsyncSession

from app.agents.llm import contactos_para
from app.api.deps import require_permission
from app.core.dates import ahora
from app.core.db import get_session
from app.models import Usuario
from app.services import dashboard_hoy, tablero_diario, urgencias

router = APIRouter(prefix="/urgente", tags=["urgente"])


@router.get("")
async def urgente(
    session: AsyncSession = Depends(get_session),
    user: Usuario = Depends(require_permission("ver_urgente")),
):
    return contactos_para(user.rol, await urgencias.armar(session, user, ahora()))


@router.get("/tablero")
async def tablero(
    session: AsyncSession = Depends(get_session),
    user: Usuario = Depends(require_permission("ver_urgente")),
):
    return contactos_para(user.rol, await dashboard_hoy.armar(session, user, ahora()))


@router.get("/tablero-diario")
async def tablero_diario_hoy(
    session: AsyncSession = Depends(get_session),
    user: Usuario = Depends(require_permission("ver_urgente")),
):
    return contactos_para(user.rol, await tablero_diario.armar(session, user, ahora()))
