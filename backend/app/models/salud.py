from datetime import datetime

from sqlalchemy import BigInteger, Boolean, DateTime, Index, Integer, Text
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base


class ConsultaIntegracion(Base):
    """One row per call to an external system (telemetry: written with Core inserts, so it never
    reaches `auditoria`, like `sala`). Summarised by services/salud."""

    __tablename__ = "consulta_integracion"
    __table_args__ = (Index("ix_consulta_integracion_sistema_at", "sistema", "at"),)
    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    sistema: Mapped[str] = mapped_column(Text)
    at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    ok: Mapped[bool] = mapped_column(Boolean)
    latencia_ms: Mapped[int] = mapped_column(Integer)
    error: Mapped[str | None] = mapped_column(Text)
