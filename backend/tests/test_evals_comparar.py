"""evals/comparar.py: one row per model (accuracy, key recall, tokens, latency); no network."""

import importlib.util
import json
import sys
import uuid
from pathlib import Path

import pytest

from app.agents import llm
from app.agents.competencia.schema import Competencia
from app.agents.evaluador.schema import Evaluacion

EVALS = Path("/evals") if Path("/evals").exists() else Path(__file__).parents[2] / "evals"
sys.path.insert(0, str(EVALS))
spec = importlib.util.spec_from_file_location("comparar", EVALS / "comparar.py")
comparar = importlib.util.module_from_spec(spec)
spec.loader.exec_module(comparar)

CARGO_A, CARGO_B = "00000000-0000-0000-0000-00000000000a", "00000000-0000-0000-0000-00000000000b"


def _evaluacion(resultado: str) -> Evaluacion:
    estados = {"satisface": ["atendido"], "parcial": ["atendido", "parcial"]}
    puntos = [
        {"pedido": "x", "respondido": "y", "estado": e}
        for e in estados.get(resultado, ["no_atendido"])
    ]
    return Evaluacion(
        puntos=puntos,
        resultado=resultado,
        justificacion="j",
        confianza=0.9,
        destinatario="interno",
    )


def _escribir(path: Path, filas: list[dict]) -> Path:
    path.write_text("\n".join(json.dumps(f) for f in filas), encoding="utf-8")
    return path


def _fake(respuestas: dict[str, dict], tokens: int):
    """respuestas[modelo][marca presente en el texto del usuario] -> objeto de datos."""

    async def completar_json(sistema, usuario, esquema, *, contexto=None, modelo=None):
        for marca, datos in respuestas[modelo].items():
            if marca in usuario:
                return llm.Resultado(datos, 1, tokens)
        return llm.Resultado(None, 2, tokens, "no validó")

    return completar_json


@pytest.mark.asyncio
async def test_tabla_por_modelo_evaluador(tmp_path, monkeypatch):
    set_path = _escribir(
        tmp_path / "e.jsonl",
        [
            {"id": "1", "pedido": "P-uno", "respuesta": "r", "esperado": "satisface"},
            {"id": "2", "pedido": "P-dos", "respuesta": "r", "esperado": "parcial"},
            {"id": "3", "pedido": "P-tres", "respuesta": "r", "esperado": "no_satisface"},
            {"id": "4", "pedido": "P-cuatro", "respuesta": "r", "esperado": "parcial"},
        ],
    )
    bueno = {
        "P-uno": _evaluacion("satisface"),
        "P-dos": _evaluacion("parcial"),
        "P-tres": _evaluacion("no_satisface"),
        "P-cuatro": _evaluacion("parcial"),
    }
    # El modelo laxo da por satisfecha la mitad de las incompletas: error caro.
    laxo = bueno | {"P-dos": _evaluacion("satisface"), "P-tres": _evaluacion("satisface")}
    monkeypatch.setattr(llm, "completar_json", _fake({"bueno": bueno, "laxo": laxo}, tokens=10))

    filas = await comparar.comparar(["bueno", "laxo"], "evaluador", set_path)

    assert [f["modelo"] for f in filas] == ["bueno", "laxo"]
    assert (filas[0]["accuracy"], filas[0]["recall"]) == (1.0, 1.0)
    assert (filas[1]["accuracy"], filas[1]["recall"]) == (0.5, pytest.approx(1 / 3))
    assert filas[0]["tokens"] == 40
    assert filas[0]["latencia"] >= 0
    tabla = comparar.tabla(filas)
    assert "bueno" in tabla and "laxo" in tabla and "100%" in tabla


@pytest.mark.asyncio
async def test_tabla_por_modelo_competencia(tmp_path, monkeypatch):
    cargos = [
        {"id": CARGO_A, "nombre": "Dirección A", "unidad": None, "funciones": None},
        {"id": CARGO_B, "nombre": "Dirección B", "unidad": None, "funciones": None},
    ]
    set_path = _escribir(
        tmp_path / "c.jsonl",
        [
            {"id": "1", "demanda": "D-uno", "cargos": cargos, "esperado": {"cargo_id": CARGO_A}},
            {"id": "2", "demanda": "D-dos", "cargos": cargos, "esperado": {"cargo_id": None}},
        ],
    )

    def comp(cargo_id):
        return Competencia.model_validate(
            {
                "cargo_id": cargo_id,
                "fuera_de_competencia": cargo_id is None,
                "justificacion": "j",
                "confianza": 0.9,
            },
            context={"cargos": {uuid.UUID(CARGO_A), uuid.UUID(CARGO_B)}},
        )

    ok = {"D-uno": comp(CARGO_A), "D-dos": comp(None)}
    mal = {"D-uno": comp(CARGO_B), "D-dos": comp(None)}
    monkeypatch.setattr(llm, "completar_json", _fake({"ok": ok, "mal": mal}, tokens=5))

    filas = await comparar.comparar(["ok", "mal"], "competencia", set_path)

    assert [f["accuracy"] for f in filas] == [1.0, 0.5]
    assert filas[0]["recall"] is None
