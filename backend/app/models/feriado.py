from datetime import date

from sqlalchemy import Date, String
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base, IdMixin


class Feriado(IdMixin, Base):
    """National holiday: not a working day for deadlines, the escalation ladder and its avisos.
    Seeded for 2026-2027 (migration 0083); the admin adds and removes dates."""

    __tablename__ = "feriado"
    fecha: Mapped[date] = mapped_column(Date, unique=True)
    nombre: Mapped[str] = mapped_column(String(120))
