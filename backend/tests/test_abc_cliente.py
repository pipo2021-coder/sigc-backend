import json
from pathlib import Path

import httpx
import pytest

from app.integrations.abc import cliente
from app.integrations.abc.cliente import AbcError

FIX = Path(__file__).parent / "fixtures" / "abc"


def _fx(name):
    return json.loads((FIX / name).read_text())


def _http(handler) -> httpx.AsyncClient:
    return httpx.AsyncClient(base_url="http://abc.test", transport=httpx.MockTransport(handler))


async def test_estado_reads_session_and_age():
    http = _http(lambda r: httpx.Response(200, json=_fx("status_ok.json")))
    e = await cliente.estado(http)
    assert e.sesion_valida is True
    assert e.antiguedad_s == 412
    assert e.error is None


async def test_estado_expired_session():
    http = _http(lambda r: httpx.Response(200, json=_fx("status_vencida.json")))
    e = await cliente.estado(http)
    assert e.sesion_valida is False
    assert e.antiguedad_s == 5400


async def test_eventos_keeps_only_social_conflict():
    rows = _fx("eventos_e.json")
    rows.append({"id_registro": 1, "estado": {"codigo_estado": "B"}})
    seen = {}

    def handler(r):
        seen["q"] = dict(r.url.params)
        return httpx.Response(200, json=rows)

    out = await cliente.eventos_conflicto(_http(handler))
    assert seen["q"] == {"codigo_estado": "E"}
    assert [e["id_registro"] for e in out] == [184464, 184501]


async def test_http_error_raises_without_token(monkeypatch):
    monkeypatch.setattr(cliente.settings, "abc_api_token", "secreto")
    monkeypatch.setattr(cliente.settings, "abc_api_url", "http://abc.test")
    async with cliente.abrir() as http:
        http._transport = httpx.MockTransport(lambda r: httpx.Response(401, json={}))
        assert http.headers["Authorization"] == "Bearer secreto"
        with pytest.raises(AbcError) as exc:
            await cliente.estado(http)
    assert "secreto" not in str(exc.value)


async def test_invalid_json_raises():
    http = _http(lambda r: httpx.Response(200, content=b"<html>"))
    with pytest.raises(AbcError):
        await cliente.estado(http)


async def test_geojson_returns_layer():
    http = _http(lambda r: httpx.Response(200, json={"type": "FeatureCollection", "features": []}))
    assert (await cliente.geojson(http, "capas/red-vial"))["type"] == "FeatureCollection"


@pytest.mark.parametrize(
    "body", [{"session": "ok", "data": {}}, {"session": {"valid": True}, "data": [1]}]
)
async def test_estado_with_unexpected_shape_raises(body):
    http = _http(lambda r: httpx.Response(200, json=body))
    with pytest.raises(AbcError):
        await cliente.estado(http)


def test_malformed_url_raises_abc_error(monkeypatch):
    monkeypatch.setattr(cliente.settings, "abc_api_url", "http://abc:notaport")
    with pytest.raises(AbcError):
        cliente.abrir()


async def test_invalid_url_on_request_raises_abc_error():
    def boom(r):
        raise httpx.InvalidURL("bad")

    with pytest.raises(AbcError):
        await cliente.estado(_http(boom))
