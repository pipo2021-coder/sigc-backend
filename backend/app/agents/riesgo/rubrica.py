"""Deterministic Bolivian conflict-risk rubric: the LLM only supplies factor points (0-3)."""

import json
from dataclasses import dataclass
from datetime import date
from pathlib import Path

from app.core.config import settings

_R = json.loads((Path(__file__).with_name("rubrica_v1.json")).read_text())
PESOS: dict[str, int] = _R["pesos"]
FACTORES: tuple[str, ...] = tuple(PESOS)
NIVELES = ("bajo", "medio", "alto", "critico")
_PISO: dict[str, int] = _R["bandas"]
_CENTROS: dict[str, float] = _R["centros"]
_MOD = _R["modificador"]


@dataclass
class Calculo:
    puntaje: int
    nivel: str
    reglas: list[str]
    provisional: bool
    modificador: int


def _en_ventana(fecha: date) -> bool:
    if fecha.month in _R["meses_pico"]:
        return True
    for rango in filter(None, (r.strip() for r in settings.riesgo_preelectoral.split(","))):
        desde, hasta = (date.fromisoformat(x.strip()) for x in rango.split(":"))
        if desde <= fecha <= hasta:
            return True
    return False


def _nivel_por_puntaje(puntaje: float) -> str:
    return max((n for n in NIVELES if puntaje >= _PISO[n]), key=NIVELES.index)


def calcular(
    puntos: dict[str, int | None],
    medida_estatal: bool,
    fecha: date,
    escalado: bool = False,
    medida_activa: bool = False,
) -> Calculo:
    """`None` (or a missing key) is sin_dato and counts 0 points. An escalated case (the State
    is not answering) never reads below medio (Álvaro 2026-11-02); a road blockade or an
    occupation still going on never below alto (Álvaro 2026-11-05)."""
    p = {f: puntos.get(f) for f in FACTORES}
    if any(v is not None and v not in (0, 1, 2, 3) for v in p.values()):
        raise ValueError("factor points must be 0-3 or None")
    v = {f: x or 0 for f, x in p.items()}
    modificador = min(
        _MOD["maximo"],
        (_MOD["temporada"] if _en_ventana(fecha) else 0)
        + (_MOD["medida_estatal"] if medida_estatal else 0),
    )
    puntaje = min(100, int(sum(PESOS[f] * v[f] / 3 for f in FACTORES) + modificador + 0.5))

    nivel = _nivel_por_puntaje(puntaje)
    reglas: list[str] = []

    def piso(minimo: str, regla: str) -> None:
        nonlocal nivel
        reglas.append(regla)
        if NIVELES.index(minimo) > NIVELES.index(nivel):
            nivel = minimo

    if v["violencia"] == 3:
        piso("alto", "violencia_previa")
    if v["medida_presion"] == 3 and v["actor"] >= 2 and v["respuesta_estado"] >= 2:
        piso("alto", "medida_actor_sin_respuesta")
    if (v["medida_presion"] == 3 and v["violencia"] == 3) or (
        v["alcance"] == 3 and v["alianzas"] == 3 and v["medida_presion"] >= 2
    ):
        piso("critico", "medida_extrema")
    if escalado:
        piso("medio", "caso_escalado")
    if medida_activa:
        piso("alto", "medida_en_curso")
    sin_dato = sum(x is None for x in p.values())
    return Calculo(puntaje, nivel, reglas, sin_dato >= 3, modificador)


def numero(calculo: Calculo) -> float:
    """Stored value 0..1: the score raised to the minimum of its final level."""
    return round(min(100, max(calculo.puntaje, _PISO[calculo.nivel])) / 100, 2)


def centro(nivel: str) -> float:
    return _CENTROS[nivel]


def nivel_de(valor: float) -> str:
    return _nivel_por_puntaje(round(valor * 100, 6))
