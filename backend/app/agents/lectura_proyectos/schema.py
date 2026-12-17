from typing import Literal
from uuid import UUID

from pydantic import BaseModel, Field, ValidationInfo, model_validator


class Sugerido(BaseModel):
    proyecto_id: UUID
    papel: Literal["ya_responde", "ampliable", "negociacion"]
    porque: str = Field(min_length=1, max_length=200)


class PuntoLectura(BaseModel):
    numero: int
    proyectos: list[Sugerido] = Field(max_length=3)


class Lectura(BaseModel):
    jugada: str | None = Field(default=None, max_length=300)
    puntos: list[PuntoLectura]

    @model_validator(mode="after")
    def _solo_lo_dado(self, info: ValidationInfo) -> "Lectura":
        """Rules 2/4: only the candidates and points sent; a raise makes the model retry."""
        ctx = info.context or {}
        numeros = [p.numero for p in self.puntos]
        if len(numeros) != len(set(numeros)):
            raise ValueError("numero repetido")
        if "numeros" in ctx and not set(numeros) <= ctx["numeros"]:
            raise ValueError(f"numero fuera del pliego: {sorted(set(numeros) - ctx['numeros'])}")
        if "ids" in ctx:
            fuera = {str(s.proyecto_id) for p in self.puntos for s in p.proyectos} - ctx["ids"]
            if fuera:
                raise ValueError(f"proyecto_id fuera de los candidatos: {sorted(fuera)}")
        if not any(p.proyectos for p in self.puntos):
            self.jugada = None  # nothing useful, nothing to suggest
        return self
