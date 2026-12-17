import uuid

from sqlalchemy import ForeignKey, Text
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base, IdMixin, OrigenMixin


class Contacto(IdMixin, OrigenMixin, Base):
    """Who heads or signs for the organization of a case; `persona_id` ties it to the registered
    person. Phones live only here: only roles with `ver_contactos` see it (project rule)."""

    __tablename__ = "contacto"
    caso_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("caso.id", ondelete="CASCADE"), index=True
    )
    organizacion_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("organizacion.id"))
    persona_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("persona.id"))
    documento_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("documento.id"))
    nombre: Mapped[str] = mapped_column(Text)
    cargo: Mapped[str | None] = mapped_column(Text)  # role in the organization
    telefonos: Mapped[list[str]] = mapped_column(ARRAY(Text), default=list)
