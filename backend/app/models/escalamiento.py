import enum
import uuid
from datetime import datetime

from sqlalchemy import Boolean, DateTime, ForeignKey, Index, Integer, String, Text, text
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base, IdMixin, pg_enum


class MotivoEscalamiento(enum.StrEnum):
    plazo_vencido = "plazo_vencido"
    respuesta_incompleta = "respuesta_incompleta"
    compromiso_sin_confirmar = "compromiso_sin_confirmar"
    evento_medios = "evento_medios"
    compromiso_incumplido = "compromiso_incumplido"


class EstadoAviso(enum.StrEnum):
    pendiente = "pendiente"
    enviado = "enviado"
    error = "error"


class Escalamiento(IdMixin, Base):
    __tablename__ = "escalamiento"
    __table_args__ = (
        # One open escalation per object and reason, even when two runs overlap.
        Index(
            "uq_escalamiento_abierto",
            "objeto_id",
            "motivo",
            unique=True,
            postgresql_where=text("resuelto_at IS NULL"),
        ),
    )
    caso_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("caso.id", ondelete="CASCADE"), index=True
    )
    objeto_tipo: Mapped[str] = mapped_column(String(50))  # demanda|compromiso|respuesta|evento
    objeto_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True))
    motivo: Mapped[MotivoEscalamiento] = mapped_column(pg_enum(MotivoEscalamiento))
    escalon: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    cargo_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("cargo.id"))
    # Entity under tuición whose liaisons got the first aviso (cargo_id is empty until it climbs).
    entidad_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("entidad.id"))
    iniciado_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    ultimo_aviso_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    atendido_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    atendido_por: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("usuario.id"))
    resuelto_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # When it reached the top of the ladder (gabinete) and stayed there; daily reminders follow.
    tope_desde: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    ultimo_recordatorio_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # Ids of the cargos already notified.
    avisados: Mapped[list] = mapped_column(JSONB, default=list, server_default="[]")


class Aviso(IdMixin, Base):
    __tablename__ = "aviso"
    escalamiento_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("escalamiento.id", ondelete="SET NULL"), index=True
    )
    caso_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("caso.id", ondelete="CASCADE"), index=True
    )
    cargo_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("cargo.id"))
    usuario_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("usuario.id"))
    canal: Mapped[str] = mapped_column(String(20))  # whatsapp|email
    destino: Mapped[str] = mapped_column(Text)
    asunto: Mapped[str | None] = mapped_column(Text)
    texto: Mapped[str] = mapped_column(Text)
    estado: Mapped[EstadoAviso] = mapped_column(pg_enum(EstadoAviso), default=EstadoAviso.pendiente)
    intentos: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    error: Mapped[str | None] = mapped_column(Text)
    enviado_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # Tells a cargo (or an entity liaison) that the ladder reached its rung: the climb waits for it.
    llegada: Mapped[bool] = mapped_column(Boolean, default=False, server_default="false")
    # Not sent before this moment: office hours (composed at night or on a holiday) and the
    # growing wait between failed attempts.
    no_antes: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
