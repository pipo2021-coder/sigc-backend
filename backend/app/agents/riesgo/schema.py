from pydantic import BaseModel, Field, field_validator, model_validator

from app.agents.riesgo.rubrica import FACTORES


class Factor(BaseModel):
    puntos: int | None = Field(None, ge=0, le=3)
    evidencia: str | None = None
    razon: str = Field(max_length=160)

    @model_validator(mode="after")
    def _sin_cita_sin_puntos(self):
        # No quote from the file, no points: the factor counts as sin dato.
        if not (self.evidencia or "").strip():
            self.evidencia = None
            self.puntos = None
        return self


class EvaluacionRiesgo(BaseModel):
    factores: dict[str, Factor]
    medida_estatal: bool
    evidencia_medida_estatal: str | None = None
    confianza: float = Field(ge=0, le=1)

    @field_validator("factores")
    @classmethod
    def _todos_los_factores(cls, v):
        if set(v) != set(FACTORES):
            raise ValueError("factores must be exactly the rubric factors")
        return v
