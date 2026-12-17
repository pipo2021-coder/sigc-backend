import enum
import uuid
from datetime import datetime

from sqlalchemy import Boolean, DateTime, ForeignKey, Integer, String, Text
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base, IdMixin, pg_enum


class EstadoNoticia(enum.StrEnum):
    nueva = "nueva"
    descartada_filtro = "descartada_filtro"
    detectada = "detectada"
    sin_conflicto = "sin_conflicto"
    error_extraccion = "error_extraccion"
    error_ia = "error_ia"
    otro_ministerio = "otro_ministerio"  # a real conflict, but another ministry's business
    # Waited for the detector longer than `medios_vida_cola_horas`: never read by the model, no
    # longer news. «Reprocesar» sends it anyway (B3-54).
    vencida = "vencida"


class FuenteMedio(IdMixin, Base):
    """A news site the monitor reads (catalog in data/catalogs/fuentes_medios.csv)."""

    __tablename__ = "fuente_medio"
    nombre: Mapped[str] = mapped_column(String(100), unique=True)
    url_base: Mapped[str] = mapped_column(Text)
    # sitemap-news | rss | wp-json | html
    estrategia: Mapped[str] = mapped_column(String(20))
    url_listado: Mapped[str] = mapped_column(Text)
    # Regex over the URL path: marks article links on html sources whose URLs carry no date.
    patron_enlace: Mapped[str | None] = mapped_column(Text)
    departamento: Mapped[str | None] = mapped_column(String(50))
    activa: Mapped[bool] = mapped_column(Boolean, default=True, server_default="true")
    ultimo_error: Mapped[str | None] = mapped_column(Text)
    # Last successful read (even with no new notes) and how many notes it stored.
    ultima_lectura: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    notas_ultima_lectura: Mapped[int | None] = mapped_column(Integer)
    # B3-47: failed reads in a row, since when, and when the reader tries again (it backs off).
    fallos_seguidos: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    error_desde: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    reintentar_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class Noticia(IdMixin, Base):
    __tablename__ = "noticia"
    fuente_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("fuente_medio.id"), index=True
    )
    url: Mapped[str] = mapped_column(Text, unique=True)
    titulo: Mapped[str | None] = mapped_column(Text)
    cuerpo: Mapped[str | None] = mapped_column(Text)
    publicada_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    estado: Mapped[EstadoNoticia] = mapped_column(
        pg_enum(EstadoNoticia), default=EstadoNoticia.nueva, index=True
    )
    # Proposal the detector raised for this note; no FK (proposals can be purged).
    evento_propuesta_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True))
    # Set with `otro_ministerio`: whose business it is (catalog code), when the model knew.
    ministerio_competente: Mapped[str | None] = mapped_column(ForeignKey("ministerio.codigo"))
    imagen_url: Mapped[str | None] = mapped_column(Text)
    # Cheap-model triage verdict: True = looks like a conflict, False = no, None = not triaged.
    triaje_conflicto: Mapped[bool | None] = mapped_column(Boolean)
    # Since when it waits for the detector; None = since it was read (`created_at`). «Reprocesar»
    # and a manual ingest restart it (B3-48).
    en_cola_desde: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
