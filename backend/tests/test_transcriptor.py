"""Handwriting fallback (Álvaro 05/11/2026): when the three local OCR reads fail, the page
images go to the model to be transcribed; if that fails too, the document is kept for a person."""

import uuid

from PIL import Image

from app.agents import llm
from app.agents.transcriptor import agent as transcriptor
from app.agents.transcriptor.schema import Transcripcion
from app.core.db import SessionLocal
from app.models import Documento
from app.services import almacen
from app.services.texto_documento import TextoExtraido


def _png(ruta):
    Image.new("RGB", (2400, 3200), "white").save(ruta)
    return ruta


async def test_the_page_images_go_to_the_model_and_its_text_comes_back(tmp_path, monkeypatch):
    enviados = {}

    async def falso(sistema, usuario, esquema, **kw):
        enviados.update(sistema=sistema, usuario=usuario, agente=kw.get("agente"))
        return llm.Resultado(
            Transcripcion(texto="1. Arreglo del canal de riego", ilegible=False), 1, 10
        )

    monkeypatch.setattr(transcriptor.llm, "completar_json", falso)
    r = await transcriptor.transcribir(_png(tmp_path / "m.png"), "png")
    assert r.metodo == "ia_vision" and r.texto == "1. Arreglo del canal de riego"
    imagenes = [p for p in enviados["usuario"] if p["type"] == "image_url"]
    assert len(imagenes) == 1 and imagenes[0]["image_url"]["url"].startswith("data:image/jpeg")
    assert enviados["agente"] == "transcriptor" and "[ilegible]" in enviados["sistema"]


async def test_an_unreadable_transcription_is_none(tmp_path, monkeypatch):
    async def falso(*a, **kw):
        return llm.Resultado(Transcripcion(texto="", ilegible=True), 1, 10)

    monkeypatch.setattr(transcriptor.llm, "completar_json", falso)
    assert await transcriptor.transcribir(_png(tmp_path / "m.png"), "png") is None


async def _documento(tmp_path, monkeypatch):
    monkeypatch.setattr(almacen.settings, "documentos_dir", str(tmp_path))
    _png(tmp_path / "m.png")
    async with SessionLocal() as s:
        d = Documento(tipo="pliego", archivo_path="m.png", sha256=uuid.uuid4().hex * 2)
        s.add(d)
        await s.commit()
        return d.id


def _ocr_malo(ruta, formato):
    return TextoExtraido("co“unilad Aisa", "ocr", 1, confianza_ocr=39.2)


async def test_an_illegible_ocr_falls_back_to_the_model(tmp_path, monkeypatch):
    doc_id = await _documento(tmp_path, monkeypatch)
    monkeypatch.setattr(almacen, "extraer_texto", _ocr_malo)

    async def bien(ruta, formato):
        return TextoExtraido("Pedimos el canal de riego", "ia_vision", 1)

    monkeypatch.setattr(almacen, "transcribir", bien)
    async with SessionLocal() as s:
        r = await almacen.texto_de(s, await s.get(Documento, doc_id))
        assert r.metodo == "ia_vision" and r.texto == "Pedimos el canal de riego"
        d = await s.get(Documento, doc_id)
        assert d.extraccion["metodo"] == "ia_vision" and d.extraccion["confianza_ocr"] == 39.2


async def test_when_the_model_fails_too_the_ocr_stays_marked_illegible(tmp_path, monkeypatch):
    doc_id = await _documento(tmp_path, monkeypatch)
    monkeypatch.setattr(almacen, "extraer_texto", _ocr_malo)

    async def falla(ruta, formato):
        raise RuntimeError("proveedor caído")

    monkeypatch.setattr(almacen, "transcribir", falla)
    async with SessionLocal() as s:
        r = await almacen.texto_de(s, await s.get(Documento, doc_id))
    assert r.metodo == "ocr" and r.ilegible
    async with SessionLocal() as s:  # stored as read: the next reader gets the same verdict
        guardado = await almacen.texto_de(s, await s.get(Documento, doc_id))
    assert guardado.ilegible
