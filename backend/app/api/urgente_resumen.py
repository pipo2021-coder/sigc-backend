"""The /hoy Resumen tab: the same one-page dashboard as page 1 of the daily report."""

from fastapi import APIRouter, Depends
from sqlalchemy.ext.asyncio import AsyncSession

from app.agents.llm import contactos_para
from app.api.deps import require_permission
from app.core.dates import LA_PAZ, ahora
from app.core.db import get_session
from app.core.memo import memo
from app.models import Usuario
from app.services import cifras_diarias, urgencias

router = APIRouter(prefix="/urgente", tags=["urgente"])
CACHE_S = 60  # like the /hoy list it is built from


@router.get("/resumen")
async def resumen(
    session: AsyncSession = Depends(get_session),
    user: Usuario = Depends(require_permission("ver_urgente")),
):
    momento = ahora()
    hoy = momento.astimezone(LA_PAZ).date()

    async def calcular():
        lista = await urgencias.armar(session, user, momento)
        return await cifras_diarias.tablero(session, user, lista, hoy)

    clave = ("urgente_resumen", user.institucion_id, user.rol, user.entidad_id, hoy)
    return contactos_para(user.rol, await memo(clave, CACHE_S, calcular))
