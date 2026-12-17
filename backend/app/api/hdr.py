"""Route sheets (HDR) added to or removed from a case by hand."""

import re
import uuid
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, field_validator
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.concurrency import run_in_threadpool

from app.api.deps import filtrar_casos, require_permission
from app.core.db import get_session
from app.integrations.codice import connect_codice, normalizar_codigo_hr
from app.integrations.codice.documentos import existe_nur
from app.models import Caso, CasoHdr, Usuario
from app.services.edicion import _no_cerrado
from app.services.hdr import mensaje_ocupada
from app.services.respuestas import EvaluacionError, quitar_de_hdr

router = APIRouter(prefix="/casos", tags=["hdr"])

NUR = re.compile(r"^[A-Za-z0-9/._-]{1,40}$")  # same as the manual upload (api/documentos.py)


class HdrIn(BaseModel):
    fuente: Literal["codice2", "codice_emapa", "codice_v2"]
    nur: str

    @field_validator("nur")
    @classmethod
    def _nur(cls, v: str) -> str:
        v = v.strip()
        if not NUR.match(v):
            raise ValueError("Hoja de ruta no válida: use letras, números, / . _ - (máx. 40).")
        return normalizar_codigo_hr(v)


def _existe_codice(fuente: str, nur: str) -> bool:
    with connect_codice(fuente) as conn:
        return existe_nur(conn, nur)


def get_existe_nur():
    """None = live CÓDICE read; tests replace this dependency with a fake."""
    return None


async def _caso(session: AsyncSession, user: Usuario, caso_id: uuid.UUID) -> Caso:
    caso = await session.scalar(
        filtrar_casos(select(Caso).where(Caso.id == caso_id), user).with_for_update(of=Caso)
    )
    if caso is None:
        raise HTTPException(404, "Caso no encontrado.")
    _no_cerrado(caso)  # only the writes use it
    return caso


async def _libre(session: AsyncSession, caso_id: uuid.UUID, datos: HdrIn) -> None:
    """409 if the HDR is already tied to a case."""
    mensaje = await mensaje_ocupada(session, caso_id, datos.fuente, datos.nur)
    if mensaje:
        raise HTTPException(409, mensaje)


@router.post("/{caso_id}/hdr", status_code=201)
async def agregar(
    caso_id: uuid.UUID,
    datos: HdrIn,
    session: AsyncSession = Depends(get_session),
    user: Usuario = Depends(require_permission("validar")),
    existe=Depends(get_existe_nur),
):
    caso = await _caso(session, user, caso_id)
    try:
        hallada = await run_in_threadpool(existe or _existe_codice, datos.fuente, datos.nur)
    except Exception:
        raise HTTPException(503, "CÓDICE no responde; intente de nuevo.") from None
    if not hallada:
        raise HTTPException(422, "La hoja de ruta no existe en CÓDICE.")
    await _libre(session, caso_id, datos)
    hdr = CasoHdr(caso_id=caso.id, fuente=datos.fuente, nur=datos.nur, origen="manual")
    session.add(hdr)
    if not caso.codice_expediente:
        caso.codice_expediente = f"{datos.fuente}:{datos.nur}"
    try:
        await session.commit()
    except IntegrityError:  # a concurrent add of the same NUR won the unique index
        await session.rollback()
        await _libre(session, caso_id, datos)
        raise
    return {"id": str(hdr.id)}


@router.delete("/{caso_id}/hdr/{hdr_id}", status_code=204)
async def quitar(
    caso_id: uuid.UUID,
    hdr_id: uuid.UUID,
    session: AsyncSession = Depends(get_session),
    user: Usuario = Depends(require_permission("validar")),
):
    caso = await _caso(session, user, caso_id)
    hdr = await session.scalar(
        select(CasoHdr).where(CasoHdr.id == hdr_id, CasoHdr.caso_id == caso.id)
    )
    if hdr is None:
        raise HTTPException(404, "Hoja de ruta no encontrada.")
    await session.delete(hdr)
    if caso.codice_expediente == f"{hdr.fuente}:{hdr.nur}":
        siguiente = await session.scalar(
            select(CasoHdr)
            .where(CasoHdr.caso_id == caso.id, CasoHdr.id != hdr.id)
            .order_by(CasoHdr.created_at)
            .limit(1)
        )
        caso.codice_expediente = siguiente and f"{siguiente.fuente}:{siguiente.nur}"
    try:
        await quitar_de_hdr(session, caso.id, hdr.fuente, hdr.nur)
    except EvaluacionError as e:  # a point it closed cannot reopen on its own
        await session.rollback()
        raise HTTPException(e.status_code, e.detail) from None
    await session.commit()
