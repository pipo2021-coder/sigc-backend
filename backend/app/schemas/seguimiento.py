import uuid
from datetime import date, datetime
from decimal import Decimal
from typing import Literal

from pydantic import BaseModel, Field, field_validator, model_validator

from app.core.dates import LA_PAZ
from app.models.evento import EstadoEvento, TipoDialogo


def _aware(v: datetime | None) -> datetime | None:
    # Naive timestamps are La Paz local time, so comparisons never mix naive and aware.
    return v.replace(tzinfo=LA_PAZ) if v is not None and v.tzinfo is None else v


class SeguimientoIn(BaseModel):
    fecha: date
    situacion: str = Field(max_length=5000)
    fuente_tipo: str
    fase: str | None = None
    tendencia: str | None = None
    medida_presion: str | None = None
    tipo_dialogo: TipoDialogo | None = None

    @field_validator("situacion")
    @classmethod
    def _no_vacia(cls, v: str) -> str:
        v = v.strip()
        if not v:
            raise ValueError("La situación no puede estar vacía.")
        return v


def _par(lat, lon) -> None:
    if (lat is None) != (lon is None):
        raise ValueError("Indique latitud y longitud juntas.")


class EventoIn(BaseModel):
    tipo_evento: str
    estado: EstadoEvento
    inicio: datetime | None = None
    fin: datetime | None = None
    municipio_ine: str | None = None
    ruta: str | None = Field(default=None, max_length=500)
    progresiva_km: Decimal | None = Field(default=None, ge=0, lt=100000)
    lat: float | None = Field(default=None, ge=-90, le=90)
    lon: float | None = Field(default=None, ge=-180, le=180)
    fuente: str | None = Field(default=None, max_length=500)
    personas_estimadas: int | None = Field(default=None, ge=1)

    _tz = field_validator("inicio", "fin")(_aware)

    @model_validator(mode="after")
    def _fechas(self):
        _par(self.lat, self.lon)
        if self.inicio and self.fin and self.fin < self.inicio:
            raise ValueError("El fin no puede ser anterior al inicio.")
        return self


class EventoEdit(BaseModel):
    estado: EstadoEvento | None = None
    # What the system (or a person) got wrong can be corrected, not only undone (B3-35).
    inicio: datetime | None = None
    municipio_ine: str | None = Field(default=None, max_length=10)
    fin: datetime | None = None
    ruta: str | None = Field(default=None, max_length=500)
    progresiva_km: Decimal | None = Field(default=None, ge=0, lt=100000)
    lat: float | None = Field(default=None, ge=-90, le=90)
    lon: float | None = Field(default=None, ge=-180, le=180)

    _tz = field_validator("inicio", "fin")(_aware)

    @model_validator(mode="after")
    def _punto(self):
        _par(self.lat, self.lon)
        return self

    @field_validator("estado")
    @classmethod
    def _estado_requerido(cls, v):
        if v is None:
            raise ValueError("El estado no puede quedar vacío.")
        return v


class Incumplido(BaseModel):
    tipo: Literal["demanda", "compromiso"]
    id: uuid.UUID
    motivo: str = Field(min_length=1, max_length=64)


class ReactivacionIn(BaseModel):
    seguimiento_id: uuid.UUID | None = None
    evento_id: uuid.UUID | None = None
    incumplidos: list[Incumplido] = Field(default_factory=list, max_length=200)

    @model_validator(mode="after")
    def _un_disparador(self):
        if (self.seguimiento_id is None) == (self.evento_id is None):
            raise ValueError("Indique el seguimiento o el evento que reactiva el caso.")
        return self


class BloqueoIn(EventoIn):
    tipo_evento: Literal["bloqueo"] = "bloqueo"
    inicio: datetime
    caso_id: uuid.UUID | None = None


class BloqueoEdit(EventoEdit):
    caso_id: uuid.UUID | None = None  # null unlinks


class SigueIn(BaseModel):
    """Answer to "is the blockade still on?" (B3-36)."""

    sigue: bool
