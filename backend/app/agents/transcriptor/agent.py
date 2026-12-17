"""Handwriting fallback (Álvaro 05/11/2026): when the three local OCR reads of a scan fail
(texto_documento.CONFIANZA_MINIMA), its page images go to the model to be transcribed. This is the
one place where an image leaves the server, and only for a scan the OCR could not read."""

import asyncio
import base64
import io
import tempfile
import time
from pathlib import Path

from PIL import Image

from app.agents import llm
from app.services.texto_documento import TextoExtraido, _run

from .schema import Transcripcion

AGENTE = "transcriptor"
PROMPT_VERSION = "prompt_v1"
PROMPT = (Path(__file__).parent / f"{PROMPT_VERSION}.md").read_text(encoding="utf-8")
MAX_PAGINAS = 5  # a handwritten pliego is short; more pages cost more than they add
LADO = 1600  # longest side sent, in pixels: enough for handwriting, small enough to be cheap


def _jpeg(img: Image.Image) -> str:
    img = img.convert("RGB")
    img.thumbnail((LADO, LADO))
    buf = io.BytesIO()
    img.save(buf, "JPEG", quality=85)
    return "data:image/jpeg;base64," + base64.b64encode(buf.getvalue()).decode()


def _paginas(ruta: Path, formato: str) -> list[str]:
    if formato != "pdf":
        with Image.open(ruta) as img:
            return [_jpeg(img)]
    with tempfile.TemporaryDirectory() as tmp:
        cmd = ["pdftoppm", "-r", "150", "-png", "-f", "1", "-l", str(MAX_PAGINAS)]
        _run([*cmd, str(ruta), f"{tmp}/p"], time.monotonic() + 120)
        salida = []
        for png in sorted(Path(tmp).glob("p-*.png")):
            with Image.open(png) as img:
                salida.append(_jpeg(img))
        return salida


async def transcribir(ruta: Path, formato: str) -> TextoExtraido | None:
    """The model's transcription, or None when it calls the pages unreadable or does not
    validate. Provider errors propagate: the caller keeps the OCR and marks it illegible."""
    paginas = await asyncio.to_thread(_paginas, ruta, formato)
    contenido = [{"type": "text", "text": f"Documento de {len(paginas)} página(s):"}] + [
        {"type": "image_url", "image_url": {"url": url}} for url in paginas
    ]
    res = await llm.completar_json(PROMPT, contenido, Transcripcion, agente=AGENTE)
    if res.datos is None or res.datos.ilegible or not res.datos.texto.strip():
        return None
    return TextoExtraido(res.datos.texto.strip(), "ia_vision", len(paginas))
