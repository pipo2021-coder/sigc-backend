"""Investigador types: what goes in (ItemInvestigar) and what the model returns (FichaIA)."""

from typing import Literal

from pydantic import BaseModel, Field, model_validator

Tipo = Literal["organizacion", "persona", "norma", "formulario", "sistema", "convenio", "otro"]


class ItemInvestigar(BaseModel):
    nombre: str = Field(min_length=1, max_length=150)
    tipo: Tipo
    contexto: str = Field(default="", max_length=120)
    rol: Literal["actor", "referente", "cita"]
    representa: str | None = Field(default=None, max_length=120)  # whom a referente represents
    cargo: str | None = Field(default=None, max_length=120)


class FichaIA(BaseModel):
    nombre: str = Field(min_length=1, max_length=150)
    tipo: Tipo
    resumen: str
    datos: dict = Field(default_factory=dict)
    fuentes: list[dict] = Field(default_factory=list)
    confianza: float = Field(ge=0, le=1)
    pais: str | None = None
    departamento: str | None = None
    alias: list[str] = Field(default_factory=list)
    # Loose here: agent.investigar validates each one against the catalogs (Derivacion) so one
    # bad value drops only itself, not the whole answer.
    administra: dict | None = None

    @model_validator(mode="after")
    def _fuentes(self):
        if self.confianza >= 0.6 and not self.fuentes:
            raise ValueError("fuentes: al menos una cuando confianza >= 0.6")
        return self


class Respuesta(BaseModel):
    fichas: list[FichaIA]
