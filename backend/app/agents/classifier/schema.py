"""Classifier output (SPEC §4). Catalog fields only accept codes of the closed catalogs, which the
caller passes as validation context: anything else fails and goes back to the model once."""

from typing import Literal

from pydantic import BaseModel, Field, ValidationInfo, field_validator

from app.models.base import Alcance
from app.models.caso import TipoOrigen
from app.services.derivacion import PuntoDerivado, validar_numeros


class LugarMencionado(BaseModel):
    """Place names as written in the text; `municipio_ine` is resolved later against the INE."""

    departamento: str | None = None
    municipio: str | None = None


class Clasificacion(BaseModel):
    sector: str | None
    tipo_origen: TipoOrigen
    fase: str | None
    alcance: Alcance
    organizaciones: list[str] = Field(default_factory=list)
    demandas: list[str] = Field(default_factory=list)
    lugar_mencionado: LugarMencionado = Field(default_factory=LugarMencionado)
    confianza: float = Field(ge=0, le=1)
    justificacion: str = Field(min_length=1)
    # Per demand point of the case, from prompt_v2; empty when the case has none (or v1 mode).
    puntos: list[PuntoDerivado] = Field(default_factory=list, max_length=200)

    @field_validator("puntos")
    @classmethod
    def _numeros(cls, puntos: list[PuntoDerivado], info: ValidationInfo) -> list[PuntoDerivado]:
        return validar_numeros(puntos, info)

    @field_validator("sector", "fase")
    @classmethod
    def _catalogo(cls, valor: str | None, info: ValidationInfo) -> str | None:
        codigos = (info.context or {}).get(info.field_name)
        if valor is not None and codigos is not None and valor not in codigos:
            raise ValueError(f"{valor!r} no está en el catálogo; use uno de {sorted(codigos)}")
        return valor


# What the model could not find, so the analyst knows why the confidence is not higher (v3).
Faltante = Literal["organizacion", "lugar", "tipo", "fase", "destino", "puntos"]


class Representante(BaseModel):
    """Who heads or signs for the organization, as the text names them. Saved as a case contact
    (never an actor, (project rule); its phones are taken locally, never from the model."""

    nombre: str = Field(min_length=1, max_length=200)
    cargo: str | None = Field(default=None, max_length=200)


class ClasificacionV3(Clasificacion):
    fase: str  # always proposed: the risk is computed from it
    faltantes: list[Faltante] = Field(default_factory=list, max_length=6)
    organizacion_tipo: str | None = None
    organizacion_alcance: Alcance | None = None
    representante: Representante | None = None

    @field_validator("organizacion_tipo")
    @classmethod
    def _tipo_org(cls, valor: str | None, info: ValidationInfo) -> str | None:
        codigos = (info.context or {}).get("organizacion_tipo")
        if valor is not None and codigos is not None and valor not in codigos:
            raise ValueError(f"{valor!r} no está en el catálogo; use uno de {sorted(codigos)}")
        return valor
