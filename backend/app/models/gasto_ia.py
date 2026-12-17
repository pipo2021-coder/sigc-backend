from datetime import date

from sqlalchemy import Date, Float, Integer, String
from sqlalchemy.orm import Mapped, mapped_column

from app.core.dates import hoy_la_paz
from app.models.base import Base, IdMixin


class GastoIA(IdMixin, Base):
    """One LLM call and what it cost, to meter the monthly AI budget."""

    __tablename__ = "gasto_ia"
    agente: Mapped[str] = mapped_column(String(50))
    modelo: Mapped[str] = mapped_column(String(100))
    entrada: Mapped[int] = mapped_column(Integer)
    salida: Mapped[int] = mapped_column(Integer)
    busquedas: Mapped[int] = mapped_column(Integer)
    # Subsets of `entrada` (LiteLLM's prompt_tokens counts them), priced apart.
    cache_escritura: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    cache_lectura: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    costo_usd: Mapped[float] = mapped_column(Float)
    # La Paz calendar day: the month that counts against the budget.
    fecha: Mapped[date] = mapped_column(Date, default=hoy_la_paz, index=True)
