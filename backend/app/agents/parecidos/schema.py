from pydantic import BaseModel, Field


class Leccion(BaseModel):
    texto: str = Field(min_length=1, max_length=200)
    casos: list[str] = Field(min_length=1)


class Lecciones(BaseModel):
    funciono: list[Leccion]
    no_funciono: list[Leccion]
