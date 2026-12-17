from geoalchemy2 import Geometry
from sqlalchemy import Boolean, Integer, Numeric, Text
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base


class TramoVial(Base):
    """A section of the ABC national road network (reference data, loaded by `make capas`)."""

    __tablename__ = "tramo_vial"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=False)
    ruta: Mapped[int] = mapped_column(Integer, index=True)
    codigo: Mapped[str | None] = mapped_column(Text)
    de: Mapped[str | None] = mapped_column(Text)
    a: Mapped[str | None] = mapped_column(Text)
    departamento: Mapped[str | None] = mapped_column(Text)
    longitud_km: Mapped[float | None] = mapped_column(Numeric(10, 3))
    sentido_confirmado: Mapped[bool] = mapped_column(Boolean, default=False, server_default="false")
    geom = mapped_column(Geometry("MULTILINESTRING", srid=4326, spatial_index=True))
