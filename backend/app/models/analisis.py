import uuid
from datetime import date, datetime

from sqlalchemy import Date, DateTime, ForeignKey, Index, Integer, String, func
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.core.dates import ahora
from app.models.base import Base


class AnalisisParecidos(Base):
    """Similar-case analysis of a case; huella detects when it must be recomputed."""

    __tablename__ = "analisis_parecidos"

    caso_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("caso.id", ondelete="CASCADE"), primary_key=True
    )
    huella: Mapped[str] = mapped_column(String(64))
    casos: Mapped[list] = mapped_column(JSONB)
    lecciones: Mapped[dict | None] = mapped_column(JSONB)
    version_prompt: Mapped[str | None] = mapped_column(String(20))
    actualizado_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), default=ahora, onupdate=ahora
    )


class RecomendacionCaso(Base):
    """Cache of the recommender agent's output per case (not a business table; rule 1 exception)."""

    __tablename__ = "recomendacion_caso"

    caso_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("caso.id", ondelete="CASCADE"), primary_key=True
    )
    huella: Mapped[str] = mapped_column(String(64))
    version_prompt: Mapped[str | None] = mapped_column(String(20))
    contenido: Mapped[dict | None] = mapped_column(JSONB)
    valoraciones: Mapped[list] = mapped_column(JSONB, default=list, server_default="[]")
    decision_confirmada_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    decision_confirmada_por: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("usuario.id", ondelete="SET NULL")
    )
    # no onupdate: only the agent bumps it (agent._aplicar), not ratings or confirmations
    actualizado_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), default=ahora
    )


class AnalisisProyectos(Base):
    """Cache of the political reading of nearby PRISMA projects (not a business table)."""

    __tablename__ = "analisis_proyectos"

    caso_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("caso.id", ondelete="CASCADE"), primary_key=True
    )
    huella: Mapped[str] = mapped_column(String(64))
    lectura: Mapped[dict | None] = mapped_column(JSONB)
    foto: Mapped[dict] = mapped_column(JSONB, default=dict, server_default="{}")
    version_prompt: Mapped[str | None] = mapped_column(String(20))
    actualizado_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), default=ahora, onupdate=ahora
    )


class SemaforoMunicipio(Base):
    """Daily municipal traffic light, per owning institution (rule 8)."""

    __tablename__ = "semaforo_municipio"
    __table_args__ = (Index("ix_semaforo_municipio_fecha", "fecha"),)

    fecha: Mapped[date] = mapped_column(Date, primary_key=True)
    institucion_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("entidad.id"), primary_key=True
    )
    codigo_ine: Mapped[str] = mapped_column(
        String(6), ForeignKey("municipio.codigo_ine"), primary_key=True
    )
    nivel: Mapped[str] = mapped_column(String(20))
    casos: Mapped[int] = mapped_column(Integer)


class CifraDiaria(Base):
    """Morning photo of the dashboard figures per owning institution (rule 8): pending and
    overdue by viceministerio, escalations, blockades. Feeds day-on-day change and growth."""

    __tablename__ = "cifra_diaria"

    fecha: Mapped[date] = mapped_column(Date, primary_key=True)
    institucion_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("entidad.id"), primary_key=True
    )
    cifras: Mapped[dict] = mapped_column(JSONB)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), default=ahora
    )
