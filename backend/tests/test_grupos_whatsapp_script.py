import json
import logging

import httpx
import pytest
from sqlalchemy import select

from app.core.db import SessionLocal
from app.integrations.whatsapp import WhatsApp
from app.models.grupo_whatsapp import GrupoWhatsapp
from scripts.grupos_whatsapp import crear_grupos

NUMERO = "59170000000"


pytestmark = pytest.mark.usefixtures("grupos_limpios")


def _evolution(falla_en: str | None = None, foto_falla: bool = False):
    llamadas: list[httpx.Request] = []

    def handler(req: httpx.Request) -> httpx.Response:
        llamadas.append(req)
        if "group/create" in req.url.path:
            subject = json.loads(req.content)["subject"]
            if falla_en and falla_en in subject:
                return httpx.Response(400)
            return httpx.Response(200, json={"id": f"{abs(hash(subject))}@g.us"})
        if "updateGroupPicture" in req.url.path:
            return httpx.Response(500 if foto_falla else 200, json={})
        if "fetchAllGroups" in req.url.path:
            return httpx.Response(200, json=[])
        return httpx.Response(404)

    return WhatsApp(transport=httpx.MockTransport(handler)), llamadas


async def _correr(wa, **kw):
    async with SessionLocal() as s:
        res = await crear_grupos(s, wa, NUMERO, pausa=0, **{"dry_run": False, **kw})
        await s.commit()
    return res


async def _jids():
    async with SessionLocal() as s:
        return [j for j in (await s.scalars(select(GrupoWhatsapp.jid))).all() if j]


async def test_crea_los_21_guarda_jid_y_sube_foto():
    wa, llamadas = _evolution()
    res = await _correr(wa)
    assert res == {"creados": 21, "omitidos": 0, "fallidos": 0}
    assert len(await _jids()) == 21
    creates = [r for r in llamadas if "group/create" in r.url.path]
    assert len(creates) == 21
    assert json.loads(creates[0].content)["participants"] == [NUMERO]
    assert len([r for r in llamadas if "updateGroupPicture" in r.url.path]) == 21


async def test_segunda_corrida_no_duplica():
    wa, _ = _evolution()
    await _correr(wa)
    wa2, llamadas = _evolution()
    assert await _correr(wa2) == {"creados": 0, "omitidos": 21, "fallidos": 0}
    assert not any("group/create" in r.url.path for r in llamadas)


async def test_dry_run_no_llama_ni_escribe():
    wa, llamadas = _evolution()
    res = await _correr(wa, dry_run=True)
    assert res["creados"] == 21
    assert llamadas == []
    assert await _jids() == []


async def test_un_grupo_falla_y_los_demas_se_crean():
    wa, _ = _evolution(falla_en="SENAVEX")
    res = await _correr(wa)
    assert res == {"creados": 20, "omitidos": 0, "fallidos": 1}
    assert len(await _jids()) == 20


async def test_foto_falla_el_grupo_queda_registrado(caplog):
    wa, _ = _evolution(foto_falla=True)
    with caplog.at_level(logging.WARNING):
        res = await _correr(wa)
    assert res["creados"] == 21
    assert len(await _jids()) == 21
    assert "foto" in caplog.text.lower()
    assert NUMERO not in caplog.text
