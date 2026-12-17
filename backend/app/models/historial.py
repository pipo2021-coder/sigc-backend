import uuid
from datetime import date, datetime

from sqlalchemy import ARRAY, Date, DateTime, Float, ForeignKey, Integer, Text, func
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.core.dates import ahora
from app.models.base import Base


class RiesgoHistorial(Base):
    """Daily snapshot of a case's effective risk (one row per case and day)."""

    __tablename__ = "riesgo_historial"

    caso_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("caso.id", ondelete="CASCADE"), primary_key=True
    )
    fecha: Mapped[date] = mapped_column(Date, primary_key=True, index=True)
    riesgo: Mapped[float] = mapped_column(Float)


class Palanca(Base):
    """A stalled PRISMA project near a case, refreshed by the daily investment alert job."""

    __tablename__ = "palanca"

    caso_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("caso.id", ondelete="CASCADE"), primary_key=True
    )
    proyecto_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("proyecto.id", ondelete="CASCADE"),
        primary_key=True,
        index=True,
    )
    distancia_km: Mapped[float] = mapped_column(Float)
    trabas: Mapped[list[str]] = mapped_column(ARRAY(Text))
    demanda_numero: Mapped[int | None] = mapped_column(Integer)
    similitud: Mapped[float | None] = mapped_column(Float)
    actualizado_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), default=ahora
    )
