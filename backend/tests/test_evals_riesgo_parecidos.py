"""evals/riesgo and evals/parecidos: sample sets stay consistent with the rubric; no network."""

import importlib.util
import json
from datetime import date
from pathlib import Path

import pytest

from app.agents import llm
from app.agents.parecidos.schema import Leccion, Lecciones
from app.agents.riesgo.rubrica import FACTORES, NIVELES, calcular
from app.agents.riesgo.schema import EvaluacionRiesgo, Factor

EVALS = Path("/evals") if Path("/evals").exists() else Path(__file__).parents[2] / "evals"


def _modulo(agente: str):
    spec = importlib.util.spec_from_file_location(f"ev_{agente}", EVALS / agente / "evaluar.py")
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


def _filas(agente: str) -> list[dict]:
    ruta = EVALS / agente / "ejemplos_muestra.jsonl"
    return [json.loads(x) for x in ruta.read_text(encoding="utf-8").splitlines() if x]


def test_riesgo_expected_level_matches_rubric():
    filas = _filas("riesgo")
    assert len(filas) == 6
    for f in filas:
        e = f["esperado"]
        assert set(e["puntos"]) == set(FACTORES) and len(e["clave"]) == 3
        c = calcular(e["puntos"], e["medida_estatal"], date.fromisoformat(f["fecha"]))
        assert c.nivel == e["nivel"], f["id"]
    assert {f["esperado"]["nivel"] for f in filas} == set(NIVELES)


@pytest.mark.asyncio
async def test_riesgo_correr_scores_level_and_key_factors(monkeypatch, tmp_path):
    ev = _modulo("riesgo")
    fila = _filas("riesgo")[0]  # bajo: only tipo_demanda = 1
    (tmp_path / "s.jsonl").write_text(json.dumps(fila), encoding="utf-8")
    cita = "Mantenimiento del camino vecinal"
    factores = {k: Factor(puntos=None, razon="r") for k in FACTORES}
    factores["medida_presion"] = Factor(puntos=0, evidencia="Primer pliego", razon="r")
    factores["tipo_demanda"] = Factor(puntos=1, evidencia=cita, razon="r")

    async def falso(*a, **k):
        datos = EvaluacionRiesgo(factores=factores, medida_estatal=False, confianza=0.9)
        return llm.Resultado(datos, 1, 10)

    monkeypatch.setattr(llm, "completar_json", falso)
    r = await ev.correr(tmp_path / "s.jsonl")
    assert r["accuracy"] == 1.0
    assert r["precision"]["tipo_demanda"] == 1.0 and r["precision"]["medida_presion"] == 1.0


@pytest.mark.asyncio
async def test_parecidos_share_of_lessons_citing_only_given_cases(monkeypatch, tmp_path):
    ev = _modulo("parecidos")
    assert len(_filas("parecidos")) == 3
    fila = _filas("parecidos")[0]
    (tmp_path / "s.jsonl").write_text(json.dumps(fila), encoding="utf-8")

    async def falso(*a, **k):
        buena = Leccion(texto="a", casos=["C-001"])
        mala = Leccion(texto="b", casos=["C-001", "C-999"])
        return llm.Resultado(Lecciones(funciono=[buena], no_funciono=[mala]), 1, 10)

    monkeypatch.setattr(llm, "completar_json", falso)
    r = await ev.correr(tmp_path / "s.jsonl")
    assert r["accuracy"] == 0.5 and len(r["detalle"]) == 1
