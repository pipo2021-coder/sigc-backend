"""Analyst evaluation of unit responses (sprint 4b plan 5)."""

import uuid
from datetime import date
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field, model_validator
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import require_permission, validador_o_enlace
from app.core.dates import hoy_la_paz
from app.core.db import get_session
from app.models import Usuario
from app.services.respuestas import EvaluacionError, evaluar, registrar_manual

router = APIRouter(prefix="/respuestas", tags=["respuestas"])


class Cumplimiento(BaseModel):
    """Read for `satisface` on a demand and, only as `pendiente`, for `parcial` on a demand."""

    tipo: Literal["en_el_acto", "pendiente", "acta"]
    texto: str | None = Field(default=None, min_length=1, max_length=5000)
    fecha_limite: date | None = None
    compromiso_id: uuid.UUID | None = None  # "acta": the case's acta commitment that fulfils it

    @model_validator(mode="after")
    def _pendiente(self):
        if self.texto is not None:
            self.texto = self.texto.strip() or None
        if self.tipo == "acta" and self.compromiso_id is None:
            raise ValueError("Indique el compromiso del acta que atiende el punto.")
        if self.tipo == "pendiente":
            if self.texto is None or self.fecha_limite is None:
                raise ValueError("Indique qué falta cumplir y su fecha límite.")
            if self.fecha_limite < hoy_la_paz():
                raise ValueError("La fecha para cumplir no puede ser anterior a hoy.")
        return self


class EvaluacionIn(BaseModel):
    resultado: str  # checked against the evaluacion_respuesta catalog in the service
    cumplimiento: Cumplimiento | None = None


class RespuestaManualIn(BaseModel):
    demanda_id: uuid.UUID | None = None
    compromiso_id: uuid.UUID | None = None
    cite: str = Field(min_length=1, max_length=200)
    fecha: date
    documento_id: uuid.UUID | None = None

    @model_validator(mode="after")
    def _un_item(self):
        if (self.demanda_id is None) == (self.compromiso_id is None):
            raise ValueError("Indique una demanda o un compromiso.")
        if self.fecha > hoy_la_paz():
            raise ValueError("La fecha de la respuesta no puede ser futura.")
        return self


@router.post("", status_code=201)
async def registrar_respuesta(
    data: RespuestaManualIn,
    session: AsyncSession = Depends(get_session),
    user: Usuario = Depends(validador_o_enlace),
):
    tipo, item_id = (
        ("demanda", data.demanda_id) if data.demanda_id else ("compromiso", data.compromiso_id)
    )
    try:
        return await registrar_manual(
            session, user, tipo, item_id, data.cite, data.fecha, data.documento_id
        )
    except EvaluacionError as e:
        raise HTTPException(e.status_code, e.detail) from None


@router.post("/{respuesta_id}/evaluar")
async def evaluar_respuesta(
    respuesta_id: uuid.UUID,
    data: EvaluacionIn,
    session: AsyncSession = Depends(get_session),
    user: Usuario = Depends(require_permission("validar")),
):
    try:
        return await evaluar(
            session, user, respuesta_id, data.resultado,
            data.cumplimiento.model_dump() if data.cumplimiento else None,
        )  # fmt: skip
    except EvaluacionError as e:
        raise HTTPException(e.status_code, e.detail) from None
