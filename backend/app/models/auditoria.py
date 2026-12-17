import uuid
from datetime import datetime

from sqlalchemy import DateTime, ForeignKey, String, func
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.core.dates import ahora
from app.models.base import Base, IdMixin


class Auditoria(IdMixin, Base):
    __tablename__ = "auditoria"
    usuario_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("usuario.id"), index=True)
    accion: Mapped[str] = mapped_column(String(20))
    objeto_tipo: Mapped[str] = mapped_column(String(50))
    objeto_id: Mapped[str | None] = mapped_column(String(64), index=True)
    antes: Mapped[dict | None] = mapped_column(JSONB)
    despues: Mapped[dict | None] = mapped_column(JSONB)
    fecha: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), default=ahora
    )
