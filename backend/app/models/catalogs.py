from geoalchemy2 import Geometry
from sqlalchemy import Boolean, SmallInteger, String, Text
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base


class Municipio(Base):
    __tablename__ = "municipio"
    codigo_ine: Mapped[str] = mapped_column(String(6), primary_key=True)
    nombre: Mapped[str] = mapped_column(Text)
    departamento: Mapped[str] = mapped_column(Text, index=True)
    geom = mapped_column(Geometry("MULTIPOLYGON", srid=4326), nullable=True)


class _Catalogo:
    codigo: Mapped[str] = mapped_column(String(50), primary_key=True)
    nombre: Mapped[str] = mapped_column(Text)
    orden: Mapped[int | None] = mapped_column(SmallInteger)


class Sector(_Catalogo, Base):
    __tablename__ = "sector"


class TipoEvento(_Catalogo, Base):
    __tablename__ = "tipo_evento"
    escala: Mapped[bool] = mapped_column(Boolean, default=False, server_default="false")


class MedidaPresion(_Catalogo, Base):
    __tablename__ = "medida_presion"


class Fase(_Catalogo, Base):
    __tablename__ = "fase"


class Tendencia(_Catalogo, Base):
    __tablename__ = "tendencia"


class EstadoCaso(_Catalogo, Base):
    __tablename__ = "estado_caso"


class TipoOrganizacion(_Catalogo, Base):
    __tablename__ = "tipo_organizacion"


class TipoDocumento(_Catalogo, Base):
    __tablename__ = "tipo_documento"


class MotivoDevolucion(_Catalogo, Base):
    __tablename__ = "motivo_devolucion"


class FuenteSeguimiento(_Catalogo, Base):
    __tablename__ = "fuente_seguimiento"


class MotivoIncumplimiento(_Catalogo, Base):
    __tablename__ = "motivo_incumplimiento"


class EvaluacionRespuesta(_Catalogo, Base):
    __tablename__ = "evaluacion_respuesta"


class Ministerio(_Catalogo, Base):
    """Other ministries and levels of the State a demand can belong to (D.S. 5675)."""

    __tablename__ = "ministerio"
