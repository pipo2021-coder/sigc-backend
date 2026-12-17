import asyncio
import io
from pathlib import Path

import pytest
from PIL import Image
from sqlalchemy import delete, func, select

from app.core.config import settings
from app.core.db import SessionLocal
from app.models import Documento
from app.services.almacen import guardar_documento, texto_de


def _png(color: int = 255) -> bytes:
    b = io.BytesIO()
    Image.new("L", (200, 100), color).save(b, "PNG")
    return b.getvalue()


@pytest.fixture(autouse=True)
def dir_tmp(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "documentos_dir", str(tmp_path))


async def test_guardar_es_idempotente_por_sha256(tmp_path):
    contenido = _png(250)
    async with SessionLocal() as s:
        a = await guardar_documento(s, contenido, "pliego")
        await s.flush()
        b = await guardar_documento(s, contenido, "pliego")
        assert a.id == b.id
        q = select(func.count()).select_from(Documento).where(Documento.sha256 == a.sha256)
        n = await s.scalar(q)
        assert n == 1
        assert not Path(a.archivo_path).is_absolute()
        assert (tmp_path / a.archivo_path).read_bytes() == contenido
        assert a.archivo_path.count("/") == 2
        await s.execute(delete(Documento).where(Documento.id == a.id))
        await s.commit()


async def test_rechaza_grande_y_formato_invalido():
    async with SessionLocal() as s:
        with pytest.raises(ValueError, match="25 MB"):
            await guardar_documento(s, b"%PDF" + b"0" * settings.documento_max_bytes, "pliego")
        with pytest.raises(ValueError, match="Formato no admitido"):
            await guardar_documento(s, b"MZ\x90\x00", "pliego")


async def test_texto_de_guarda_y_no_reextrae(monkeypatch):
    async with SessionLocal() as s:
        d = await guardar_documento(s, _png(251), "pliego")
        await s.flush()
        r = await texto_de(s, d)
        assert d.texto_extraido == r.texto
        d.texto_extraido = "ya extraído"
        r2 = await texto_de(s, d)
        assert r2.texto == "ya extraído"
        await s.rollback()


async def test_texto_de_conserva_metadatos_en_cache(tmp_path):
    from tests.test_texto_documento import _pdf_con_texto

    async with SessionLocal() as s:
        d = await guardar_documento(s, _pdf_con_texto(), "pliego")
        await s.flush()
        r1 = await texto_de(s, d)
        r2 = await texto_de(s, d)
        assert r1.metodo == r2.metodo == "pdf_texto"
        assert (r1.paginas, r1.truncado) == (r2.paginas, r2.truncado) == (1, False)
        await s.rollback()


async def test_guardados_concurrentes_dejan_una_fila():
    contenido = _png(249)

    async def guardar():
        async with SessionLocal() as s:
            d = await guardar_documento(s, contenido, "pliego")
            await s.commit()
            return d.id

    a, b = await asyncio.gather(guardar(), guardar())
    assert a == b
    async with SessionLocal() as s:
        await s.execute(delete(Documento).where(Documento.id == a))
        await s.commit()


async def test_guardar_sube_el_tipo_de_un_borrador_pero_no_lo_baja():
    contenido = _png(249)
    async with SessionLocal() as s:
        a = await guardar_documento(s, contenido, "borrador")
        await s.flush()
        b = await guardar_documento(s, contenido, "respuesta")
        assert b.id == a.id and b.tipo == "respuesta"
        c = await guardar_documento(s, contenido, "borrador")
        assert c.tipo == "respuesta"
        await s.rollback()
