"""Route sheets (HDR) tied to cases."""

import uuid

from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import Caso, CasoHdr
from app.services.hdr_sql import BACKFILL

BACKFILL_SQL = text(BACKFILL)


async def hdr_con_caso(session: AsyncSession, fuente: str, nur: str) -> uuid.UUID | None:
    """The case this HDR is already tied to, if any."""
    return await session.scalar(
        select(CasoHdr.caso_id).where(CasoHdr.fuente == fuente, CasoHdr.nur == nur)
    )


async def mensaje_ocupada(session: AsyncSession, caso_id: uuid.UUID, fuente: str, nur: str):
    """Why this HDR cannot be tied to the case (the 409 text), or None if it is free."""
    otro = await hdr_con_caso(session, fuente, nur)
    if otro is None:
        return None
    if otro == caso_id:
        return "La hoja de ruta ya está asociada a este caso."
    codigo = await session.scalar(select(Caso.codigo).where(Caso.id == otro))
    return f"La hoja de ruta ya está asociada al caso {codigo}."
