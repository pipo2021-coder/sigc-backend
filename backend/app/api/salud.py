"""Health of the external integrations: one row per system for the Integraciones screen."""

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import require_permission
from app.core.db import get_session
from app.core.permissions import puede
from app.models import Usuario
from app.services import salud
from app.services.carga_simat import institucion_simat

router = APIRouter(prefix="/salud", tags=["salud"])


@router.get("/integraciones")
async def integraciones(
    session: AsyncSession = Depends(get_session),
    user: Usuario = Depends(require_permission("ver_salud")),
):
    propia = await _propia(session, user)
    # the retry of parked documents is offered only to who can use it
    return await salud.resumen(
        session, propia=propia, reintenta=propia and puede(user.rol, "administrar")
    )


async def _propia(session: AsyncSession, user: Usuario) -> bool:
    """The institution that owns the CÓDICE cases (rule 8), as the Detector page asks."""
    return user.institucion_id is not None and user.institucion_id == await institucion_simat(
        session
    )


@router.post("/detector/reintentar")
async def reintentar_detector(
    fuente: str = Query(max_length=40),
    session: AsyncSession = Depends(get_session),
    user: Usuario = Depends(require_permission("administrar")),
):
    """Hands back to the detector the documents of one CÓDICE source that it parked."""
    if not await _propia(session, user):
        raise HTTPException(404, "No encontrado.")
    return {"reintentados": await salud.reintentar_aparcados(session, fuente)}
