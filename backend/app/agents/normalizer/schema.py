"""Validated output of the normalizer (project rule)."""

from typing import Any

from pydantic import BaseModel, Field


class Cambio(BaseModel):
    campo: str
    antes: Any = None
    despues: Any = None
    regla: str


class RegistroNormalizado(BaseModel):
    limpio: dict[str, Any]
    cambios: list[Cambio] = Field(default_factory=list)
    excluir: bool = False
    motivo_exclusion: str | None = None
    revision: list[str] = Field(default_factory=list)  # why a human must look at it


class OrganizacionPropuesta(BaseModel):
    nombre_normalizado: str
    sigla: str | None = None
    alias: list[str] = Field(default_factory=list)
    reglas: list[str] = Field(default_factory=list)
    casos: list[str] = Field(default_factory=list)  # staging_simat_caso ids
