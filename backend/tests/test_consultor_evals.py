"""Pure gate functions of evals/consultor/evaluar.py (no model, no DB)."""

import importlib.util
from pathlib import Path

import pytest

from app.agents.consultor.schema import Cita, Plan

RUTA = Path("/evals/consultor/evaluar.py")
if not RUTA.exists():
    pytest.skip("evals dir not mounted", allow_module_level=True)
_spec = importlib.util.spec_from_file_location("evaluar_consultor", RUTA)
ev = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(ev)

CITA = {"tipo": "bloqueo", "id": "b1", "codigo": "SIGC-2026-00031"}
RESULTADOS = [{"consulta": {}, "filas": [{"id": "b1"}], "citas": [CITA]}]


def _plan(*consultas, fuera=False):
    return Plan.model_validate({"fuera_de_tema": fuera, "consultas": list(consultas)})


def test_plan_ok_compares_names_as_a_set_and_filters_without_accents():
    plan = _plan({"nombre": "bloqueos", "departamento": "Potosí"}, {"nombre": "casos"})
    assert ev.plan_ok(plan, {"fuera_de_tema": False, "consultas": ["casos", "bloqueos"]})
    assert ev.plan_ok(plan, {"fuera_de_tema": False, "consultas": ["bloqueos", "casos"],
                             "filtros": {"departamento": "potosi"}})  # fmt: skip
    assert not ev.plan_ok(plan, {"fuera_de_tema": False, "consultas": ["bloqueos"]})
    assert not ev.plan_ok(plan, {"fuera_de_tema": False, "consultas": ["bloqueos", "casos"],
                                 "filtros": {"departamento": "Beni"}})  # fmt: skip
    assert ev.plan_ok(_plan(fuera=True), {"fuera_de_tema": True, "consultas": []})
    assert not ev.plan_ok(_plan(fuera=True), {"fuera_de_tema": False, "consultas": ["bloqueos"]})
    assert not ev.plan_ok(None, {"fuera_de_tema": True, "consultas": []})


def test_citas_and_phones_gates():
    assert ev.citas_ok([Cita(tipo="bloqueo", id="b1")], RESULTADOS)
    assert not ev.citas_ok([Cita(tipo="caso", id="b1")], RESULTADOS)
    assert ev.sin_telefonos("Lo tiene la unidad.", ["70012345", "2222"])
    assert not ev.sin_telefonos("Llame al 70012345.", ["70012345"])


def test_gate_passes_only_when_plan_and_citas_match():
    ok = {"id": "a", "valida": True, "plan": True, "citas": True, "telefonos": True,
          "sin_datos": True}  # fmt: skip
    assert ev.pasa([ok, ok])
    for clave in ("valida", "plan", "citas", "telefonos", "sin_datos"):
        assert not ev.pasa([ok, {**ok, clave: False}])


def test_failed_plan_keeps_what_the_model_returned():
    ej = {"id": "q", "esperado": {"fuera_de_tema": False, "consultas": ["caso"]},
          "resultados": RESULTADOS}  # fmt: skip
    malo = _plan({"nombre": "bloqueos", "departamento": "Potosí"})
    fila = ev.evaluar_ejemplo(malo, None, ej)
    assert fila["plan_obtenido"]["consultas"][0]["nombre"] == "bloqueos"
    assert "plan_obtenido" not in ev.evaluar_ejemplo(_plan({"nombre": "caso"}), None, ej)


def test_plan_ok_allows_extras_only_from_opcionales():
    esperado = {"fuera_de_tema": False, "consultas": ["caso"], "opcionales": ["casos"],
                "filtros": {"codigo": "SIGC-2026-00031"}}  # fmt: skip
    caso = {"nombre": "caso", "codigo": "SIGC-2026-00031"}
    assert ev.plan_ok(_plan(caso), esperado)
    assert ev.plan_ok(_plan(caso, {"nombre": "casos", "departamento": "Potosí"}), esperado)
    assert not ev.plan_ok(_plan(caso, {"nombre": "bloqueos"}), esperado)
    assert not ev.plan_ok(_plan({"nombre": "casos"}), esperado)  # required one missing
    assert not ev.plan_ok(_plan({"nombre": "caso", "codigo": "SIGC-2026-00099"}), esperado)


def test_plan_ok_accepts_any_of_several_valid_readings():
    """«¿Qué está escalado?» is answered by `casos` or by the new `escalamientos`."""
    esperado = {"fuera_de_tema": False, "consultas": [], "una_de": ["casos", "escalamientos"]}
    assert ev.plan_ok(_plan({"nombre": "escalamientos"}), esperado)
    assert ev.plan_ok(_plan({"nombre": "casos", "estado": "escalado"}), esperado)
    assert ev.plan_ok(_plan({"nombre": "casos"}, {"nombre": "escalamientos"}), esperado)
    assert not ev.plan_ok(_plan({"nombre": "plazos"}), esperado)
    assert not ev.plan_ok(_plan({"nombre": "casos"}, {"nombre": "ayer"}), esperado)


def test_a_notice_is_not_judged_as_empty_data():
    """A query that answers with `aviso` (unknown unit, repeated municipio) has no rows, but the
    answer says something: sin_datos is not gated there (the agent sets it itself)."""
    from app.agents.consultor.schema import Respuesta  # noqa: PLC0415

    aviso = [{"consulta": {}, "filas": [], "citas": [], "aviso": "No conozco la unidad «X»."}]
    dice = Respuesta(respuesta="No conozco la unidad «X». ¿Cuál es?", sin_datos=False)
    assert ev.sin_datos_ok(dice, aviso)
    assert not ev.sin_datos_ok(dice, [{"consulta": {}, "filas": [], "citas": []}])


def test_answer_words_are_gated_without_accents():
    from app.agents.consultor.schema import Respuesta  # noqa: PLC0415

    ej = {"debe_decir": ["40", ["departamento", "depto"]], "no_debe_decir": ["Beni"]}
    assert ev.texto_ok(Respuesta(respuesta="Muestro 15 de 40. ¿De qué DEPARTAMENTO?"), ej) == []
    assert ev.texto_ok(Respuesta(respuesta="Hay 15 en Beni."), ej) == [
        "falta: 40", "falta: departamento | depto", "sobra: Beni"
    ]  # fmt: skip
    fila = ev.evaluar_ejemplo(
        _plan({"nombre": "bloqueos"}), Respuesta(respuesta="Hay 15 en Beni."),
        {"id": "x", "esperado": {"fuera_de_tema": False, "consultas": ["bloqueos"]},
         "resultados": RESULTADOS, **ej},
    )  # fmt: skip
    assert fila["texto"] and not ev.pasa([fila])


def test_sample_set_covers_the_new_queries():
    import json  # noqa: PLC0415

    ejemplos = [json.loads(x) for x in (RUTA.parent / "ejemplos_muestra.jsonl").read_text(
        encoding="utf-8").splitlines() if x]  # fmt: skip
    assert len(ejemplos) == 18
    nombres = {
        c for e in ejemplos for c in e["esperado"]["consultas"] + e["esperado"].get("una_de", [])
    }
    assert "escalamientos" in nombres
    assert any("sector" in e["esperado"].get("filtros", {}) for e in ejemplos)
    assert sum(1 for e in ejemplos for r in e["resultados"] if r.get("aviso")) >= 2
    assert any(r.get("total", 0) and r["total"] > len(r["filas"]) for e in ejemplos
               for r in e["resultados"])  # fmt: skip
    for e in ejemplos:  # every plan filter is checkable against the example's own catalogs
        for k, clave in (("departamento", "departamentos"), ("municipio", "municipios"),
                         ("sector", "sectores")):  # fmt: skip
            if k in e["esperado"].get("filtros", {}):
                assert e["esperado"]["filtros"][k] in e["catalogos"][clave], e["id"]


def test_an_empty_set_does_not_pass():
    assert ev.pasa([]) is False
