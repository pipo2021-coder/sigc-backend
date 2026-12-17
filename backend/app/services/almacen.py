"""Content-addressed document store: files on disk, one `Documento` per sha256."""

import asyncio
import hashlib
import logging
import os
import tempfile
from pathlib import Path

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.models import Documento
from app.services.texto_documento import TextoExtraido, detectar_formato, extraer_texto

log = logging.getLogger(__name__)
INTENTOS_RESPALDO = 3  # model attempts per document while the provider is down; then a person


class ArchivoDemasiadoGrande(ValueError):
    pass


def ruta_absoluta(documento: Documento) -> Path:
    return Path(settings.documentos_dir) / documento.archivo_path


def _escribir(destino: Path, contenido: bytes) -> None:
    destino.parent.mkdir(parents=True, exist_ok=True)
    # Same directory + os.replace: readers never see a half-written file.
    fd, tmp = tempfile.mkstemp(dir=destino.parent, suffix=".tmp")
    try:
        with os.fdopen(fd, "xb") as f:
            f.write(contenido)
        os.replace(tmp, destino)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


async def guardar_documento(session: AsyncSession, contenido: bytes, tipo: str) -> Documento:
    if len(contenido) > settings.documento_max_bytes:
        raise ArchivoDemasiadoGrande("El archivo supera 25 MB.")
    formato = detectar_formato(contenido)
    if formato is None:
        raise ValueError("Formato no admitido: use PDF, JPG, PNG, TIF o DOCX.")
    sha = hashlib.sha256(contenido).hexdigest()
    relativa = f"{sha[:2]}/{sha[2:4]}/{sha}.{formato}"
    await asyncio.to_thread(_escribir, Path(settings.documentos_dir) / relativa, contenido)
    await session.execute(
        insert(Documento)
        .values(tipo=tipo, archivo_path=relativa, sha256=sha)
        .on_conflict_do_nothing(index_elements=["sha256"])
    )
    doc = await session.scalar(
        select(Documento).where(Documento.sha256 == sha).execution_options(populate_existing=True)
    )
    if doc.tipo == "borrador" and tipo != "borrador":  # same bytes as a draft: now a real document
        doc.tipo = tipo
    return doc


async def texto_de(session: AsyncSession, documento: Documento) -> TextoExtraido:
    guardado = dict(documento.extraccion or {})
    fallos = guardado.pop("respaldo_fallido", 0)  # model attempts lost to an outage so far
    ruta = ruta_absoluta(documento)
    formato = ruta.suffix.lstrip(".")
    if documento.texto_extraido is not None and guardado:
        r = TextoExtraido(documento.texto_extraido, **guardado)
        if not 0 < fallos < INTENTOS_RESPALDO:
            return r
    else:
        r, fallos = await asyncio.to_thread(extraer_texto, ruta, formato), 0
    if r.ilegible:  # three local reads failed (handwriting): the model reads the page images
        try:
            leido = await transcribir(ruta, formato)
        except Exception as e:  # the OCR stays, marked illegible for a person
            log.warning("transcriptor: falló el respaldo con imágenes", exc_info=True)
            leido, fallos = None, fallos + 1 if _pasajero(e) else 0
        else:
            fallos = 0  # the model answered: its verdict is final
        if leido is not None:
            leido.confianza_ocr, leido.truncado = r.confianza_ocr, r.paginas > leido.paginas
            leido.paginas, r = r.paginas, leido
    documento.texto_extraido = r.texto
    documento.extraccion = {
        "metodo": r.metodo,
        "paginas": r.paginas,
        "truncado": r.truncado,
        "paginas_leidas": r.paginas_leidas,
        "confianza_ocr": r.confianza_ocr,
        **({"respaldo_fallido": fallos} if fallos else {}),
    }
    return r


def _pasajero(e: Exception) -> bool:
    """An outage, worth asking again; a rejection or an image that cannot be rasterized repeats."""
    from app.agents import llm  # noqa: PLC0415 (agents import us)

    permanente = (ValueError, OSError, *llm.PERMANENTES)  # OSError: PIL's unreadable image
    return isinstance(e, ConnectionError | TimeoutError) or not isinstance(e, permanente)


async def transcribir(ruta: Path, formato: str) -> TextoExtraido | None:
    from app.agents.transcriptor.agent import transcribir as _t  # noqa: PLC0415 (agents import us)

    return await _t(ruta, formato)
