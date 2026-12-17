from typing import Literal

from pydantic import BaseModel, Field


class Causa(BaseModel):
    texto: str = Field(min_length=1, max_length=300)
    tipo: Literal["inmediata", "estructural"]
    cita: str = Field(min_length=1)


class ArbolCausas(BaseModel):
    problema: str = Field(min_length=1, max_length=300)
    causas: list[Causa] = Field(min_length=1, max_length=8)
    confianza: float = Field(ge=0, le=1)
