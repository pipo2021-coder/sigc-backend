import logging
from datetime import timedelta

import pytest
from sqlalchemy import text

from app.agents import llm
from app.agents.consultor import agent
from app.agents.consultor.schema import Cita, Plan
from app.core.db import SessionLocal
from app.models import Usuario
from app.models.base import Rol
from tests.test_consultor_consultas import _cargo, _munis
from tests.test_urgencias import AHORA, HOY, _add, _caso, _dem, _ev


@pytest.fixture
def modelo(monkeypatch):
    """Fake completar_json: returns `plan` for the Plan call and `resp` for the answer call."""
    llamadas = []

    def usar(plan, resp=None):
        async def fake(sistema, usuario, esquema, *, contexto=None, **kw):
            llamadas.append({"esquema": esquema, "usuario": usuario, "contexto": contexto, **kw})
            datos = plan if esquema is Plan else resp
            if isinstance(datos, Exception):
                raise datos
            if datos is None:
                return llm.Resultado(None, 2, 10, "no validó")
            return llm.Resultado(esquema.model_validate(datos, context=contexto), 1, 10, None, 5, 5)

        monkeypatch.setattr(llm, "completar_json", fake)
        return llamadas

    return usar


async def _responder(user, pregunta="¿Qué bloqueos hay?", historial=()):
    async with SessionLocal() as s:
        return await agent.responder(s, user, pregunta, list(historial), AHORA)


async def _bloqueo_potosi(institucion):
    [potosi] = await _munis("Potosí")
    caso = await _caso(institucion)
    ev = _ev(institucion, caso, inicio=AHORA - timedelta(hours=3), municipio_ine=potosi.codigo_ine)
    await _add(ev)
    return caso, ev


async def test_two_calls_run_the_planned_queries_and_keep_only_known_citas(
    institucion, make_user, modelo
):
    caso, ev = await _bloqueo_potosi(institucion)
    llamadas = modelo(
        {"consultas": [{"nombre": "bloqueos", "departamento": "potosi"}]},
        {"respuesta": "Hay un bloqueo en Potosí.",
         "citas": [{"tipo": "bloqueo", "id": str(ev.id)}, {"tipo": "caso", "id": "x"}]},
    )  # fmt: skip
    r = await _responder(await make_user(Rol.autoridad))
    assert len(llamadas) == 2
    assert "Potosí" in llamadas[0]["contexto"]["departamentos"]
    assert r["citas"] == [{"tipo": "bloqueo", "id": str(ev.id), "codigo": caso.codigo}]
    assert r["consultas"][0]["nombre"] == "bloqueos"
    assert r["consultas"][0]["departamento"] == "Potosí"
    assert (r["sin_datos"], r["fuera_de_tema"], r["prompt_version"]) == (False, False, "prompt_v3")
    assert str(ev.id) in llamadas[1]["usuario"]
    assert all(x["timeout_seconds"] <= agent.TIMEOUT_S for x in llamadas)


async def test_citas_outside_query_results_are_dropped(institucion, make_user, modelo):
    caso, ev = await _bloqueo_potosi(institucion)
    modelo(
        {"consultas": [{"nombre": "bloqueos", "departamento": "Potosí"}]},
        {"respuesta": "Sí.", "citas": [{"tipo": "caso", "id": "x", "codigo": "SIGC-2026-99999"},
                                       {"tipo": "bloqueo", "id": str(ev.id)},
                                       {"tipo": "bloqueo", "id": str(ev.id)}]},
    )  # fmt: skip
    r = await _responder(await make_user(Rol.autoridad))
    assert [c["id"] for c in r["citas"]] == [str(ev.id)]


async def test_fuera_de_tema_skips_the_second_call(institucion, make_user, modelo):
    llamadas = modelo({"fuera_de_tema": True})
    r = await _responder(await make_user(Rol.autoridad), "¿Quién ganó el partido?")
    assert len(llamadas) == 1
    assert r["fuera_de_tema"] is True and r["consultas"] == [] and r["citas"] == []
    assert r["respuesta"] == (
        "Solo puedo responder sobre los casos, bloqueos y plazos de su institución."
    )


async def test_invalid_plan_returns_sin_datos(institucion, make_user, modelo):
    llamadas = modelo(None)
    r = await _responder(await make_user(Rol.autoridad))
    assert len(llamadas) == 1
    assert r["sin_datos"] is True and r["fuera_de_tema"] is False
    assert r["respuesta"] == "No pude entender la pregunta. Pruebe con otra formulación."


async def test_invalid_answer_says_no_tengo_ese_dato(institucion, make_user, modelo):
    modelo({"consultas": [{"nombre": "bloqueos"}]}, None)
    r = await _responder(await make_user(Rol.autoridad))
    assert (r["respuesta"], r["sin_datos"]) == ("No tengo ese dato.", True)


async def test_empty_results_are_sin_datos_even_if_the_model_says_otherwise(
    institucion, make_user, modelo
):
    modelo({"consultas": [{"nombre": "caso", "codigo": "SIGC-2026-99999"}]}, {"respuesta": "Hay."})
    r = await _responder(await make_user(Rol.autoridad))
    assert r["sin_datos"] is True


async def test_a_failing_query_is_skipped_and_the_next_one_still_runs(
    institucion, make_user, modelo, monkeypatch
):
    caso, ev = await _bloqueo_potosi(institucion)
    real = agent.ejecutar

    async def a_veces_roto(session, user, c, ahora):
        if c.nombre == "ayer":
            await session.execute(text("select 1/0"))  # aborts the transaction
        return await real(session, user, c, ahora)

    monkeypatch.setattr(agent, "ejecutar", a_veces_roto)
    llamadas = modelo(
        {"consultas": [{"nombre": "ayer"}, {"nombre": "bloqueos", "departamento": "Potosí"}]},
        {"respuesta": "Un bloqueo.", "citas": [{"tipo": "bloqueo", "id": str(ev.id)}]},
    )
    creado = await make_user(Rol.autoridad)
    async with SessionLocal() as s:
        u = await s.get(Usuario, creado.id)  # attached, like the request's user
        r = await agent.responder(s, u, "¿Qué pasó?", [], AHORA)
    assert len(llamadas) == 2 and str(ev.id) in llamadas[1]["usuario"]
    assert r["sin_datos"] is False and [c["id"] for c in r["citas"]] == [str(ev.id)]


@pytest.mark.parametrize("cual", ["plan", "respuesta"])
async def test_model_errors_degrade_to_a_fixed_message_and_are_logged(
    institucion, make_user, modelo, caplog, cual
):
    caplog.set_level(logging.INFO, logger="sigc.agents.consultor")
    error = TimeoutError("proveedor caído")
    plan = error if cual == "plan" else {"consultas": [{"nombre": "bloqueos"}]}
    modelo(plan, error)
    r = await _responder(await make_user(Rol.autoridad))
    assert r["respuesta"] == "El consultor no está disponible ahora. Intente en unos minutos."
    assert r["sin_datos"] is True and r["citas"] == []
    [rec] = [x for x in caplog.records if x.getMessage().startswith("consultor {")]
    assert '"error": true' in rec.getMessage()


async def test_autoridad_results_have_no_phones(institucion, make_user, modelo):
    caso = await _caso(institucion)
    await _add(_cargo(institucion), _dem(caso, HOY - timedelta(days=1)))
    llamadas = modelo(
        {"consultas": [{"nombre": "caso", "codigo": caso.codigo}]}, {"respuesta": "Lo tiene Luis."}
    )
    await _responder(await make_user(Rol.autoridad), f"¿Quién tiene el {caso.codigo}?")
    assert "Luis" in llamadas[1]["usuario"]
    assert '"700"' not in llamadas[1]["usuario"]  # quoted: a uuid may hold the digits


async def test_history_is_capped_to_six_turns():
    historial = [{"rol": "usuario" if i % 2 else "consultor", "texto": f"turno {i}"}
                 for i in range(10)]  # fmt: skip
    texto = agent.armar_plan_usuario("¿Y hoy?", historial, HOY, {"departamentos": ["Potosí"],
                                     "municipios": ["Llallagua", "Uyuni"]})  # fmt: skip
    assert "turno 3" not in texto and all(f"turno {i}" in texto for i in range(4, 10))
    assert "Consultor: turno 4" in texto and "Usuario: turno 5" in texto
    assert "09/11/2026" in texto and "Potosí" in texto and "Llallagua" not in texto
    assert texto.rstrip().endswith("Pregunta: ¿Y hoy?")


def test_respuesta_prompt_is_capped():
    filas = [{"texto": "x" * 1000, "n": i} for i in range(15)]
    resultados = [{"consulta": {"nombre": "casos"}, "filas": filas, "citas": []}] * 4
    texto = agent.armar_respuesta_usuario("¿Cuántos?", [], resultados, HOY)
    assert len(texto) < 40_000 and '"n": 7' in texto and '"n": 8' not in texto
    assert "primeras 8 filas" in texto


def test_cut_rows_lose_their_citas_and_huge_rows_still_fit():
    filas = [{"id": f"id-{i:02d}", "texto": "x" * 1000} for i in range(15)]
    citas = [{"tipo": "bloqueo", "id": f"id-{i:02d}", "codigo": None} for i in range(15)]
    resultados = [{"consulta": {"nombre": "bloqueos"}, "filas": filas, "citas": citas}] * 4
    texto = agent.armar_respuesta_usuario("¿Cuántos?", [], resultados, HOY)
    assert "id-07" in texto and "id-08" not in texto
    vistos = agent._recortar(resultados)[1]
    pedidas = [Cita(tipo="bloqueo", id="id-03"), Cita(tipo="bloqueo", id="id-12")]
    assert [c["id"] for c in agent.filtrar_citas(pedidas, vistos)] == ["id-03"]

    enormes = [{"consulta": {"nombre": "caso"}, "filas": [{"id": "k", "texto": "y" * 30_000}] * 3,
                "citas": [{"tipo": "caso", "id": "k", "codigo": None}]}] * 2  # fmt: skip
    datos, vistos, _ = agent._recortar(enormes)
    assert len(datos) <= agent.MAX_JSON and sum(len(r["filas"]) for r in vistos) == 1


async def test_log_line_carries_question_and_queries(institucion, make_user, modelo, caplog):
    caplog.set_level(logging.INFO, logger="sigc.agents.consultor")
    caso = await _caso(institucion)
    await _add(_cargo(institucion), _dem(caso, HOY - timedelta(days=1)))
    modelo({"consultas": [{"nombre": "caso", "codigo": caso.codigo}]}, {"respuesta": "Sí."})
    await _responder(await make_user(Rol.analista), "¿Quién lo tiene?")
    [rec] = [r for r in caplog.records if r.name == "sigc.agents.consultor"]
    msg = rec.getMessage()
    assert '"consultas"' in msg and "¿Quién lo tiene?" in msg and '"tokens": 20' in msg
    assert '"700"' not in msg and '"filas"' not in msg


async def test_both_calls_label_their_spend(institucion, make_user, modelo):
    """B4-29: gasto_ia attributes every consultor call to `consultor`."""
    await _bloqueo_potosi(institucion)
    llamadas = modelo({"consultas": [{"nombre": "bloqueos"}]}, {"respuesta": "Hay uno."})
    await _responder(await make_user(Rol.autoridad))
    assert [c["agente"] for c in llamadas] == ["consultor", "consultor"]


async def test_answer_carries_the_ai_mark(institucion, make_user, modelo):
    """B4-30: `ia` is true when the model wrote the answer, false for the fixed messages."""
    await _bloqueo_potosi(institucion)
    modelo({"consultas": [{"nombre": "bloqueos"}]}, {"respuesta": "Hay uno."})
    assert (await _responder(await make_user(Rol.autoridad)))["ia"] is True
    modelo({"fuera_de_tema": True})
    assert (await _responder(await make_user(Rol.autoridad)))["ia"] is False
    modelo(TimeoutError("caído"))
    assert (await _responder(await make_user(Rol.autoridad)))["ia"] is False


def test_prompts_v3_describe_the_new_queries_and_totals():
    """B4-26/B4-30: new versions (old files kept); every answer says which versions wrote it."""
    assert (agent.PROMPT_VERSION, agent.PROMPT_RESPUESTA_VERSION) == (
        "prompt_v3",
        "prompt_respuesta_v2",
    )
    for clave in ("`escalamientos`", "`sector`", "48 horas", "alerta de conflicto", "departamento"):
        assert clave in agent.PROMPT_PLAN, clave
    for clave in ("`total`", "`aviso`", "15 de 40"):
        assert clave in agent.PROMPT_RESPUESTA, clave
    assert (agent._DIR / "prompt_v2.md").exists() and (
        agent._DIR / "prompt_respuesta_v1.md"
    ).exists()


async def test_answer_names_both_prompt_versions(institucion, make_user, modelo):
    modelo({"fuera_de_tema": True})
    r = await _responder(await make_user(Rol.autoridad))
    assert r["prompt_respuesta_version"] == agent.PROMPT_RESPUESTA_VERSION
