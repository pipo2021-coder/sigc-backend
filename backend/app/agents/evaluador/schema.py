"""Evaluator output (spec §5): what was asked, point by point, and the overall verdict."""

from datetime import date
from typing import Annotated, Literal

from pydantic import BaseModel, Field, ValidationInfo, field_validator, model_validator

# Who the document is written to: "organizacion" (the demanding organization or its leaders)
# lets an `atendido` apply by itself (services/aprobacion_automatica.py).
Destinatario = Literal["organizacion", "interno", "otro"]


class Promesa(BaseModel):
    """A concrete action promised for a concrete date, quoted from the reply."""

    texto: str = Field(min_length=1, max_length=500)
    fecha: date
    cita: str = Field(min_length=1)


class _ConProyecto(BaseModel):
    """The zone's PRISMA project the point talks about, by its position in the list the model
    got (context: {"proyectos": N}); never an id of its own (rules 1 and 4)."""

    proyecto: int | None = None

    @field_validator("proyecto")
    @classmethod
    def _en_la_lista(cls, v, info: ValidationInfo):
        if v is not None and not 1 <= v <= (info.context or {}).get("proyectos", 0):
            raise ValueError("'proyecto' es el número de un proyecto de la lista, o null")
        return v


class Punto(_ConProyecto):
    pedido: str = Field(min_length=1)
    respondido: str
    estado: Literal["atendido", "parcial", "no_atendido"]
    cita: str | None = None


class Evaluacion(BaseModel):
    puntos: list[Punto] = Field(min_length=1)
    resultado: Literal["satisface", "parcial", "no_satisface"]
    justificacion: str = Field(min_length=1)
    confianza: float = Field(ge=0, le=1)
    promesa: Promesa | None = None
    destinatario: Destinatario

    @model_validator(mode="after")
    def _coherente(self):
        todos = all(p.estado == "atendido" for p in self.puntos)
        if (self.resultado == "satisface") != todos:
            raise ValueError("'satisface' exige que todos los puntos estén atendidos, y viceversa")
        return self


class PuntoSeguimiento(_ConProyecto):
    numero: int  # position of the open item in the list the model got
    respondido: str
    estado: Literal["atendido", "parcial", "no_atendido", "no_trata"]
    promesa: Promesa | None = None
    # prompt_seg_v7: the acta commitment that answers the point, by its position in the list
    # (context: {"compromisos": N}); never an id of its own.
    compromiso: int | None = None

    @field_validator("compromiso")
    @classmethod
    def _compromiso_en_la_lista(cls, v, info: ValidationInfo):
        if v is not None and not 1 <= v <= (info.context or {}).get("compromisos", 0):
            raise ValueError("'compromiso' es el número de un compromiso del acta, o null")
        return v


class EvaluacionSeguimiento(BaseModel):
    """A route document read against every open item of the case (context: {"n": items})."""

    puntos: list[PuntoSeguimiento] = Field(min_length=1)
    resultado: Literal["satisface", "parcial", "no_satisface", "no_trata"]
    justificacion: str = Field(min_length=1)
    confianza: float = Field(ge=0, le=1)
    destinatario: Destinatario

    @model_validator(mode="after")
    def _coherente(self, info: ValidationInfo):
        n = (info.context or {}).get("n")
        if n is not None and sorted(p.numero for p in self.puntos) != list(range(1, n + 1)):
            raise ValueError("Evalúe cada punto abierto una sola vez, por su número")
        estados = {p.estado for p in self.puntos}
        esperado = (
            "satisface" if estados == {"atendido"}
            else "no_trata" if estados == {"no_trata"}
            else "no_satisface" if not estados & {"atendido", "parcial"}
            else "parcial"
        )  # fmt: skip
        if self.resultado != esperado:
            raise ValueError(f"Con esos puntos el resultado es '{esperado}'")
        return self


class PuntoBorrador(BaseModel):
    pedido: str = Field(min_length=1)
    estado: Literal["atendido", "parcial", "no_atendido"]
    cita: str | None = None


class RevisionBorrador(BaseModel):
    """A unit's draft reply read against what the demand asks, plus what it still lacks."""

    puntos: list[PuntoBorrador] = Field(min_length=1)
    resultado: Literal["satisface", "parcial", "no_satisface"]
    falta: list[Annotated[str, Field(min_length=1, max_length=200)]] = Field(max_length=5)
    justificacion: str = Field(min_length=1)

    @model_validator(mode="after")
    def _coherente(self):
        todos = all(p.estado == "atendido" for p in self.puntos)
        if (self.resultado == "satisface") != todos:
            raise ValueError("'satisface' exige que todos los puntos estén atendidos, y viceversa")
        if (self.resultado == "satisface") != (not self.falta):
            raise ValueError("'falta' va vacía solo cuando el resultado es 'satisface'")
        return self
