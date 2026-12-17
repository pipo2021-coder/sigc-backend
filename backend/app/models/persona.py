import uuid

from sqlalchemy import ForeignKey, Text
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base, IdMixin, OrigenMixin


class Persona(IdMixin, OrigenMixin, Base):
    """A person who can be a direct actor (project rule): only their role and whom
    they represent. No CI and no phones here; contacts live in `contacto`, analyst-only."""

    __tablename__ = "persona"
    nombre: Mapped[str] = mapped_column(Text)
    nombre_normalizado: Mapped[str] = mapped_column(Text, index=True)
    alias: Mapped[list[str]] = mapped_column(ARRAY(Text), default=list)
    cargo: Mapped[str | None] = mapped_column(Text)
    organizacion_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("organizacion.id"))
