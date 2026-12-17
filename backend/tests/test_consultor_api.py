import pytest

from app.agents.consultor import agent
from app.core.config import settings
from app.models.base import Rol
from tests.conftest import login
from tests.test_asignacion import _unidad


@pytest.fixture
def encendido(monkeypatch):
    preguntas = []

    async def fake(session, user, pregunta, historial, ahora):
        preguntas.append((pregunta, historial))
        return {"respuesta": "Ok.", "citas": [], "consultas": [], "sin_datos": False,
                "fuera_de_tema": False, "prompt_version": agent.PROMPT_VERSION}  # fmt: skip

    monkeypatch.setattr(settings, "consultor_activo", True)
    monkeypatch.setattr(agent, "responder", fake)
    return preguntas


async def _preguntar(client, user, body):
    await login(client, user.email)
    return await client.post("/api/consultor", json=body)


async def test_409_when_off(client, institucion, make_user, monkeypatch):
    monkeypatch.setattr(settings, "consultor_activo", False)
    r = await _preguntar(client, await make_user(Rol.autoridad), {"pregunta": "¿Bloqueos?"})
    assert r.status_code == 409
    assert "apagado" in r.json()["detail"]


async def test_roles(client, institucion, make_user, encendido):
    unidad = await _unidad(None)
    for rol, esperado in [(Rol.autoridad, 200), (Rol.analista, 200), (Rol.admin, 200),
                          (Rol.entidad, 403), (Rol.consulta, 403)]:  # fmt: skip
        extra = {"entidad_id": unidad.id} if rol == Rol.entidad else {}
        r = await _preguntar(client, await make_user(rol, **extra), {"pregunta": "¿Bloqueos?"})
        assert r.status_code == esperado, rol
    body = {"pregunta": "¿Y ayer?", "historial": [{"rol": "usuario", "texto": "Hola"}]}
    r = await _preguntar(client, await make_user(Rol.autoridad), body)
    assert r.json()["respuesta"] == "Ok."
    assert encendido[-1] == ("¿Y ayer?", [{"rol": "usuario", "texto": "Hola"}])


async def test_pregunta_is_validated(client, institucion, make_user, encendido):
    u = await make_user(Rol.autoridad)
    assert (await _preguntar(client, u, {"pregunta": ""})).status_code == 422
    assert (await _preguntar(client, u, {"pregunta": "x" * 501})).status_code == 422
    for turnos in ([{"rol": "usuario", "texto": "a"}] * 13, [{"rol": "sistema", "texto": "a"}]):
        r = await _preguntar(client, u, {"pregunta": "¿Y?", "historial": turnos})
        assert r.status_code == 422
    assert encendido == []


async def test_429_at_the_monthly_ai_cap(client, institucion, make_user, encendido, monkeypatch):
    """B4-29: the consultor stops at the monthly AI cap, like riesgo and medios."""
    from app.services import gasto_ia  # noqa: PLC0415

    async def agotado(session):
        return False

    monkeypatch.setattr(gasto_ia, "presupuesto_disponible", agotado)
    r = await _preguntar(client, await make_user(Rol.autoridad), {"pregunta": "¿Bloqueos?"})
    # 429, not the 409 of «apagado»: the dock shows this sentence and stays usable next month
    assert r.status_code == 429 and "tope mensual" in r.json()["detail"]
    assert encendido == []


async def test_429_after_the_daily_questions_per_user(
    client, institucion, make_user, encendido, monkeypatch
):
    """B4-29: each user gets CONSULTOR_PREGUNTAS_POR_DIA questions a day (La Paz day)."""
    monkeypatch.setattr(settings, "consultor_preguntas_por_dia", 2)
    u, otro = await make_user(Rol.autoridad), await make_user(Rol.autoridad)
    for esperado in (200, 200, 429):
        r = await _preguntar(client, u, {"pregunta": "¿Bloqueos?"})
        assert r.status_code == esperado
    assert "2 preguntas" in r.json()["detail"]
    assert len(encendido) == 2
    assert (await _preguntar(client, otro, {"pregunta": "¿Bloqueos?"})).status_code == 200
