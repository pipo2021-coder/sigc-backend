"""Assign demands and commitments to units (sprint 4b plan 4)."""

import uuid
from datetime import date
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Response
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import require_permission
from app.core.db import get_session
from app.models import Usuario
from app.services.asignacion import AsignacionError, asignar, devolver

router = APIRouter(prefix="/asignaciones", tags=["asignaciones"])


class AsignacionIn(BaseModel):
    objeto_tipo: Literal["demanda", "compromiso"]
    objeto_id: uuid.UUID
    entidad_id: uuid.UUID
    plazo_interno: date | None = None


@router.post("")
async def crear(
    data: AsignacionIn,
    session: AsyncSession = Depends(get_session),
    user: Usuario = Depends(require_permission("validar")),
):
    try:
        return await asignar(
            session, user, data.objeto_tipo, data.objeto_id, data.entidad_id, data.plazo_interno
        )
    except AsignacionError as e:
        raise HTTPException(e.status_code, e.detail) from None


class DevolucionIn(BaseModel):
    objeto_tipo: Literal["demanda", "compromiso"]
    objeto_id: uuid.UUID
    motivo: str


@router.post("/devolver", status_code=204)
async def devolver_item(
    data: DevolucionIn,
    session: AsyncSession = Depends(get_session),
    user: Usuario = Depends(require_permission("responder_compromisos")),
):
    try:
        await devolver(session, user, data.objeto_tipo, data.objeto_id, data.motivo)
    except AsignacionError as e:
        raise HTTPException(e.status_code, e.detail) from None
    return Response(status_code=204)
