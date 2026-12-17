import enum
import uuid
from datetime import datetime

from sqlalchemy import (
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    SmallInteger,
    String,
    Text,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.core.dates import ahora
from app.models.base import Base, IdMixin, pg_enum


class EstadoSync(enum.StrEnum):
    pendiente = "pendiente"
    enviado = "enviado"
    error = "error"
    # Snapshot of a migrated SIMAT case as it arrived: the diff baseline, never sent (the
    # sender only takes `pendiente`).
    base = "base"


class SyncSimat(IdMixin, Base):
    __tablename__ = "sync_simat"
    objeto_tipo: Mapped[str] = mapped_column(String(50))
    objeto_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), index=True)
    operacion: Mapped[str] = mapped_column(String(20))
    payload: Mapped[dict] = mapped_column(JSONB)
    estado: Mapped[EstadoSync] = mapped_column(
        pg_enum(EstadoSync), default=EstadoSync.pendiente, index=True
    )
    intentos: Mapped[int] = mapped_column(SmallInteger, default=0)
    ultima_respuesta: Mapped[dict | None] = mapped_column(JSONB)
    simat_id: Mapped[int | None] = mapped_column(Integer)


class SimatVinculo(IdMixin, Base):
    """Which SIMAT row a SIGC object became (or came from)."""

    __tablename__ = "simat_vinculo"
    __table_args__ = (
        CheckConstraint("origen IN ('simat', 'sigc')", name="origen"),
        Index("ix_simat_vinculo_identificador", "identificador"),
        Index(
            "uq_simat_vinculo_tabla",
            "tabla",
            "objeto_tipo",
            "objeto_id",
            "simat_tipo",
            unique=True,
            postgresql_nulls_not_distinct=True,
        ),
        Index(
            "uq_simat_vinculo_tabla_simat_id",
            "tabla",
            "simat_id",
            unique=True,
            postgresql_where=text("simat_id IS NOT NULL"),
        ),
    )
    caso_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("caso.id", ondelete="CASCADE"), index=True
    )
    # caso | demanda | respuesta | acuerdo | compromiso | seguimiento
    objeto_tipo: Mapped[str] = mapped_column(String(20))
    objeto_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True))
    tabla: Mapped[str] = mapped_column(String(30))  # one of escritura.TABLAS_SIMAT
    simat_tipo: Mapped[str | None] = mapped_column(
        String(20)
    )  # principal: DEMANDA/ACUERDO/CONFLICTO
    simat_id: Mapped[int | None] = mapped_column(Integer)
    identificador: Mapped[str | None] = mapped_column(String(50))  # reserved identificadorcda
    origen: Mapped[str] = mapped_column(String(10))  # simat = migrated, sigc = written by SIGC


class SyncSimatEnvio(IdMixin, Base):
    """One send attempt of a `sync_simat` row."""

    __tablename__ = "sync_simat_envio"
    __table_args__ = (
        CheckConstraint("resultado IN ('ok', 'reintento', 'error')", name="resultado"),
    )
    sync_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("sync_simat.id", ondelete="CASCADE"), index=True
    )
    fecha: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), default=ahora
    )
    operacion: Mapped[str] = mapped_column(String(20))
    resultado: Mapped[str] = mapped_column(String(10))
    detalle: Mapped[dict | None] = mapped_column(JSONB)


class SimatDiferencia(IdMixin, Base):
    """One SIGC <-> SIMAT difference found by the daily reconciliation (replaced on every run)."""

    __tablename__ = "simat_diferencia"
    __table_args__ = (
        CheckConstraint(
            "tipo IN ('falta_en_simat', 'campo_distinto', 'pendiente_de_envio')", name="tipo"
        ),
    )
    caso_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("caso.id", ondelete="CASCADE"), index=True
    )
    tabla: Mapped[str] = mapped_column(String(30))
    simat_id: Mapped[int | None] = mapped_column(Integer)  # null for pendiente_de_envio
    tipo: Mapped[str] = mapped_column(String(20))
    columna: Mapped[str | None] = mapped_column(String(50))
    valor_sigc: Mapped[str | None] = mapped_column(Text)
    valor_simat: Mapped[str | None] = mapped_column(Text)
    detectado_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), default=ahora
    )
