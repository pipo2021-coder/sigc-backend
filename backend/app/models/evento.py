import enum
import uuid
from datetime import date, datetime
from decimal import Decimal

from geoalchemy2 import Geometry
from sqlalchemy import (
    BigInteger,
    Boolean,
    Date,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    Numeric,
    Text,
    event,
    select,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base, IdMixin, OrigenMixin, pg_enum


class EstadoEvento(enum.StrEnum):
    anunciado = "anunciado"
    activo = "activo"
    intermitente = "intermitente"
    levantado = "levantado"


class TipoDialogo(enum.StrEnum):
    contacto = "contacto"
    reunion = "reunion"
    mesa_instalada = "mesa_instalada"
    cuarto_intermedio = "cuarto_intermedio"
    mesa_rota = "mesa_rota"


class Evento(IdMixin, OrigenMixin, Base):
    __tablename__ = "evento"
    caso_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("caso.id"), index=True)
    tipo_evento_id: Mapped[str] = mapped_column(ForeignKey("tipo_evento.codigo"))
    estado: Mapped[EstadoEvento] = mapped_column(pg_enum(EstadoEvento))
    inicio: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    fin: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    municipio_ine: Mapped[str | None] = mapped_column(ForeignKey("municipio.codigo_ine"))
    ruta: Mapped[str | None] = mapped_column(Text)
    progresiva_km: Mapped[Decimal | None] = mapped_column(Numeric(8, 3))
    geom = mapped_column(Geometry("POINT", srid=4326), nullable=True)
    fuentes: Mapped[list | None] = mapped_column(JSONB)
    # First time an ABC transitabilidad report confirmed this blockade (never moved after).
    confirmado_abc_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # Owner (rule 8): the case's institution when it has a case, else whoever registered it.
    institucion_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("entidad.id"), index=True)
    # Snapshot of the road section (no FK: the loader deletes and reloads every section).
    tramo_id: Mapped[int | None] = mapped_column(Integer)
    tramo_texto: Mapped[str | None] = mapped_column(Text)
    km_tramo: Mapped[Decimal | None] = mapped_column(Numeric(8, 3))
    sentido_confirmado: Mapped[bool | None] = mapped_column(Boolean)
    fuera_de_red: Mapped[bool] = mapped_column(Boolean, default=False, server_default="false")
    fusionado_en_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("evento.id"))
    ultimo_aviso_diario: Mapped[date | None] = mapped_column(Date)
    # Last news of the blockade (a source, a state change, a person saying it is still on) and
    # the day the system last asked "is it still on?" (B3-36). Null news: `created_at` counts.
    novedad_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    sigue_preguntado: Mapped[date | None] = mapped_column(Date)
    personas_estimadas: Mapped[int | None] = mapped_column(Integer)


@event.listens_for(Evento, "before_insert")
def _institucion_del_caso(_mapper, conn, e: Evento) -> None:
    # An event of a case belongs to the case's institution, whoever builds the row.
    if e.institucion_id is None and e.caso_id is not None:
        from app.models.caso import Caso

        e.institucion_id = conn.scalar(
            select(Caso.institucion_propietaria_id).where(Caso.id == e.caso_id)
        )


class Seguimiento(IdMixin, OrigenMixin, Base):
    __tablename__ = "seguimiento"
    __table_args__ = (  # a CÓDICE document or route step is registered once per case
        Index(
            "uq_seguimiento_codice_documento",
            "caso_id", "codice_fuente", "codice_documento_id",
            unique=True, postgresql_where=text("codice_documento_id IS NOT NULL"),
        ),
        Index(
            "uq_seguimiento_codice_paso",
            "caso_id", "codice_fuente", "codice_paso_id",
            unique=True, postgresql_where=text("codice_paso_id IS NOT NULL"),
        ),
    )  # fmt: skip
    caso_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("caso.id", ondelete="CASCADE"), index=True
    )
    fecha: Mapped[date | None] = mapped_column(Date)
    situacion: Mapped[str | None] = mapped_column(Text)
    fase: Mapped[str | None] = mapped_column(ForeignKey("fase.codigo"))
    tendencia: Mapped[str | None] = mapped_column(ForeignKey("tendencia.codigo"))
    medida_presion_id: Mapped[str | None] = mapped_column(ForeignKey("medida_presion.codigo"))
    fuente: Mapped[str | None] = mapped_column(Text)  # never the source's contact data
    fecha_dudosa: Mapped[bool] = mapped_column(Boolean, default=False)
    autor_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("usuario.id"))
    fuente_tipo: Mapped[str | None] = mapped_column(ForeignKey("fuente_seguimiento.codigo"))
    reactiva: Mapped[bool] = mapped_column(Boolean, default=False, server_default="false")
    evento_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("evento.id"))
    # CÓDICE route advances (origen codice): where they come from, and the uploaded document
    codice_fuente: Mapped[str | None] = mapped_column(Text)
    codice_nur: Mapped[str | None] = mapped_column(Text)
    codice_documento_id: Mapped[int | None] = mapped_column(BigInteger)
    codice_paso_id: Mapped[int | None] = mapped_column(BigInteger)
    codice_cite: Mapped[str | None] = mapped_column(Text)
    documento_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("documento.id", ondelete="SET NULL")
    )
    # The CÓDICE unit that issued the document or acted on the route step, if mapped
    entidad_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("entidad.id"))
    # The Evaluador's reading of that document, once the analyst approved it (never answers)
    evaluacion: Mapped[dict | None] = mapped_column(JSONB)
    # Kind of dialogue step this follow-up records (null when it is not a dialogue step)
    tipo_dialogo: Mapped[TipoDialogo | None] = mapped_column(pg_enum(TipoDialogo))
