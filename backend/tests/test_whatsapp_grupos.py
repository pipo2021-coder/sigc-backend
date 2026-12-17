import base64
import json

import httpx
import pytest

from app.core.config import settings
from app.integrations.whatsapp import WhatsApp, WhatsAppError


@pytest.fixture(autouse=True)
def _evolution(monkeypatch):
    monkeypatch.setattr(settings, "evolution_api_url", "http://evo")
    monkeypatch.setattr(settings, "evolution_instance_name", "Bots")
    monkeypatch.setattr(settings, "evolution_api_key", "k")


def _wa(handler):
    return WhatsApp(transport=httpx.MockTransport(handler))


async def test_crear_grupo_envia_cuerpo_y_devuelve_jid():
    vistos = []

    def handler(req: httpx.Request):
        vistos.append(req)
        return httpx.Response(200, json={"id": "1203@g.us", "subject": "SIGC · X"})

    jid = await _wa(handler).crear_grupo("SIGC · X", ["59170000000"])
    assert jid == "1203@g.us"
    assert vistos[0].url.path == "/group/create/Bots"
    assert json.loads(vistos[0].content) == {"subject": "SIGC · X", "participants": ["59170000000"]}


async def test_poner_foto_manda_base64_y_query_groupjid():
    vistos = []

    def handler(req: httpx.Request):
        vistos.append(req)
        return httpx.Response(200, json={"update": "success"})

    await _wa(handler).poner_foto("1203@g.us", b"\x89PNGdata")
    assert vistos[0].url.path == "/group/updateGroupPicture/Bots"
    assert vistos[0].url.params["groupJid"] == "1203@g.us"
    assert base64.b64decode(json.loads(vistos[0].content)["image"]) == b"\x89PNGdata"


async def test_listar_grupos_mapea_jid_a_nombre():
    def handler(req: httpx.Request):
        assert req.url.params["getParticipants"] == "false"
        return httpx.Response(
            200, json=[{"id": "1@g.us", "subject": "A"}, {"id": "2@g.us", "subject": "B"}]
        )

    assert await _wa(handler).listar_grupos() == {"1@g.us": "A", "2@g.us": "B"}


async def test_error_de_evolution_no_filtra_el_numero():
    def handler(req: httpx.Request):
        return httpx.Response(400, json={"message": "59170000000 invalid"})

    with pytest.raises(WhatsAppError) as e:
        await _wa(handler).crear_grupo("X", ["59170000000"])
    assert str(e.value) == "Evolution respondió 400"
