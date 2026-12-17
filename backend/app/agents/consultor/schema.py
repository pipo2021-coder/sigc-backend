import re
from datetime import date
from typing import Literal

from pydantic import BaseModel, Field, ValidationInfo, field_validator, model_validator

from app.core.texto import normalizar

NOMBRES = Literal[
    "bloqueos", "casos", "plazos", "tiempos_respuesta", "caso", "ayer", "escalamientos"
]
ESTADOS_CASO = ("recibido", "derivado", "en_atencion", "respondido", "escalado", "conflicto",
                "acuerdo", "vigilancia", "cerrado")  # fmt: skip
_CODIGO = re.compile(r"^SIGC-\d{4}-T?\d+$", re.IGNORECASE)


def _del_catalogo(valor: str | None, info: ValidationInfo, clave: str) -> str | None:
    """Canonical spelling from the closed catalog in the context; no context = no check."""
    if valor is None or info.context is None:
        return valor
    canon = {normalizar(v.strip()): v for v in info.context.get(clave, [])}
    if (hit := canon.get(normalizar(valor.strip()))) is None:
        raise ValueError(f"{clave[:-1]} desconocido: {valor}")
    return hit


class Consulta(BaseModel):
    nombre: NOMBRES
    departamento: str | None = None
    municipio: str | None = None
    sector: str | None = None
    # resolved against `entidad` when the query runs (consultas._unidades): never matched as text
    unidad: str | None = Field(default=None, max_length=120)
    organizacion: str | None = Field(default=None, max_length=120)
    codigo: str | None = None
    # blockade (activo/anunciado/levantado), deadline (vencido/por_vencer) or case state
    estado: (
        Literal["activo", "anunciado", "levantado", "vencido", "por_vencer", *ESTADOS_CASO] | None
    ) = None
    desde: date | None = None
    hasta: date | None = None

    @field_validator("departamento")
    @classmethod
    def _departamento(cls, v: str | None, info: ValidationInfo) -> str | None:
        return _del_catalogo(v, info, "departamentos")

    @field_validator("municipio")
    @classmethod
    def _municipio(cls, v: str | None, info: ValidationInfo) -> str | None:
        return _del_catalogo(v, info, "municipios")

    @field_validator("sector")
    @classmethod
    def _sector(cls, v: str | None, info: ValidationInfo) -> str | None:
        return _del_catalogo(v, info, "sectores")

    @field_validator("codigo")
    @classmethod
    def _codigo(cls, v: str | None) -> str | None:
        if v is None:
            return v
        if not _CODIGO.match(v.strip()):
            raise ValueError("código de caso inválido")
        return v.strip().upper()

    @model_validator(mode="after")
    def _rango(self):
        if self.desde and self.hasta and self.desde > self.hasta:
            raise ValueError("desde posterior a hasta")
        return self


class Plan(BaseModel):
    fuera_de_tema: bool = False
    consultas: list[Consulta] = Field(default_factory=list, max_length=4)

    @model_validator(mode="after")
    def _algo(self):
        if not self.fuera_de_tema and not self.consultas:
            raise ValueError("plan vacío: elige al menos una consulta")
        return self


class Cita(BaseModel):
    tipo: Literal["caso", "bloqueo"]
    id: str
    codigo: str | None = None


class Respuesta(BaseModel):
    respuesta: str = Field(min_length=1, max_length=1500)
    citas: list[Cita] = Field(default_factory=list, max_length=12)
    sin_datos: bool = False
