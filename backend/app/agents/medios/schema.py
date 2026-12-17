"""Media detector output (spec meta 3). The place stays as written; the INE municipality is
resolved by the agent, never by the model (rule 2)."""

from datetime import date
from typing import Literal

from pydantic import BaseModel, Field, ValidationInfo, field_validator, model_validator


class DeteccionMedios(BaseModel):
    es_conflicto: bool
    tipo_evento: str | None = None
    estado: Literal["anunciado", "activo", "levantado"] | None = None
    organizacion: str | None = Field(default=None, max_length=300)
    lugar_texto: str | None = Field(default=None, max_length=300)
    fecha_inicio: date | None = None
    resumen: str | None = Field(default=None, max_length=500)
    cita: str | None = Field(default=None, max_length=1000)
    personas_estimadas: int | None = Field(default=None, ge=1)
    compete_al_ministerio: bool | None = None
    ministerio: str | None = Field(default=None, max_length=50)

    @field_validator("personas_estimadas", mode="before")
    @classmethod
    def _sin_cifra(cls, v):
        # a 0 or negative count means "no figure", not a reason to send the note to review
        return None if isinstance(v, int | float) and v < 1 else v

    @model_validator(mode="after")
    def _completa(self, info: ValidationInfo):
        if not self.es_conflicto:
            return self
        for campo in ("tipo_evento", "estado", "resumen", "cita"):
            if not getattr(self, campo):
                raise ValueError(f"{campo}: obligatorio cuando es_conflicto es true")
        codigos = (info.context or {}).get("tipo_evento")
        if codigos is not None and self.tipo_evento not in codigos:
            raise ValueError(f"tipo_evento: {self.tipo_evento!r} no está en el catálogo")
        if self.compete_al_ministerio is None:
            raise ValueError("compete_al_ministerio: obligatorio cuando es_conflicto es true")
        if self.compete_al_ministerio:
            self.ministerio = None  # only meaningful for the ministry that does own it
        elif self.ministerio is not None:
            ministerios = (info.context or {}).get("ministerios")
            if ministerios is not None and self.ministerio not in ministerios:
                raise ValueError(f"ministerio: {self.ministerio!r} no está en el catálogo")
        return self
