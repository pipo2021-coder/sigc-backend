"""Consultor of the "Hoy" screen: plain-language questions about the institution, read-only."""

from typing import Literal

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from app.agents.consultor import agent
from app.agents.llm import contactos_para
from app.api.deps import require_permission
from app.core import security
from app.core.config import settings
from app.core.dates import ahora, hoy_la_paz
from app.core.db import get_session
from app.models import Usuario
from app.services import gasto_ia

router = APIRouter(prefix="/consultor", tags=["consultor"])


class Turno(BaseModel):
    rol: Literal["usuario", "consultor"]
    texto: str = Field(min_length=1, max_length=2000)


class PreguntaIn(BaseModel):
    pregunta: str = Field(min_length=1, max_length=500)
    historial: list[Turno] = Field(default_factory=list, max_length=12)


async def _contar_pregunta(user: Usuario) -> None:
    """Per-user daily limit (B4-29), counted in Redis so every API worker shares it."""
    clave = f"consultor:preguntas:{user.id}:{hoy_la_paz().isoformat()}"
    n = await security.redis.incr(clave)
    if n == 1:
        await security.redis.expire(clave, 2 * 86400)  # outlives the La Paz day
    if n > settings.consultor_preguntas_por_dia:
        raise HTTPException(
            429,
            f"Llegó al límite de {settings.consultor_preguntas_por_dia} preguntas por día. "
            "Podrá volver a preguntar mañana.",
        )


@router.post("")
async def preguntar(
    body: PreguntaIn,
    session: AsyncSession = Depends(get_session),
    user: Usuario = Depends(require_permission("ver_urgente")),
):
    if not settings.consultor_activo:
        raise HTTPException(
            409, "El consultor está apagado; se enciende después de medir sus evals."
        )
    if not await gasto_ia.presupuesto_disponible(session):  # B4-29: like riesgo and medios
        # 429 like the daily limit (409 is «apagado»): the dock shows the sentence as it is
        raise HTTPException(
            429, "Se alcanzó el tope mensual de gasto de IA; vuelve el mes próximo."
        )
    await _contar_pregunta(user)
    historial = [t.model_dump() for t in body.historial]
    salida = await agent.responder(session, user, body.pregunta, historial, ahora())
    return contactos_para(user.rol, salida)  # the model reads phones; the authority does not
