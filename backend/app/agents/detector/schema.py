"""Detector output (SPEC §4): what a CÓDICE document is and, for petitions and agreements, the
points its HDR names. Places stay as written; the INE municipality is resolved by the agent."""

import uuid
from calendar import monthrange
from datetime import date, timedelta
from typing import Literal

from pydantic import BaseModel, Field, ValidationInfo, field_validator, model_validator

from app.agents.classifier.schema import Faltante, Representante
from app.models.base import Alcance
from app.services.derivacion import Derivacion


class Punto(Derivacion):
    """A demand (pliego) or commitment (acuerdo/acta) the text names, with its destination
    (prompt_v2, pliegos only). Its position in the list is its number."""

    texto: str = Field(min_length=1, max_length=1000)
    plazo: date | None = None
    # prompt_v8: "en N días desde la firma"; the date is computed in code, never by the model.
    plazo_dias: int | None = Field(default=None, ge=1, le=730)
    plazo_habiles: bool = False
    # prompt_v11: "hasta fin de mes" — the last day of the document's month, computed in code.
    plazo_fin_de_mes: bool = False


class Deteccion(BaseModel):
    tipo: Literal["pliego", "acuerdo", "acta", "respuesta", "otro"]
    confianza: float = Field(ge=0, le=1)
    justificacion: str = Field(min_length=1, max_length=500)
    titulo: str | None = Field(default=None, max_length=200)
    organizacion: str | None = Field(default=None, max_length=300)
    departamento: str | None = None
    municipio: str | None = None
    puntos: list[Punto] = Field(default_factory=list, max_length=50)


class Puntos(BaseModel):
    """Enrichment output: only the points the scan names (the detection itself is already made)."""

    puntos: list[Punto] = Field(default_factory=list, max_length=50)
    confianza: float = Field(ge=0, le=1)


class MedidaDetectada(BaseModel):
    """prompt_v5: a pressure measure the document announces or reports under way;
    prompt_v11: or one the organization lifts or suspends."""

    codigo: str
    situacion: Literal["anunciada", "en_curso", "levantada"]
    cita: str = Field(min_length=1, max_length=200)


class DeteccionV3(Deteccion):
    """prompt_v3: phase (required for a pliego/acuerdo/acta), what was missing, the
    organization's type and scope and who heads it (a case contact, rule 3).
    prompt_v5: the date written on the document and its pressure measures."""

    fase: str | None = None
    faltantes: list[Faltante] = Field(default_factory=list, max_length=6)
    organizacion_tipo: str | None = None
    organizacion_alcance: Alcance | None = None
    representante: Representante | None = None
    fecha_documento: date | None = None
    medidas: list[MedidaDetectada] = Field(default_factory=list, max_length=5)

    @model_validator(mode="after")
    def _catalogos(self, info: ValidationInfo):
        ctx = info.context or {}
        if self.tipo not in ("otro", "respuesta") and self.fase is None:
            raise ValueError("fase: propón una fase de la lista")
        for campo, clave in (("fase", "fase"), ("organizacion_tipo", "organizacion_tipo")):
            valor, codigos = getattr(self, campo), ctx.get(clave)
            if valor is not None and codigos is not None and valor not in codigos:
                raise ValueError(f"{campo}: {valor!r} no está en el catálogo")
        medidas = ctx.get("medida_presion")
        if medidas is not None and any(m.codigo not in medidas for m in self.medidas):
            raise ValueError("medidas: usa solo códigos de MEDIDAS DE PRESION")
        self._plazos_relativos()
        return self

    def _plazos_relativos(self) -> None:
        """A deadline counted from the document's date ("15 días desde la firma") becomes a
        date; a date written in the text wins, and with no document date it stays unknown."""
        from app.services.asignacion import sumar_dias_habiles  # avoids an import cycle

        if self.fecha_documento is None:
            return
        for p in self.puntos:
            if p.plazo is None and p.plazo_fin_de_mes:
                f = self.fecha_documento
                p.plazo = date(f.year, f.month, monthrange(f.year, f.month)[1])
            if p.plazo is None and p.plazo_dias:
                # shortcut: business days skip weekends only, not holidays (no DB here)
                p.plazo = (
                    sumar_dias_habiles(self.fecha_documento, p.plazo_dias, set())
                    if p.plazo_habiles
                    else self.fecha_documento + timedelta(days=p.plazo_dias)
                )


class PuntosV3(Puntos):
    """Scan enrichment (prompt_puntos_v3): the seal or signature can name the representative."""

    representante: Representante | None = None


class PuntosV4(PuntosV3):
    """prompt_puntos_v4: the scan rewrites the header too (place, what was missing, confidence),
    and every point of a pliego names who attends it (Álvaro, 2026-10-31: the agent decides)."""

    departamento: str | None = None
    municipio: str | None = None
    faltantes: list[Faltante] = Field(default_factory=list, max_length=6)

    @model_validator(mode="after")
    def _con_destino(self, info: ValidationInfo):
        if (info.context or {}).get("tipo") != "pliego":
            return self
        for n, p in enumerate(self.puntos, start=1):
            if p.cargo_id is None and p.entidad_sigla is None and not p.fuera_de_competencia:
                raise ValueError(
                    f"punto {n}: falta el destino; elige cargo_id, entidad_sigla o "
                    "fuera_de_competencia (la opción más probable, con menos confianza si dudas)"
                )
        return self


class ParaInvestigar(BaseModel):
    """prompt_items_v1: what the scan names that is worth researching (no web in this call).
    Loose items: each is validated as an ItemInvestigar on its own, so one bad item is dropped
    alone instead of voiding the list."""

    items: list[dict] = Field(default_factory=list)

    @field_validator("items", mode="before")
    @classmethod
    def _primeros(cls, v):
        return v[:15] if isinstance(v, list) else v  # a long list is cut, never voided


class PuntoV5(Punto):
    """prompt_puntos_v5: why this destination, and the researched cards it relied on."""

    por_que: str | None = Field(default=None, min_length=1, max_length=300)

    @field_validator("por_que")
    @classmethod
    def _no_vacio(cls, v):
        if v is not None and not v.strip():
            raise ValueError("por_que no puede estar vacío")
        return v

    citas: list[uuid.UUID] = Field(default_factory=list, max_length=10)


class PuntosV5(PuntosV4):
    """prompt_puntos_v5: points decided with the CONTEXTO INVESTIGADO block; every pliego point
    says why, and its `citas` must be ids from that block (context key "citas")."""

    puntos: list[PuntoV5] = Field(default_factory=list, max_length=50)

    @model_validator(mode="after")
    def _con_por_que(self, info: ValidationInfo):
        ctx = info.context or {}
        for n, p in enumerate(self.puntos, start=1):
            if ctx.get("tipo") == "pliego" and p.por_que is None:
                raise ValueError(f"punto {n}: falta por_que (por qué va a ese destino)")
            if "citas" in ctx and not set(p.citas) <= ctx["citas"]:
                raise ValueError(f"punto {n}: citas solo con ids del CONTEXTO INVESTIGADO")
        return self
