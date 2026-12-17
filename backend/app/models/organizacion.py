from pgvector.sqlalchemy import Vector
from sqlalchemy import ForeignKey, Text
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Alcance, Base, IdMixin, OrigenMixin, pg_enum


class Organizacion(IdMixin, OrigenMixin, Base):
    __tablename__ = "organizacion"
    nombre_normalizado: Mapped[str] = mapped_column(Text, index=True)
    sigla: Mapped[str | None] = mapped_column(Text)
    alias: Mapped[list[str]] = mapped_column(ARRAY(Text), default=list)
    tipo: Mapped[str | None] = mapped_column(ForeignKey("tipo_organizacion.codigo"))
    alcance: Mapped[Alcance | None] = mapped_column(pg_enum(Alcance))
    municipio_ine: Mapped[str | None] = mapped_column(ForeignKey("municipio.codigo_ine"))
    embedding = mapped_column(Vector(1024), nullable=True)
