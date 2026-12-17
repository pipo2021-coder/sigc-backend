from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from pydantic import BaseModel

from app.agents.llm import completar_json, extraer_telefonos, quitar_contactos

TEXTO = "Juan Pérez cel. 71234567, ofic. 2-2441234 y otra vez 71234567; correo jp@org.bo"


def test_extraer_telefonos_en_orden_sin_repetir():
    # Phones stay on the server for the case contact; e-mails and amounts are not phones.
    assert extraer_telefonos(TEXTO + " Bs 7.500.000") == ["71234567", "2-2441234"]


def test_quitar_contactos_borra_telefonos():  # outgoing notices only; agents read the full text
    limpio = quitar_contactos(TEXTO)
    assert "71234567" not in limpio and "2441234" not in limpio


def test_parsear_unwraps_a_code_fence_only():
    import pytest
    from pydantic import BaseModel, ValidationError

    from app.agents.llm import parsear

    class X(BaseModel):
        a: int

    assert parsear('```json\n{"a": 1}\n```', X).a == 1
    assert parsear('{"a": 2}', X).a == 2
    with pytest.raises(ValidationError):
        parsear('Aquí va: {"a": 3}', X)  # prose around the object is not accepted


class _Esq(BaseModel):
    ok: bool


async def _mensajes_enviados(usuario, **kw):
    resp = SimpleNamespace(
        usage=SimpleNamespace(prompt_tokens=1, completion_tokens=1, total_tokens=2),
        choices=[SimpleNamespace(message=SimpleNamespace(content='{"ok": true}'))],
    )
    with (
        patch("litellm.acompletion", AsyncMock(return_value=resp)) as m,
        patch("app.services.gasto_ia.registrar", AsyncMock()),
    ):
        await completar_json("s", usuario, _Esq, **kw)
    return m.call_args.kwargs["messages"]


async def test_cache_hasta_splits_the_user_message():
    msgs = await _mensajes_enviados("FIJO\n\nMedio: X", cache_hasta="\n\nMedio: ")
    assert msgs[0]["content"] == "s"
    assert msgs[1]["content"][0] == {
        "type": "text",
        "text": "FIJO",
        "cache_control": {"type": "ephemeral"},
    }
    assert msgs[1]["content"][1] == {"type": "text", "text": "Medio: X"}


async def test_cache_hasta_absent_leaves_the_message_alone():
    msgs = await _mensajes_enviados("sin marcador", cache_hasta="\n\nMedio: ")
    assert msgs[1]["content"] == "sin marcador"
    partes = [{"type": "text", "text": "a\n\nMedio: b"}]
    msgs = await _mensajes_enviados(partes, cache_hasta="\n\nMedio: ")
    assert msgs[1]["content"] == partes
