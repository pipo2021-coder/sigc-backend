"""Demands and commitments by deadline situation (sprint 4 "Compromisos y alertas")."""

import uuid
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.agents.llm import contactos_para
from app.api.deps import filtrar_casos, get_current_user, validador_o_enlace
from app.core.dates import hoy_la_paz
from app.core.db import get_session
from app.models import Acuerdo, Caso, Compromiso, Municipio, Usuario
from app.services import compromisos as svc
from app.services.compromisos import situacion  # noqa: F401  (re-exported: casos, tests)
from app.services.consultas import validar_catalogo
from app.services.cumplimiento import cumplir
from app.services.respuestas import EvaluacionError

router = APIRouter(prefix="/compromisos", tags=["compromisos"])
Situacion = Literal["vencido", "por_vencer", "en_plazo", "sin_plazo", "cerrado"]


@router.get("")
async def listar(
    situacion_: Situacion | None = Query(default=None, alias="situacion"),
    entidad_id: uuid.UUID | None = None,
    tipo: Literal["demanda", "compromiso"] | None = None,
    q: str | None = Query(default=None, max_length=100),
    devueltos: bool = False,
    departamento: str | None = None,  # of the case: the Tablero's «Ver cuáles» (B4-34)
    session: AsyncSession = Depends(get_session),
    user: Usuario = Depends(get_current_user),
):
    hoy = hoy_la_paz()
    if departamento is not None:
        await validar_catalogo(session, "departamento", Municipio.departamento, departamento)
    datos = await svc.listar(
        session, user, hoy, situacion_, entidad_id, tipo, q, devueltos, departamento
    )
    return contactos_para(user.rol, datos)  # rule 3 (B2-01)


@router.get("/unidades")
async def unidades(
    session: AsyncSession = Depends(get_session),
    user: Usuario = Depends(get_current_user),
):
    return await svc.unidades(session, user)


class CumplirIn(BaseModel):
    documento_id: uuid.UUID | None = None  # proof is optional (Álvaro 05/11/2026)


@router.get("/{compromiso_id}/caso")
async def caso_del_compromiso(
    compromiso_id: uuid.UUID,
    session: AsyncSession = Depends(get_session),
    user: Usuario = Depends(get_current_user),
):
    """Case a commitment belongs to (target of the notice link), within the user's visibility."""
    caso_id = await session.scalar(
        filtrar_casos(
            select(Caso.id)
            .join(Acuerdo, Acuerdo.caso_id == Caso.id)
            .join(Compromiso, Compromiso.acuerdo_id == Acuerdo.id),
            user,
        ).where(Compromiso.id == compromiso_id)
    )
    if caso_id is None:
        raise HTTPException(404, "Compromiso no encontrado.")
    return {"caso_id": str(caso_id)}


@router.post("/{compromiso_id}/cumplir")
async def cumplir_compromiso(
    compromiso_id: uuid.UUID,
    data: CumplirIn,
    session: AsyncSession = Depends(get_session),
    user: Usuario = Depends(validador_o_enlace),
):
    try:
        return await cumplir(session, user, compromiso_id, data.documento_id)
    except EvaluacionError as e:
        raise HTTPException(e.status_code, e.detail) from None
