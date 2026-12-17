"""evals/evaluador: the seguimiento examples score every point, destination and promise."""

from app.agents.evaluador.agent import armar_usuario_seguimiento
from app.agents.evaluador.schema import EvaluacionSeguimiento
from tests.test_evals_riesgo_parecidos import _filas, _modulo


def _datos(ej, estados, destinatario="organizacion", promesas=None):
    promesas = promesas or {}
    puntos = [
        {"numero": i, "respondido": "x", "estado": e}
        | ({"promesa": {"texto": "Reunión", "fecha": promesas[i], "cita": "reunión"}}
           if i in promesas else {})
        for i, e in enumerate(estados, 1)
    ]  # fmt: skip
    return EvaluacionSeguimiento.model_validate(
        {"puntos": puntos, "resultado": "parcial", "justificacion": "ok", "confianza": 0.9,
         "destinatario": destinatario},
        context={"n": len(ej["puntos"])},
    )  # fmt: skip


def test_seguimiento_examples_score_points_destination_and_promise():
    ev = _modulo("evaluador")
    filas = {e["id"]: e for e in _filas("evaluador")}
    san = filas["s03_restauracion_san_ignacio"]
    bien = ev._seguimiento(san, _datos(san, san["esperado_puntos"], promesas={2: "2026-11-19"}))
    assert bien["ok"] and bien["destinatario_ok"] and bien["promesas_ok"]
    otra = ev._seguimiento(san, _datos(san, san["esperado_puntos"], promesas={2: "2026-12-31"}))
    assert otra["ok"] and not otra["promesas_ok"]
    assert not ev._seguimiento(san, _datos(san, ["no_trata", "atendido", "no_trata"]))["ok"]
    botadero = filas["s02_inspeccion_botadero"]  # a list accepts any of its destinations
    assert ev._seguimiento(botadero, _datos(botadero, botadero["esperado_puntos"], "otro"))[
        "destinatario_ok"
    ]


def test_the_eval_sends_what_production_sends():
    puntos = [{"demanda_id": 1, "texto": "Taller"}, {"compromiso_id": 2, "texto": "Reunión"}]
    msg = armar_usuario_seguimiento(puntos, "La nota.")
    assert "1. [demanda] Taller\n2. [compromiso] Reunión" in msg
    assert msg.endswith("EL DOCUMENTO:\nLa nota.")
