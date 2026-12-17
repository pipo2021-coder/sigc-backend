import enum
import uuid
from datetime import datetime

from sqlalchemy import Boolean, DateTime, Float, ForeignKey, Index, String, Text, text
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base, IdMixin, pg_enum


class EstadoPropuesta(enum.StrEnum):
    pendiente = "pendiente"
    aprobada = "aprobada"
    corregida = "corregida"
    rechazada = "rechazada"
    requiere_revision = "requiere_revision"
    reemplazada = "reemplazada"


class Propuesta(IdMixin, Base):
    __tablename__ = "propuesta"
    __table_args__ = (
        Index(
            "uq_propuesta_filtro_detector_pendiente", "objeto_tipo", unique=True,
            postgresql_where=text(
                "objeto_tipo = 'filtro_detector' AND estado IN ('pendiente', 'requiere_revision')"
            ),
        ),
        Index(  # one evaluation per CÓDICE seguimiento (task retries)
            "uq_propuesta_evaluacion_seguimiento", "objeto_tipo", "objeto_id", unique=True,
            postgresql_where=text("objeto_tipo = 'evaluacion_seguimiento'"),
        ),
    )  # fmt: skip
    agente: Mapped[str] = mapped_column(String(50), index=True)
    version_prompt: Mapped[str | None] = mapped_column(String(20))
    objeto_tipo: Mapped[str] = mapped_column(String(50))
    objeto_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), index=True)
    contenido: Mapped[dict] = mapped_column(JSONB)
    confianza: Mapped[float | None] = mapped_column(Float)
    justificacion: Mapped[str | None] = mapped_column(Text)
    estado: Mapped[EstadoPropuesta] = mapped_column(
        pg_enum(EstadoPropuesta), default=EstadoPropuesta.pendiente, index=True
    )
    revisor_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("usuario.id"))
    correccion: Mapped[dict | None] = mapped_column(JSONB)
    motivo: Mapped[str | None] = mapped_column(Text)
    revisado_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    aprobada_por_sistema: Mapped[bool] = mapped_column(
        Boolean, default=False, server_default="false"
    )
    historica: Mapped[bool] = mapped_column(
        Boolean, default=False, server_default="false", index=True
    )
