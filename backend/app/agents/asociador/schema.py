"""Asociador output: how a CÓDICE document relates to a case."""

from enum import StrEnum

from pydantic import BaseModel, Field


class Relacion(StrEnum):
    misma_nota = "misma_nota"
    continuacion = "continuacion"
    otro_pedido = "otro_pedido"
    no_relacionado = "no_relacionado"


UNEN = {Relacion.misma_nota, Relacion.continuacion}


class Juicio(BaseModel):
    relacion: Relacion
    justificacion: str = Field(min_length=1)
    confianza: float = Field(ge=0, le=1)
