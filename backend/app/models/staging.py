from datetime import datetime

from sqlalchemy import DateTime, String, Text, UniqueConstraint
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, declared_attr, mapped_column

from app.models.base import Base, IdMixin


class _Staging(IdMixin):
    """Raw source record, loaded untouched for the migration: one row per source id."""

    archivo: Mapped[str] = mapped_column(Text)
    id_fuente: Mapped[str | None] = mapped_column(Text, index=True)
    payload: Mapped[dict] = mapped_column(JSONB)
    hash_registro: Mapped[str] = mapped_column(String(64))  # sha256 of payload, to spot edits

    @declared_attr.directive
    def __table_args__(cls):
        return (UniqueConstraint("archivo", "id_fuente"),)


class _StagingSimat(_Staging):
    # B5-17: when a whole read of the SIMAT stopped returning the row (deleted there). The row
    # stays for the history, marked; the mark goes away if the row comes back.
    ausente_desde: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class StagingSimatCaso(_StagingSimat, Base):
    __tablename__ = "staging_simat_caso"


class StagingSimatPunto(_StagingSimat, Base):
    __tablename__ = "staging_simat_punto"


class StagingSimatSeguimiento(_StagingSimat, Base):
    __tablename__ = "staging_simat_seguimiento"


class StagingSimatPuntoSeguimiento(_StagingSimat, Base):
    __tablename__ = "staging_simat_punto_seguimiento"


class StagingPrismaProyecto(_Staging, Base):
    __tablename__ = "staging_prisma_proyecto"


class StagingCodiceDocumento(_Staging, Base):
    __tablename__ = "staging_codice_documento"

    # Detector verdict for this document; reset to NULL when the source edits it.
    evaluacion: Mapped[dict | None] = mapped_column(JSONB)
