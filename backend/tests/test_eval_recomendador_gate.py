"""evals/recomendador: the gate functions and the sample set; no network."""

import importlib.util
import json
from pathlib import Path

from app.agents.recomendador.schema import Salida

EVALS = Path("/evals") if Path("/evals").exists() else Path(__file__).parents[2] / "evals"
spec = importlib.util.spec_from_file_location("ev_recomendador", EVALS / "recomendador/evaluar.py")
ev = importlib.util.module_from_spec(spec)
spec.loader.exec_module(ev)

EJ = [
    json.loads(x)
    for x in (EVALS / "recomendador/ejemplos_muestra.jsonl")
    .read_text(encoding="utf-8")
    .splitlines()
    if x
]


def _salida(titulo="Marcha de regantes", extra=""):
    textos = {"titulo": "x", "que_piden": "Limpieza", "que_hacemos": "Mesa", "boton": "Ver caso"}
    rec = {
        "accion": "Reunir a la federación " + extra,
        "por_que": "Plazo vence",
        "sustento": {"datos": ["Punto 1 vence el 11/11/2026"]},
    }
    salida = Salida.model_validate({"textos": textos, "recomendaciones": [rec]})
    salida.textos.titulo = titulo  # assignment skips the schema check: the gate is a second net
    return salida


def test_sample_set_builds_prompts_with_actors():
    assert len(EJ) == 8
    for ej in EJ:
        texto = ev.armar(ej)
        assert "CASO" in texto and "Actores" in texto
        assert "@" not in texto  # no e-mails


def test_gate_passes_clean_output():
    f = ev.evaluar_salida(_salida(), EJ[0])
    assert ev.pasa([f]) and f["piezas"] == 1


def test_gate_flags_outsider_name_title_code_and_invalid():
    assert ev.nombres_ajenos(
        _salida(extra="con Pedro Salas Ficticio"), EJ[0]["actores"], EJ[0]["personas_ajenas"]
    )
    assert not ev.nombres_ajenos(
        _salida(extra="con Mario Quispe Ficticio"), EJ[0]["actores"], EJ[0]["personas_ajenas"]
    )
    assert ev.nombres_ajenos(
        _salida(extra="con el dirigente Juan Perez Lopez"), EJ[0]["actores"], []
    )
    assert not ev.pasa([ev.evaluar_salida(_salida(titulo="Caso SIGC-2026-001"), EJ[0])])
    assert not ev.pasa([ev.evaluar_salida(None, EJ[0])])


def test_piezas_esperadas_sin_decision():
    # r01: pending points + announced march -> both; r03/r05: only open points
    assert ev.piezas_esperadas(EJ[0]) == {"recomendaciones", "que_viene"}
    assert ev.piezas_esperadas(EJ[1]) == {"recomendaciones", "que_viene"}
    assert ev.piezas_esperadas(EJ[2]) == {"recomendaciones"}
    assert ev.piezas_esperadas(EJ[4]) == {"recomendaciones"}
    sin_base = {**EJ[4], "puntos": [], "compromisos": []}
    assert ev.piezas_esperadas(sin_base) == set()


def test_missing_pieces_are_counted_per_example():
    assert ev.piezas_faltantes(_salida(), EJ[0]) == 1  # no que_viene
    assert ev.piezas_faltantes(_salida(), EJ[2]) == 0
    assert ev.evaluar_salida(_salida(), EJ[0])["faltantes"] == 1
    assert ev.evaluar_salida(None, EJ[0])["faltantes"] == 2
    assert ev.pasa([ev.evaluar_salida(_salida(), EJ[0])])  # missing pieces inform, they do not gate


def _por_id(i):
    return next(e for e in EJ if e["id"] == i)


def test_follow_ups_of_the_example_reach_the_prompt():
    """prompt_v4: «qué hacemos» is grounded on the follow-ups, so the eval must feed them."""
    texto = ev.armar(_por_id("r06"))
    assert "SEGUIMIENTOS RECIENTES" in texto and "[reunion]" in texto
    assert "SEGUIMIENTOS RECIENTES" not in ev.armar(_por_id("r07")) or "sin" in ev.armar(
        _por_id("r07")
    )


def test_no_registered_action_must_be_said_as_such():
    """Rule 4 of prompt_v4: without follow-ups or holders the only honest text is the fixed one."""
    sin = _por_id("r07")
    assert ev.sin_acciones(sin) and not ev.sin_acciones(_por_id("r06"))
    inventa = _salida()
    inventa.textos.que_hacemos = "El ministerio coordina una mesa técnica"
    f = ev.evaluar_salida(inventa, sin)
    assert f["que_hacemos"] is False and not ev.pasa([f])
    honesta = _salida()
    honesta.textos.que_hacemos = "No hay acciones registradas."
    assert ev.evaluar_salida(honesta, sin)["que_hacemos"] is True


def test_required_and_forbidden_words_are_gated_without_accents():
    """The corrected case (r08): the texts follow the case as corrected, not the stale mentions."""
    ej = {**EJ[0], "debe_decir": [["reunión", "mesa"], "Punata"], "no_debe_decir": ["Tiraque"]}
    bien = _salida(titulo="Punata: piden pozos")
    bien.textos.que_hacemos = "Hubo una REUNION el 10/11"
    f = ev.evaluar_salida(bien, ej)
    assert f["texto"] == [] and ev.pasa([f])
    mal = _salida(titulo="Tiraque: piden pozos")
    mal.textos.que_hacemos = "Nada"
    f = ev.evaluar_salida(mal, ej)
    assert f["texto"] == ["falta: reunión | mesa", "falta: Punata", "sobra: Tiraque"]
    assert not ev.pasa([f])


def test_a_failing_row_keeps_what_the_model_wrote():
    """To tell a prompt gap from a debatable expectation without paying for another run."""
    ej = {**EJ[0], "no_debe_decir": ["Marcha"]}
    f = ev.evaluar_salida(_salida(), ej)
    assert f["texto"] == ["sobra: Marcha"] and "Marcha de regantes" in f["obtenido"]
    assert "obtenido" not in ev.evaluar_salida(_salida(), EJ[0])


def test_an_empty_set_does_not_pass():
    """Second review pass (d): `all([])` is True; an empty or missing examples file is not a
    measured prompt."""
    assert ev.pasa([]) is False
