from typing import Annotated, Literal

from pydantic import BaseModel, Field, field_validator, model_validator

Corto = Field(min_length=1, max_length=200)


class Sustento(BaseModel):
    # codes from the similar/antecedent cases given to the model
    casos: list[Annotated[str, Field(max_length=200)]] = Field(default_factory=list, max_length=5)
    # concrete data of this case
    datos: list[Annotated[str, Field(max_length=200)]] = Field(default_factory=list, max_length=5)

    @model_validator(mode="after")
    def _con_base(self):
        if not any(x.strip() for x in (*self.casos, *self.datos)):
            raise ValueError("sustento vacío: cita un caso dado o un dato del caso")
        return self


class Recomendacion(BaseModel):
    accion: str = Corto
    por_que: str = Corto
    sustento: Sustento
    plazo_sugerido: Literal["hoy", "48 h", "esta semana"] | None = None


class QueViene(BaseModel):
    texto: str = Corto
    probabilidad: Literal["probable", "posible"]
    sustento: Sustento


class Textos(BaseModel):
    titulo: str = Field(min_length=1, max_length=80)
    que_piden: str = Field(min_length=1, max_length=160)
    que_hacemos: str = Field(min_length=1, max_length=160)
    # no `boton` since prompt_v4 (B4-27): the screen always offers «Ver caso»; a v3 model output
    # carrying one still validates (extra keys are ignored) and old cached rows are plain JSON

    @field_validator("titulo")
    @classmethod
    def _sin_codigo(cls, v: str) -> str:
        if "sigc-" in v.casefold():
            raise ValueError("el título no lleva códigos de caso")
        return v


class Salida(BaseModel):
    textos: Textos
    que_viene: QueViene | None = None
    recomendaciones: list[Recomendacion] = Field(default_factory=list, max_length=4)
