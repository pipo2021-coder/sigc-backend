import enum
import logging
import uuid
from datetime import date, datetime

from pgvector.sqlalchemy import Vector
from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    Date,
    DateTime,
    Float,
    ForeignKey,
    Index,
    Integer,
    Text,
    event,
    inspect,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, Session, mapped_column, object_session

from app.models.base import Base, IdMixin, OrigenMixin, pg_enum


# "vencido" is not a state: the deadlines agent derives it from plazo / fecha_limite.
class EstadoDemanda(enum.StrEnum):
    pendiente = "pendiente"
    en_atencion = "en_atencion"
    atendida = "atendida"
    cumplida = "cumplida"
    incumplida = "incumplida"
    rechazada = "rechazada"


class EstadoCompromiso(enum.StrEnum):
    pendiente = "pendiente"
    en_cumplimiento = "en_cumplimiento"
    cumplido = "cumplido"
    incumplido = "incumplido"


class Demanda(IdMixin, OrigenMixin, Base):
    __tablename__ = "demanda"
    caso_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("caso.id", ondelete="CASCADE"), index=True
    )
    numero: Mapped[int] = mapped_column(Integer)
    texto: Mapped[str] = mapped_column(Text)
    sector_id: Mapped[str | None] = mapped_column(ForeignKey("sector.codigo"))
    entidad_responsable_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("entidad.id"), index=True
    )
    base_legal: Mapped[str | None] = mapped_column(Text)
    plazo: Mapped[date | None] = mapped_column(Date, index=True)
    plazo_interno: Mapped[date | None] = mapped_column(Date)
    asignado_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # Who assigned it: derivacion | competencia | analista (an analyst's choice is final).
    asignacion_origen: Mapped[str | None] = mapped_column(Text)
    asignacion_confianza: Mapped[float | None] = mapped_column(Float)
    devuelto_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    devuelto_motivo: Mapped[str | None] = mapped_column(Text)
    estado: Mapped[EstadoDemanda] = mapped_column(
        pg_enum(EstadoDemanda), default=EstadoDemanda.pendiente
    )
    fecha_atencion: Mapped[date | None] = mapped_column(Date)
    simat_punto_id: Mapped[int | None] = mapped_column(unique=True)
    embedding = mapped_column(Vector(1024), nullable=True)
    cargo_competente_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("cargo.id"))
    fuera_de_competencia: Mapped[bool] = mapped_column(
        Boolean, default=False, server_default="false"
    )
    ministerio_competente: Mapped[str | None] = mapped_column(ForeignKey("ministerio.codigo"))
    # Why it goes to its destination, and the `conocimiento` card ids it relied on (Detector).
    por_que: Mapped[str | None] = mapped_column(Text)
    citas: Mapped[list[str] | None] = mapped_column(JSONB)


# Demands whose text was created/edited are embedded by a Celery task, queued only after the commit.
def _marcar(_mapper, _conn, d: Demanda) -> None:
    object_session(d).info.setdefault("embeber", set()).add(d.id)


event.listen(Demanda, "after_insert", _marcar)
event.listen(
    Demanda,
    "after_update",
    lambda m, c, d: inspect(d).attrs.texto.history.has_changes() and _marcar(m, c, d),
)


@event.listens_for(Session, "after_commit")
def _encolar_embeddings(session: Session) -> None:
    ids = session.info.pop("embeber", None)
    if ids:
        try:
            from app.workers.prisma_tasks import embeber_demanda

            for i in ids:
                embeber_demanda.delay(str(i))
        except Exception:  # queue down must not fail the request; `make embeber` backfills
            logging.getLogger(__name__).warning("no se pudo encolar embeddings", exc_info=True)


@event.listens_for(Session, "after_soft_rollback")
def _olvidar_embeddings(session: Session, previous) -> None:
    if previous.parent is None:  # a SAVEPOINT rollback keeps the outer transaction's ids
        session.info.pop("embeber", None)


class Acuerdo(IdMixin, OrigenMixin, Base):
    __tablename__ = "acuerdo"
    caso_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("caso.id", ondelete="CASCADE"), index=True
    )
    fecha_firma: Mapped[date | None] = mapped_column(Date)
    lugar: Mapped[str | None] = mapped_column(Text)
    documento_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("documento.id"))
    es_cumplimiento: Mapped[bool] = mapped_column(Boolean, default=False, server_default="false")


class Compromiso(IdMixin, OrigenMixin, Base):
    __tablename__ = "compromiso"
    acuerdo_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("acuerdo.id", ondelete="CASCADE"), index=True
    )
    demanda_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("demanda.id"))
    texto: Mapped[str] = mapped_column(Text)
    entidad_responsable_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("entidad.id"), index=True
    )
    fecha_limite: Mapped[date | None] = mapped_column(Date, index=True)
    plazo_interno: Mapped[date | None] = mapped_column(Date)
    asignado_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    devuelto_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    devuelto_motivo: Mapped[str | None] = mapped_column(Text)
    estado: Mapped[EstadoCompromiso] = mapped_column(
        pg_enum(EstadoCompromiso), default=EstadoCompromiso.pendiente
    )
    evidencia_documento_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("documento.id"))
    # The unit the acta names for it (Detector derivation or the analyst's), as on a demand.
    cargo_competente_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("cargo.id"))
    # Set when the entity was asked to confirm on the deadline day (escalation spec §6).
    confirmacion_pedida_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class Respuesta(IdMixin, OrigenMixin, Base):
    __tablename__ = "respuesta"
    __table_args__ = (
        CheckConstraint(
            "(demanda_id IS NULL) <> (compromiso_id IS NULL)", name="demanda_o_compromiso"
        ),
        # One response per CÓDICE document and item, so re-syncing never duplicates it.
        Index(
            "uq_respuesta_codice_demanda",
            "codice_fuente",
            "codice_documento_id",
            "demanda_id",
            unique=True,
            postgresql_where=text("demanda_id IS NOT NULL"),
        ),
        Index(
            "uq_respuesta_codice_compromiso",
            "codice_fuente",
            "codice_documento_id",
            "compromiso_id",
            unique=True,
            postgresql_where=text("compromiso_id IS NOT NULL"),
        ),
    )
    demanda_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("demanda.id"), index=True)
    compromiso_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("compromiso.id"), index=True)
    entidad_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("entidad.id"))
    fecha: Mapped[date | None] = mapped_column(Date)
    documento_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("documento.id"))
    cite: Mapped[str | None] = mapped_column(Text)
    evaluacion: Mapped[dict | None] = mapped_column(JSONB)
    codice_fuente: Mapped[str | None] = mapped_column(Text)
    codice_documento_id: Mapped[int | None] = mapped_column(BigInteger)
    codice_nur: Mapped[str | None] = mapped_column(Text)
