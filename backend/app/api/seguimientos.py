"""Follow-ups and events written from the case file."""

import uuid

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.casos import _editable, _visible
from app.api.deps import require_permission
from app.core.db import get_session
from app.models import Evento, Usuario
from app.schemas.seguimiento import EventoEdit, EventoIn, ReactivacionIn, SeguimientoIn
from app.services import bloqueos
from app.services import seguimiento as svc
from app.services.reactivacion import Disparador, reactivar

router = APIRouter(tags=["seguimientos"])


@router.post("/casos/{caso_id}/seguimientos", status_code=201)
async def crear_seguimiento(
    caso_id: uuid.UUID,
    body: SeguimientoIn,
    session: AsyncSession = Depends(get_session),
    user: Usuario = Depends(require_permission("registrar")),
):
    # Route, not service: cerrar_caso writes its own follow-up once the case is closed.
    caso = await _editable(session, caso_id, user)
    s = await svc.registrar_seguimiento(session, user, caso, body)
    await session.commit()
    return {"id": str(s.id)}


@router.post("/casos/{caso_id}/eventos", status_code=201)
async def crear_evento(
    caso_id: uuid.UUID,
    body: EventoIn,
    session: AsyncSession = Depends(get_session),
    user: Usuario = Depends(require_permission("registrar")),
):
    caso = await _visible(session, caso_id, user)
    e = await svc.registrar_evento(session, user, caso, body)
    await session.commit()
    return {"id": str(e.id)}


@router.patch("/eventos/{evento_id}")
async def editar_evento(
    evento_id: uuid.UUID,
    body: EventoEdit,
    session: AsyncSession = Depends(get_session),
    user: Usuario = Depends(require_permission("registrar")),
):
    evento = await session.scalar(
        bloqueos.alcance(select(Evento), user).where(Evento.id == evento_id)
    )
    if evento is None:
        raise HTTPException(404, "Evento no encontrado.")
    e = await svc.editar_evento(session, evento, body.model_dump(exclude_unset=True))
    await session.commit()
    return {"id": str(e.id)}


@router.post("/casos/{caso_id}/reactivar")
async def reactivar_caso(
    caso_id: uuid.UUID,
    body: ReactivacionIn,
    session: AsyncSession = Depends(get_session),
    user: Usuario = Depends(require_permission("validar")),
):
    tipo = "seguimiento" if body.seguimiento_id else "evento"
    disparador = Disparador(tipo, seguimiento_id=body.seguimiento_id, evento_id=body.evento_id)
    incumplidos = [i.model_dump() for i in body.incumplidos]
    caso = await reactivar(session, user, caso_id, disparador, incumplidos)
    estado = caso.estado
    await session.commit()
    return {"caso_estado": estado}
