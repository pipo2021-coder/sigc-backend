import enum
import uuid
from datetime import datetime

from sqlalchemy import DateTime, Index, String, UniqueConstraint
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base, IdMixin, pg_enum


class TipoAlerta(enum.StrEnum):
    por_vencer = "por_vencer"
    vencido = "vencido"
    asignado = "asignado"
    devuelto = "devuelto"
    respondido = "respondido"
    observado = "observado"
    cerrar_codice = "cerrar_codice"
    incumplido = "incumplido"
    propuesta_nueva = "propuesta_nueva"
    inversion_trabada = "inversion_trabada"
    alerta_conflicto = "alerta_conflicto"
    escalamiento = "escalamiento"
    bloqueo_abc = "bloqueo_abc"
    aprobacion_apagada = "aprobacion_apagada"
    sin_whatsapp = "sin_whatsapp"
    integracion_caida = "integracion_caida"
    riesgo_alto = "riesgo_alto"
    falta_documento = "falta_documento"
    resumen_diario = "resumen_diario"
    presupuesto_ia = "presupuesto_ia"
    hr_mal_ruteada = "hr_mal_ruteada"
    borrador_revisado = "borrador_revisado"
    bloqueo_anunciado = "bloqueo_anunciado"
    bloqueo_diario = "bloqueo_diario"
    bloqueo_levantado = "bloqueo_levantado"
    bloqueo_reanudado = "bloqueo_reanudado"
    bloqueo_sin_novedad = "bloqueo_sin_novedad"
    proyecto_en_riesgo = "proyecto_en_riesgo"
    evento_medios = "evento_medios"
    reporte_urgente = "reporte_urgente"
    decision_autoridad = "decision_autoridad"


class NivelAlerta(enum.StrEnum):
    info = "info"
    advertencia = "advertencia"
    critica = "critica"


class Alerta(IdMixin, Base):
    __tablename__ = "alerta"
    __table_args__ = (
        # One alert per deadline and type, even when two agent runs overlap.
        UniqueConstraint("objeto_id", "tipo", name="uq_alerta_objeto_tipo"),
        # Serves the inbox and the bell: destinatarios @> [{"usuario_id": ...}].
        Index(
            "ix_alerta_destinatarios",
            "destinatarios",
            postgresql_using="gin",
            postgresql_ops={"destinatarios": "jsonb_path_ops"},
        ),
    )
    tipo: Mapped[TipoAlerta] = mapped_column(pg_enum(TipoAlerta))
    nivel: Mapped[NivelAlerta] = mapped_column(pg_enum(NivelAlerta))
    objeto_tipo: Mapped[str] = mapped_column(String(50))
    objeto_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), index=True)
    destinatarios: Mapped[list] = mapped_column(JSONB, default=list)
    enviada_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    leida_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # Who has read it: reading is per recipient, so one user cannot clear it for the others.
    leida_por: Mapped[list] = mapped_column(JSONB, default=list, server_default="[]")
