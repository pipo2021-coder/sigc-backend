import uuid

from sqlalchemy import Boolean, ForeignKey, Index, Integer, Text, text
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Alcance, Base, IdMixin, OrigenMixin, pg_enum


class Entidad(IdMixin, OrigenMixin, Base):
    __tablename__ = "entidad"
    __table_args__ = (
        Index("uq_entidad_codice_oficina", "codice_fuente", "codice_oficina_id", unique=True),
        Index(
            "uq_entidad_codice_raiz",
            "codice_fuente",
            "codice_entidad_id",
            unique=True,
            postgresql_where=text("codice_oficina_id IS NULL"),
        ),
        Index(
            "uq_entidad_codice_v2_oficina",
            "codice_v2_oficina_id",
            unique=True,
            postgresql_where=text("codice_v2_oficina_id IS NOT NULL"),
        ),
    )
    nombre: Mapped[str] = mapped_column(Text)
    sigla: Mapped[str | None] = mapped_column(Text)
    nivel: Mapped[Alcance] = mapped_column(pg_enum(Alcance))
    padre_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("entidad.id"))
    competencias: Mapped[str | None] = mapped_column(Text)
    vigente: Mapped[bool] = mapped_column(Boolean, default=True)
    codice_fuente: Mapped[str | None] = mapped_column(Text)
    codice_entidad_id: Mapped[int | None] = mapped_column(Integer)
    codice_oficina_id: Mapped[int | None] = mapped_column(Integer)
    # Second pair: the same unit's office in CÓDICE v2 (own id space, v1 keeps running).
    codice_v2_oficina_id: Mapped[int | None] = mapped_column(Integer)
    bajo_tuicion: Mapped[bool] = mapped_column(Boolean, default=False, server_default="false")
    # use_alter: cargo.institucion_id points back at entidad.
    cargo_tutor_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("cargo.id", use_alter=True, name="fk_entidad_cargo_tutor_id_cargo")
    )
