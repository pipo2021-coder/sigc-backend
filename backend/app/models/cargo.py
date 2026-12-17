import enum
import uuid

from sqlalchemy import Boolean, ForeignKey, Index, Integer, Text, text
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base, IdMixin, pg_enum


class NivelCargo(enum.StrEnum):
    direccion = "direccion"
    viceministerio = "viceministerio"
    gabinete = "gabinete"  # Jefatura de Gabinete: top of the ladder
    ministro = "ministro"


# The ladder stops here: Álvaro 2026-10-29, the ministro is never notified.
TOPE = (NivelCargo.gabinete, NivelCargo.ministro)


class Cargo(IdMixin, Base):
    """A post (not a person) in an institution's escalation ladder."""

    __tablename__ = "cargo"
    __table_args__ = (
        Index(
            "uq_cargo_por_defecto",
            "institucion_id",
            unique=True,
            postgresql_where=text("por_defecto"),
        ),
    )
    nombre: Mapped[str] = mapped_column(Text)
    unidad: Mapped[str | None] = mapped_column(Text)
    funciones: Mapped[str | None] = mapped_column(Text)
    nivel: Mapped[NivelCargo] = mapped_column(pg_enum(NivelCargo))
    superior_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("cargo.id"), index=True)
    institucion_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("entidad.id"), index=True)
    whatsapp: Mapped[str | None] = mapped_column(Text)
    email: Mapped[str | None] = mapped_column(Text)
    # Who holds the post today, from mdpyep-core (reviewed CSV); shown next to the cargo.
    titular_nombre: Mapped[str | None] = mapped_column(Text)
    # How to reach the titular, shown on the ficha; never an aviso channel (that is whatsapp).
    celular: Mapped[str | None] = mapped_column(Text)
    interno: Mapped[str | None] = mapped_column(Text)
    # Liaison who receives the top-of-ladder reminders for this post.
    enlace_nombre: Mapped[str | None] = mapped_column(Text)
    enlace_whatsapp: Mapped[str | None] = mapped_column(Text)
    enlace_email: Mapped[str | None] = mapped_column(Text)
    # Oficina id in CÓDICE, to match a document's recipient to this post.
    codice_oficina_id: Mapped[int | None] = mapped_column(Integer)
    codice_v2_oficina_id: Mapped[int | None] = mapped_column(Integer)
    # The institution's default viceministerio.
    por_defecto: Mapped[bool] = mapped_column(Boolean, default=False, server_default="false")
    # An imported tree stays inactive until an admin activates it.
    activo: Mapped[bool] = mapped_column(Boolean, default=False, server_default="false")
