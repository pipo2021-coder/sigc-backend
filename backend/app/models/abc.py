import uuid
from datetime import datetime

from sqlalchemy import BigInteger, DateTime, Float, Text
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base, IdMixin


class ReporteAbc(IdMixin, Base):
    """A 'no transitable por conflictos sociales' report seen on the ABC service."""

    __tablename__ = "reporte_abc"
    id_registro: Mapped[int] = mapped_column(BigInteger, unique=True)
    ruta: Mapped[str | None] = mapped_column(Text)
    seccion: Mapped[str | None] = mapped_column(Text)
    inicio_seccion: Mapped[str | None] = mapped_column(Text)
    fin_seccion: Mapped[str | None] = mapped_column(Text)
    descripcion: Mapped[str | None] = mapped_column(Text)
    lat: Mapped[float] = mapped_column(Float)
    lon: Mapped[float] = mapped_column(Float)
    fecha_registro: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    visto_primero: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    visto_ultimo: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    liberado_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # First fresh run that missed it; liberated only once missing for ABSENCIA_MIN.
    ausente_desde: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    evento_ids: Mapped[list] = mapped_column(JSONB, default=list, server_default="[]")
    propuesta_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True))
