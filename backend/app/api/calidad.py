from fastapi import APIRouter, Depends, Query
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import require_permission
from app.api.medios import del_ministerio
from app.core.dates import ahora
from app.core.db import get_session
from app.models import Usuario
from app.services import abc, medios, salud
from app.services.calidad import diferencias_simat, registros, resumen

router = APIRouter(prefix="/calidad", tags=["calidad"])


@router.get("/resumen")
async def get_resumen(
    pendientes_desde: int = Query(0, ge=0),
    session: AsyncSession = Depends(get_session),
    # rule 8 (B5-48): the SIMAT history, its proposals and PRISMA belong to the institution that
    # owns the SIMAT, like Medios and the detector
    _: Usuario = Depends(del_ministerio),
):
    return await resumen(session, pendientes_desde=pendientes_desde)


@router.get("/registros")
async def get_registros(
    session: AsyncSession = Depends(get_session),
    user: Usuario = Depends(require_permission("validar")),
):
    return await registros(session, user)


@router.get("/simat")
async def get_simat(
    session: AsyncSession = Depends(get_session),
    user: Usuario = Depends(require_permission("validar")),
):
    return await diferencias_simat(session, user)


@router.get("/medios")
async def get_medios(
    session: AsyncSession = Depends(get_session),
    _: Usuario = Depends(del_ministerio),  # rule 8: the ministry's monitor, queue and budget
):
    # `activo`: with the monitor off no source has notes, and that is not a problem (B5-55)
    return await medios.estado_fuentes(session, ahora()) | {"activo": salud.encendido("medios")}


@router.get("/abc")
async def get_abc(
    session: AsyncSession = Depends(get_session),
    user: Usuario = Depends(require_permission("validar")),
):
    return await abc.estado_fuente(session, user)
