from geoalchemy2 import Geometry
from sqlalchemy import Integer, Text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base


class Servicio(Base):
    """A school or health centre from the public layers (reference data, `capas --servicios`)."""

    __tablename__ = "servicio"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    tipo: Mapped[str] = mapped_column(Text, index=True)  # salud | educacion
    nombre: Mapped[str | None] = mapped_column(Text)
    municipio: Mapped[str | None] = mapped_column(Text)  # name as the layer gives it, not INE
    ambito: Mapped[str | None] = mapped_column(Text)  # rural | urbano
    detalle: Mapped[dict] = mapped_column(JSONB, default=dict, server_default="{}")
    geom = mapped_column(Geometry("POINT", srid=4326, spatial_index=False), nullable=False)
