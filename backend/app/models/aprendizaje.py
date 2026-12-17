import enum
import uuid
from datetime import datetime

from sqlalchemy import Boolean, DateTime, ForeignKey, String, Text, event, func, inspect
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.core.dates import ahora
from app.models.base import Base, pg_enum


class FuenteEtiqueta(enum.StrEnum):
    codice = "codice"
    desenlace = "desenlace"
    analista = "analista"
    carga = "carga"


class Etiqueta(Base):
    """Ground truth about a proposal: was it right? One per proposal."""

    __tablename__ = "etiqueta"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        primary_key=True,
        default=uuid.uuid4,
        server_default=func.gen_random_uuid(),
    )
    propuesta_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("propuesta.id", ondelete="CASCADE"), unique=True
    )
    fuente: Mapped[FuenteEtiqueta] = mapped_column(pg_enum(FuenteEtiqueta))
    correcta: Mapped[bool] = mapped_column(Boolean)
    detalle: Mapped[dict] = mapped_column(JSONB, default=dict, server_default="{}")
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), default=ahora
    )


@event.listens_for(Etiqueta, "before_update")
def _fecha_del_veredicto(mapper, connection, etiqueta: Etiqueta) -> None:
    """`created_at` is the date of the verdict in force: a label that changes its answer or its
    source (approved, later reverted; an analyst's, later CÓDICE's) is dated again, so the trend
    and "corrected on" read the day it happened. Writing the same verdict keeps the date."""
    a = inspect(etiqueta).attrs
    cambio = a.correcta.history.has_changes() or a.fuente.history.has_changes()
    if cambio and not a.created_at.history.has_changes():  # a date set by hand stands
        etiqueta.created_at = ahora()


class AprobacionAutomatica(Base):
    """Whether an (agent, object type) pair is approved by the system without a human."""

    __tablename__ = "aprobacion_automatica"

    agente: Mapped[str] = mapped_column(String(50), primary_key=True)
    objeto_tipo: Mapped[str] = mapped_column(String(50), primary_key=True)
    activa: Mapped[bool] = mapped_column(Boolean, default=True, server_default="true")
    encendida_por: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("usuario.id"))
    encendida_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    apagada_motivo: Mapped[str | None] = mapped_column(Text)


class MuestraRevision(Base):
    """Auto-approved proposal drawn for human audit."""

    __tablename__ = "muestra_revision"

    propuesta_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("propuesta.id", ondelete="CASCADE"), primary_key=True
    )
    revisada: Mapped[bool] = mapped_column(Boolean, default=False, server_default="false")
    acierto: Mapped[bool | None] = mapped_column(Boolean)
    revisor_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("usuario.id"))
    revisada_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class Configuracion(Base):
    __tablename__ = "configuracion"

    clave: Mapped[str] = mapped_column(String(100), primary_key=True)
    valor: Mapped[str] = mapped_column(Text)
    actualizado_por: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("usuario.id"))
    actualizado_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), default=ahora, onupdate=ahora
    )
