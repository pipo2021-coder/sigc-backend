"""Competence output: the owning dirección or entity under tutelage (closed catalogs, rule 4),
or fuera_de_competencia."""

import uuid

from pydantic import BaseModel, Field, ValidationInfo, model_validator

from app.services.derivacion import clave_sigla


class Competencia(BaseModel):
    cargo_id: uuid.UUID | None = None
    entidad_sigla: str | None = Field(default=None, min_length=1, max_length=100)
    fuera_de_competencia: bool = False
    justificacion: str = Field(min_length=1)
    confianza: float = Field(ge=0, le=1)

    @model_validator(mode="after")
    def _una_sola(self, info: ValidationInfo):
        marcados = (self.cargo_id is not None) + (self.entidad_sigla is not None)
        if marcados + self.fuera_de_competencia != 1:
            raise ValueError(
                "Indique uno solo: cargo_id, entidad_sigla o fuera_de_competencia=true"
            )
        ctx = info.context or {}
        if self.cargo_id is not None and self.cargo_id not in ctx.get("cargos", set()):
            raise ValueError("cargo_id no está entre las direcciones disponibles")
        if self.entidad_sigla is not None and clave_sigla(self.entidad_sigla) not in ctx.get(
            "siglas", set()
        ):
            raise ValueError("entidad_sigla no está entre las entidades bajo tuición")
        return self
