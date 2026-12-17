from datetime import date, datetime
from decimal import Decimal

from pgvector.sqlalchemy import Vector
from sqlalchemy import Date, DateTime, ForeignKey, Integer, Numeric, String, Text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base, IdMixin, OrigenMixin


# Descriptive fields keep PRISMA's own values; services/prisma.py cleans the rest.
class Proyecto(IdMixin, OrigenMixin, Base):
    __tablename__ = "proyecto"
    prisma_id: Mapped[int] = mapped_column(Integer, unique=True)
    sisin: Mapped[str | None] = mapped_column(Text)
    nombre: Mapped[str] = mapped_column(Text)
    objeto: Mapped[str | None] = mapped_column(Text)
    sector: Mapped[str | None] = mapped_column(Text)
    subsector: Mapped[str | None] = mapped_column(Text)
    programa: Mapped[str | None] = mapped_column(Text)
    municipio_ine: Mapped[str | None] = mapped_column(
        ForeignKey("municipio.codigo_ine"), index=True
    )
    departamento: Mapped[str | None] = mapped_column(Text)
    comunidades: Mapped[str | None] = mapped_column(Text)
    avance_fisico: Mapped[Decimal | None] = mapped_column(Numeric(7, 2))
    avance_financiero: Mapped[Decimal | None] = mapped_column(Numeric(7, 2))
    estado: Mapped[str | None] = mapped_column(Text)
    fecha_inicio: Mapped[date | None] = mapped_column(Date)
    fecha_conclusion: Mapped[date | None] = mapped_column(Date)
    inversion_total: Mapped[Decimal | None] = mapped_column(Numeric(16, 2))
    entidad_ejecutora: Mapped[str | None] = mapped_column(Text)
    entidad_financiadora: Mapped[str | None] = mapped_column(Text)
    fecha_actualizacion_prisma: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    viceministerio: Mapped[str | None] = mapped_column(Text)
    beneficiarios: Mapped[int | None] = mapped_column(Integer)
    flags_calidad: Mapped[dict | None] = mapped_column(JSONB)
    hash_registro: Mapped[str | None] = mapped_column(String(64))
    embedding = mapped_column(Vector(1024), nullable=True)
