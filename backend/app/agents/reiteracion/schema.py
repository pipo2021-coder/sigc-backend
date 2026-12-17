"""Reiteration output (E20): for each point of a new document on a case, the open demand of the
case it claims again, or None when it asks something new."""

from pydantic import BaseModel, Field, ValidationInfo, model_validator


class Reiteraciones(BaseModel):
    puntos: list[int | None] = Field(max_length=50)
    justificacion: str = Field(min_length=1, max_length=500)

    @model_validator(mode="after")
    def _abiertas(self, info: ValidationInfo):
        ctx = info.context or {}
        if "n" in ctx and len(self.puntos) != ctx["n"]:
            raise ValueError(f"puntos: una marca por cada punto nuevo ({ctx['n']})")
        numeros = ctx.get("numeros")
        if numeros is not None and any(n is not None and n not in numeros for n in self.puntos):
            raise ValueError("puntos: usa solo números de PUNTOS ABIERTOS DEL CASO o null")
        return self
