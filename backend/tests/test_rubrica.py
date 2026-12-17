import json
from datetime import date
from pathlib import Path

import pytest

from app.agents.riesgo import rubrica
from app.agents.riesgo.rubrica import FACTORES, NIVELES, Calculo, calcular, centro, nivel_de, numero
from app.core.config import settings

MARZO = date(2026, 3, 10)
CERO = dict.fromkeys(FACTORES, 0)


def _p(**kw):
    return {**CERO, **kw}


def test_weights_sum_100_and_levels():
    datos = json.loads((Path(rubrica.__file__).parent / "rubrica_v1.json").read_text())
    assert set(datos["pesos"]) == set(FACTORES)
    assert sum(datos["pesos"].values()) == 100
    assert NIVELES == ("bajo", "medio", "alto", "critico")
    assert [centro(n) for n in NIVELES] == [0.12, 0.37, 0.62, 0.87]
    assert [nivel_de(v) for v in (0.0, 0.24, 0.25, 0.49, 0.5, 0.74, 0.75, 1.0)] == [
        "bajo", "bajo", "medio", "medio", "alto", "alto", "critico", "critico",
    ]  # fmt: skip


def test_score_example():
    # 20 + 15 + 8 + 8 + 3.33 + 0 + 8 + 2.67 + 1.67 = 66.67 -> 67
    c = calcular(
        _p(medida_presion=3, incumplimiento=3, respuesta_estado=2, actor=2, tipo_demanda=1,
           alcance=3, alianzas=1, duracion=1),
        False, MARZO,
    )  # fmt: skip
    assert (c.puntaje, c.nivel, c.modificador, c.provisional) == (67, "alto", 0, False)


def test_floor_violence_gives_alto():
    c = calcular(_p(violencia=3), False, MARZO)
    assert c.nivel == "alto" and c.reglas
    assert c.puntaje == 10  # the score itself stays low


def test_floor_critico_rule():
    c = calcular(_p(medida_presion=3, violencia=3), False, MARZO)
    assert c.nivel == "critico"
    c = calcular(_p(alcance=3, alianzas=3, medida_presion=2), False, MARZO)
    assert c.nivel == "critico"
    c = calcular(_p(alcance=3, alianzas=3, medida_presion=1), False, MARZO)
    assert c.nivel == "bajo" and not c.reglas


def test_floor_alto_medida_actor_respuesta():
    c = calcular(_p(medida_presion=3, actor=2, respuesta_estado=2), False, MARZO)
    assert c.nivel == "alto" and c.puntaje < 50 and c.reglas


def test_provisional_with_three_sin_dato():
    p = _p(medida_presion=3)
    p.update(actor=None, alcance=None)
    assert not calcular(p, False, MARZO).provisional
    p["alianzas"] = None
    c = calcular(p, False, MARZO)
    assert c.provisional and c.puntaje == 20  # sin_dato counts 0


def test_modifier_season_and_preelectoral_and_cap(monkeypatch):
    assert calcular(CERO, False, date(2026, 10, 30)).modificador == 3
    assert calcular(CERO, False, date(2026, 5, 1)).modificador == 3
    assert calcular(CERO, False, MARZO).modificador == 0
    assert calcular(CERO, True, MARZO).modificador == 2
    assert calcular(CERO, True, date(2026, 10, 30)).modificador == 5
    monkeypatch.setattr(
        settings, "riesgo_preelectoral", "2026-03-01:2026-03-31, 2027-01-05:2027-01-06"
    )
    assert calcular(CERO, False, MARZO).modificador == 3
    assert calcular(CERO, False, date(2027, 1, 6)).modificador == 3
    assert calcular(CERO, False, date(2026, 4, 1)).modificador == 0
    c = calcular(CERO, True, MARZO)
    assert c.modificador == 5 and c.puntaje == 5


def test_numero_raises_to_band_floor():
    assert numero(Calculo(40, "alto", [], False, 0)) == 0.50
    assert numero(Calculo(40, "critico", [], False, 0)) == 0.75
    assert numero(Calculo(62, "alto", [], False, 0)) == 0.62
    assert numero(Calculo(12, "bajo", [], False, 0)) == 0.12


def test_cap_100():
    c = calcular(dict.fromkeys(FACTORES, 3), True, date(2026, 10, 30))
    assert c.puntaje == 100 and c.nivel == "critico" and c.modificador == 5
    assert numero(c) == 1.0


def test_invalid_points_rejected():
    with pytest.raises(ValueError):
        calcular(_p(actor=4), False, MARZO)


def test_floor_escalated_case_gives_medio():
    c = calcular(CERO, False, MARZO, escalado=True)
    assert c.nivel == "medio" and "caso_escalado" in c.reglas and numero(c) == 0.25
    # A higher level is never lowered.
    assert calcular(_p(violencia=3), False, MARZO, escalado=True).nivel == "alto"
    assert "caso_escalado" not in calcular(CERO, False, MARZO).reglas


def test_floor_active_blockade_gives_alto():
    # Álvaro 05/11/2026 (simulacro Caranavi): a partial answer dropped a live road blockade to
    # medio; while the blockade or occupation goes on the case reads at least alto.
    c = calcular(_p(medida_presion=3, respuesta_estado=1), False, MARZO, medida_activa=True)
    assert c.nivel == "alto" and "medida_en_curso" in c.reglas
    assert calcular(_p(medida_presion=3, respuesta_estado=1), False, MARZO).nivel == "bajo"
    # A higher level is never lowered.
    extrema = _p(medida_presion=3, violencia=3)
    assert calcular(extrema, False, MARZO, medida_activa=True).nivel == "critico"
