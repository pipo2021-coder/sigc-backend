import uuid
from datetime import datetime
from typing import Annotated, Literal

from pydantic import BaseModel, Field, field_validator, model_validator

from app.core.config import settings
from app.models.caso import TipoOrigen
from app.services.capas import cargar_manifiesto

# Layers the map draws from its own data (INE limits), not from the manifest files.
CAPAS_PROPIAS = {"municipios"}


class Seleccion(BaseModel):
    origen: Literal["registrado", "abc", "medios"]
    id: uuid.UUID


def _capas_validas() -> set[str]:
    # Manifest ids only (the files may not be downloaded); a small local JSON per request.
    return {c["id"] for c in cargar_manifiesto(settings.capas_dir)["capas"]} | CAPAS_PROPIAS


Texto40 = Annotated[str, Field(max_length=40)]


class Filtros(BaseModel):
    # closed catalogue (rule 4): the case types, never free text
    tipos: list[TipoOrigen] = Field(default=list(TipoOrigen), max_length=len(TipoOrigen))
    estado: Texto40 = ""
    fase: Texto40 = ""
    sector: Texto40 = ""
    departamento: Texto40 = ""


class Popup(BaseModel):
    tipo: Literal["bloqueo", "punto", "proyecto", "semaforo", "capa"]
    id: str = Field(max_length=80)
    capa: str | None = None
    lng_lat: tuple[float, float]

    @model_validator(mode="after")
    def _capa_si_y_solo_si_capa(self) -> "Popup":
        if (self.tipo == "capa") != (self.capa is not None):
            raise ValueError("capa es obligatoria si y solo si tipo es 'capa'")
        if self.capa is not None and self.capa not in _capas_validas():
            raise ValueError(f"Capa desconocida: {self.capa}")
        return self


class Tramo(BaseModel):
    """A selected road segment as the control writes it: TV 1's light layers have no properties."""

    capa: str
    id: str = Field(max_length=20)  # feature index in the layer file
    km: float = Field(ge=0, le=5000)
    titulo: str = Field(max_length=160)

    @field_validator("capa")
    @classmethod
    def _capa_conocida(cls, v: str) -> str:
        if v not in _capas_validas():
            raise ValueError(f"Capa desconocida: {v}")
        return v


class Mapa(BaseModel):
    centro: tuple[float, float] | None = None
    zoom: float | None = None
    capas: list[str]
    propias: list[
        Literal[
            "calor", "calor_bloqueos", "puntos", "semaforo", "proyectos", "bloqueos", "levantados"
        ]
    ] = ["bloqueos"]
    filtros: Filtros = Field(default_factory=Filtros)
    popup: Popup | None = None
    tramos: list[Tramo] = Field(default=[], max_length=30)

    @field_validator("capas")
    @classmethod
    def _capas_conocidas(cls, v: list[str]) -> list[str]:
        if desconocidas := set(v) - _capas_validas():
            raise ValueError(f"Capas desconocidas: {sorted(desconocidas)}")
        return v


Departamento = Literal[
    "Beni", "Chuquisaca", "Cochabamba", "La Paz", "Oruro", "Pando", "Potosí", "Santa Cruz", "Tarija"
]


class Tv2(BaseModel):
    modo: Literal["feed", "nota", "detalle"]
    noticia_id: uuid.UUID | None = None
    desde: datetime | None = None
    # Page of the open note/detail the control scrolled TV 2 to (0 = top).
    desplazamiento: int = Field(0, ge=0, le=50)


class Tv3(BaseModel):
    modo: Literal["auto", "semaforo", "caso"]
    caso_id: uuid.UUID | None = None
    # Department the control highlights on TV 3's semaphore map.
    departamento: Departamento | None = None


class EstadoSala(BaseModel):
    seleccion: Seleccion | None = None
    mapa: Mapa
    tv2: Tv2
    tv3: Tv3
    pantallas: dict[Literal["1", "2", "3"], Literal["mapa", "medios", "foco", "plazos", "tablero"]]

    @field_validator("pantallas")
    @classmethod
    def _tres_pantallas(cls, v: dict) -> dict:
        if set(v) != {"1", "2", "3"}:
            raise ValueError("pantallas debe asignar una vista a las TVs 1, 2 y 3")
        return v
