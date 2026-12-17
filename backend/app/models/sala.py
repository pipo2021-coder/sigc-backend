import uuid
from datetime import datetime

from sqlalchemy import DateTime, ForeignKey, func
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base


class Sala(Base):
    """Shared crisis-room state: one row per institution, polled by the TV screens."""

    __tablename__ = "sala"
    institucion_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("entidad.id"), primary_key=True)
    estado: Mapped[dict] = mapped_column(JSONB)
    actualizado_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    actualizado_por: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("usuario.id"))
