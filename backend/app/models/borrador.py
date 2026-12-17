import enum
import uuid
from datetime import datetime

from sqlalchemy import DateTime, ForeignKey, String, Text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base, IdMixin, pg_enum


class EstadoBorrador(enum.StrEnum):
    revisando = "revisando"
    listo = "listo"
    error = "error"


class BorradorRespuesta(IdMixin, Base):
    """A unit's draft reply to a demand, reviewed by the AI before it goes out by CÓDICE.
    Advice only: it is not a response and changes nothing in the case."""

    __tablename__ = "borrador_respuesta"
    demanda_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("demanda.id", ondelete="CASCADE"), index=True
    )
    entidad_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("entidad.id"))
    autor_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("usuario.id"))
    documento_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("documento.id"))
    comentario: Mapped[str | None] = mapped_column(Text)
    estado: Mapped[EstadoBorrador] = mapped_column(
        pg_enum(EstadoBorrador), default=EstadoBorrador.revisando
    )
    revision: Mapped[dict | None] = mapped_column(JSONB)
    version_prompt: Mapped[str | None] = mapped_column(String(20))
    revisado_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
