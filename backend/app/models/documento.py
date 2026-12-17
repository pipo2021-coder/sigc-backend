import uuid

from sqlalchemy import ForeignKey, String, Text, UniqueConstraint
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base, IdMixin, Origen, pg_enum


class Documento(IdMixin, Base):
    __tablename__ = "documento"
    tipo: Mapped[str] = mapped_column(ForeignKey("tipo_documento.codigo"))
    archivo_path: Mapped[str] = mapped_column(Text)
    texto_extraido: Mapped[str | None] = mapped_column(Text)
    sha256: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    # {metodo, paginas, truncado} of the last text extraction
    extraccion: Mapped[dict | None] = mapped_column(JSONB)


class CasoDocumento(IdMixin, Base):
    __tablename__ = "caso_documento"
    __table_args__ = (UniqueConstraint("caso_id", "documento_id"),)
    caso_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("caso.id", ondelete="CASCADE"), index=True
    )
    documento_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("documento.id"), index=True)
    origen: Mapped[Origen] = mapped_column(pg_enum(Origen))
