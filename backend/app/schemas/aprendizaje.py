from typing import Annotated

from pydantic import BaseModel, Field, StringConstraints, model_validator

# Stripped before the length check: ten spaces are not a reason.
Motivo = Annotated[str, StringConstraints(strip_whitespace=True, min_length=10, max_length=500)]


class AutomaticaIn(BaseModel):
    activa: bool


class MuestraIn(BaseModel):
    acierto: bool
    motivo: Motivo | None = Field(default=None)

    @model_validator(mode="after")
    def _motivo_si_error(self):
        if not self.acierto and not self.motivo:
            raise ValueError("Indique el motivo cuando la aprobación fue incorrecta.")
        return self


class RevertirIn(BaseModel):
    motivo: Motivo
