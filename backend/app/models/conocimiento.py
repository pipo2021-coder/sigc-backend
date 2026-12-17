import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import DateTime, Float, ForeignKey, Integer, Text, UniqueConstraint
from sqlalchemy.dialects.postgresql import ARRAY, JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base, IdMixin, OrigenMixin


class Conocimiento(IdMixin, OrigenMixin, Base):
    """Shared research memory: one card per (tipo, clave), reused across agents and runs."""

    __tablename__ = "conocimiento"
    __table_args__ = (UniqueConstraint("tipo", "clave"),)

    tipo: Mapped[str] = mapped_column(Text)
    nombre: Mapped[str] = mapped_column(Text)
    clave: Mapped[str] = mapped_column(Text, index=True)
    alias: Mapped[list[str]] = mapped_column(ARRAY(Text), default=list)
    resumen: Mapped[str | None] = mapped_column(Text)
    datos: Mapped[dict[str, Any]] = mapped_column(JSONB, default=dict)
    fuentes: Mapped[list[dict[str, Any]]] = mapped_column(JSONB, default=list)
    confianza: Mapped[float | None] = mapped_column(Float)
    pais: Mapped[str | None] = mapped_column(Text)
    departamento: Mapped[str | None] = mapped_column(Text)
    estado: Mapped[str] = mapped_column(Text, default="pendiente")
    intentos: Mapped[int] = mapped_column(Integer, default=0)
    investigado_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    vence_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    campos_corregidos: Mapped[list[str]] = mapped_column(ARRAY(Text), default=list)
    organizacion_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("organizacion.id"))
    persona_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("persona.id"))
