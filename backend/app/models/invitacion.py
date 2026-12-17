import uuid
from datetime import datetime

from sqlalchemy import DateTime, ForeignKey, Text
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base, IdMixin


class Invitacion(IdMixin, Base):
    __tablename__ = "invitacion"
    usuario_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("usuario.id"), index=True)
    # sha256 hex; the token itself is never stored
    token_hash: Mapped[str] = mapped_column(Text, unique=True)
    expira_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    usada_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
