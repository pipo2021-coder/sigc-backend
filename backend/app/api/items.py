"""Demandas, acuerdos and compromisos added or edited by hand on an existing case."""

import uuid
from datetime import date

from fastapi import APIRouter, Depends
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.casos import _visible
from app.api.deps import require_permission
from app.core.db import get_session
from app.models import Usuario
from app.services import edicion

router = APIRouter(tags=["items"])


class DemandaIn(BaseModel):
    texto: str = Field(min_length=1, max_length=5000)
    sector_id: str | None = None
    plazo: date | None = None
    base_legal: str | None = Field(default=None, max_length=5000)


class DemandaEdit(BaseModel):
    texto: str = Field(default=None, min_length=1, max_length=5000)
    sector_id: str | None = None
    plazo: date | None = None
    base_legal: str | None = Field(default=None, max_length=5000)


class AcuerdoIn(BaseModel):
    fecha_firma: date
    lugar: str | None = Field(default=None, max_length=500)
    documento_id: uuid.UUID | None = None


class AcuerdoEdit(BaseModel):
    fecha_firma: date | None = None
    lugar: str | None = Field(default=None, max_length=500)
    documento_id: uuid.UUID | None = None


class CompromisoIn(BaseModel):
    texto: str = Field(min_length=1, max_length=5000)
    fecha_limite: date | None = None
    demanda_id: uuid.UUID | None = None


class CompromisoEdit(BaseModel):
    texto: str = Field(default=None, min_length=1, max_length=5000)
    fecha_limite: date | None = None
    demanda_id: uuid.UUID | None = None


@router.post("/casos/{caso_id}/demandas", status_code=201)
async def agregar_demanda(
    caso_id: uuid.UUID,
    body: DemandaIn,
    session: AsyncSession = Depends(get_session),
    user: Usuario = Depends(require_permission("registrar")),
):
    caso = await _visible(session, caso_id, user)
    d = await edicion.agregar_demanda(session, caso, body.model_dump())
    return {"id": str(d.id), "numero": d.numero}


@router.patch("/demandas/{demanda_id}")
async def editar_demanda(
    demanda_id: uuid.UUID,
    body: DemandaEdit,
    session: AsyncSession = Depends(get_session),
    user: Usuario = Depends(require_permission("registrar")),
):
    d = await edicion.editar_demanda(session, user, demanda_id, body.model_dump(exclude_unset=True))
    return {"id": str(d.id), "numero": d.numero}


@router.post("/casos/{caso_id}/acuerdos", status_code=201)
async def agregar_acuerdo(
    caso_id: uuid.UUID,
    body: AcuerdoIn,
    session: AsyncSession = Depends(get_session),
    user: Usuario = Depends(require_permission("registrar")),
):
    caso = await _visible(session, caso_id, user)
    a = await edicion.agregar_acuerdo(session, caso, body.model_dump())
    return {"id": str(a.id)}


@router.patch("/acuerdos/{acuerdo_id}")
async def editar_acuerdo(
    acuerdo_id: uuid.UUID,
    body: AcuerdoEdit,
    session: AsyncSession = Depends(get_session),
    user: Usuario = Depends(require_permission("registrar")),
):
    a = await edicion.editar_acuerdo(session, user, acuerdo_id, body.model_dump(exclude_unset=True))
    return {"id": str(a.id)}


@router.post("/acuerdos/{acuerdo_id}/compromisos", status_code=201)
async def agregar_compromiso(
    acuerdo_id: uuid.UUID,
    body: CompromisoIn,
    session: AsyncSession = Depends(get_session),
    user: Usuario = Depends(require_permission("registrar")),
):
    c = await edicion.agregar_compromiso(session, user, acuerdo_id, body.model_dump())
    return {"id": str(c.id)}


@router.patch("/compromisos/{compromiso_id}")
async def editar_compromiso(
    compromiso_id: uuid.UUID,
    body: CompromisoEdit,
    session: AsyncSession = Depends(get_session),
    user: Usuario = Depends(require_permission("registrar")),
):
    c = await edicion.editar_compromiso(
        session, user, compromiso_id, body.model_dump(exclude_unset=True)
    )
    return {"id": str(c.id)}
