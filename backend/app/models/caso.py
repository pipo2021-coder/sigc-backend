import enum
import uuid
from datetime import date, datetime

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    Date,
    DateTime,
    Float,
    ForeignKey,
    Index,
    Sequence,
    String,
    Text,
    UniqueConstraint,
    false,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Alcance, Base, IdMixin, OrigenMixin, pg_enum


class TipoOrigen(enum.StrEnum):
    pliego = "pliego"
    acuerdo = "acuerdo"
    conflicto = "conflicto"


class RolActor(enum.StrEnum):
    demandante = "demandante"
    demandado = "demandado"


# Number part of caso.codigo (SIGC-AAAA-NNNNN); a sequence so concurrent approvals never collide.
CASO_CODIGO_SEQ = Sequence("caso_codigo_seq", metadata=Base.metadata)


class Caso(IdMixin, OrigenMixin, Base):
    __tablename__ = "caso"
    __table_args__ = (
        CheckConstraint(
            "riesgo_estado IN ('formula','propuesto','validado')", name="riesgo_estado"
        ),
    )
    codigo: Mapped[str] = mapped_column(String(16), unique=True)  # SIGC-AAAA-NNNNN
    tipo_origen: Mapped[TipoOrigen] = mapped_column(pg_enum(TipoOrigen))
    titulo: Mapped[str] = mapped_column(Text)
    descripcion: Mapped[str | None] = mapped_column(Text)
    detalle: Mapped[str | None] = mapped_column(Text)
    fase: Mapped[str | None] = mapped_column(ForeignKey("fase.codigo"))
    tendencia: Mapped[str | None] = mapped_column(ForeignKey("tendencia.codigo"))
    riesgo_calculado: Mapped[float | None] = mapped_column(Float)
    riesgo_manual: Mapped[float | None] = mapped_column(Float)
    motivo_riesgo_manual: Mapped[str | None] = mapped_column(Text)
    riesgo_manual_por: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("usuario.id"))
    riesgo_manual_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # Agent risk: the proposal is applied on approval; riesgo_validado is what a revert restores.
    riesgo_nivel: Mapped[str | None] = mapped_column(String(20))
    riesgo_estado: Mapped[str] = mapped_column(
        String(20), default="formula", server_default="formula"
    )
    riesgo_propuesta_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("propuesta.id", ondelete="SET NULL")
    )
    riesgo_validado: Mapped[float | None] = mapped_column(Float)
    riesgo_nivel_validado: Mapped[str | None] = mapped_column(String(20))
    estado: Mapped[str] = mapped_column(ForeignKey("estado_caso.codigo"), index=True)
    sector_id: Mapped[str | None] = mapped_column(ForeignKey("sector.codigo"))
    municipio_ine: Mapped[str | None] = mapped_column(
        ForeignKey("municipio.codigo_ine"), index=True
    )
    alcance: Mapped[Alcance] = mapped_column(pg_enum(Alcance))
    institucion_propietaria_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("entidad.id"), index=True
    )
    fecha_inicio: Mapped[date | None] = mapped_column(Date)
    simat_id: Mapped[int | None] = mapped_column(unique=True)
    codice_expediente: Mapped[str | None] = mapped_column(Text)
    # Approved cause tree: {problema, causas, propuesta_id, aprobado_por, fecha}
    arbol_causas: Mapped[dict | None] = mapped_column(JSONB)


class CasoActor(IdMixin, Base):
    __tablename__ = "caso_actor"
    __table_args__ = (
        CheckConstraint("num_nonnulls(organizacion_id, persona_id) = 1", name="un_actor"),
        Index(
            "uq_caso_actor", "caso_id", "organizacion_id", "rol", unique=True,
            postgresql_where=text("organizacion_id IS NOT NULL"),
        ),
        Index(
            "uq_caso_actor_persona", "caso_id", "persona_id", "rol", unique=True,
            postgresql_where=text("persona_id IS NOT NULL"),
        ),
    )  # fmt: skip
    caso_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("caso.id", ondelete="CASCADE"), index=True
    )
    # Exactly one: an organization or a person (project rule).
    organizacion_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("organizacion.id"), index=True
    )
    persona_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("persona.id"), index=True)
    rol: Mapped[RolActor] = mapped_column(pg_enum(RolActor))
    por_confirmar: Mapped[bool] = mapped_column(Boolean, default=False, server_default=false())


class CasoHdr(IdMixin, Base):
    """A CÓDICE route sheet (hoja de ruta) tied to a case; a case may have several."""

    __tablename__ = "caso_hdr"
    __table_args__ = (
        UniqueConstraint("fuente", "nur", name="uq_caso_hdr_fuente_nur"),
        CheckConstraint("origen IN ('codice','manual','propuesta')", name="origen"),
    )
    caso_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("caso.id", ondelete="CASCADE"), index=True
    )
    fuente: Mapped[str] = mapped_column(String(20))
    nur: Mapped[str] = mapped_column(Text)
    origen: Mapped[str] = mapped_column(String(20))  # codice | manual | propuesta
