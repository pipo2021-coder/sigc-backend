"""Text extraction from stored documents: PDF text layer, OCR for scans/images, DOCX."""

import io
import os
import re
import subprocess
import tempfile
import time
import zipfile
import zlib
from dataclasses import dataclass
from html.parser import HTMLParser
from pathlib import Path
from typing import Literal

from PIL import Image, ImageOps

from app.core.config import settings

MIN_CARACTERES_POR_PAGINA = 50
# Mean Tesseract word confidence under which a scan is not read (simulacro 05/11/2026: real
# CÓDICE scans 73-95, a handwritten pliego 39); it is tried twice more, then left to the model.
CONFIANZA_MINIMA = 60
TIMEOUT = 120
PRESUPUESTO = 300  # seconds for all subprocesses of one extraction
MAX_DOCX_XML = 20 * 1024 * 1024
MAX_MEGAPIXELES = 40


class ExtraccionFallida(ValueError):
    """The extraction tools failed on this file (timeout, budget, bomb): it will fail again."""


@dataclass
class TextoExtraido:
    texto: str
    metodo: Literal["pdf_texto", "ocr", "docx", "ia_vision"]
    paginas: int
    truncado: bool = False
    paginas_leidas: int | None = None  # pages actually OCR'd; defaults to all (older rows lack it)
    confianza_ocr: float | None = None  # mean OCR word confidence (older rows lack it)

    def __post_init__(self):
        if self.paginas_leidas is None:
            self.paginas_leidas = self.paginas

    @property
    def ilegible(self) -> bool:
        """An OCR the three local attempts could not read (handwriting, a bad photo)."""
        return (
            self.metodo == "ocr"
            and self.confianza_ocr is not None
            and (self.confianza_ocr < CONFIANZA_MINIMA)
        )


def detectar_formato(contenido: bytes) -> str | None:
    if contenido.startswith(b"%PDF"):
        return "pdf"
    if contenido.startswith(b"\xff\xd8\xff"):
        return "jpg"
    if contenido.startswith(b"\x89PNG"):
        return "png"
    if contenido.startswith((b"II*\x00", b"MM\x00*")):
        return "tif"
    if contenido.startswith(b"PK"):
        try:
            with zipfile.ZipFile(io.BytesIO(contenido)) as z:
                if "word/document.xml" in z.namelist():
                    return "docx"
        except zipfile.BadZipFile:
            return None
    return None


# One thread per tesseract: the worker already runs one process per core, and tesseract's own
# threads oversubscribe the CPU under load (8 OCRs in parallel: 39 s with them, 2 s without).
_ENV = {**os.environ, "OMP_THREAD_LIMIT": "1"}


def _run(args: list[str], limite: float) -> str:
    restante = limite - time.monotonic()
    if restante <= 0:
        raise ExtraccionFallida("Se agotó el tiempo de extracción del documento.")
    try:
        r = subprocess.run(  # noqa: S603
            args, capture_output=True, timeout=min(TIMEOUT, restante), check=False, env=_ENV
        )
    except subprocess.TimeoutExpired as e:
        raise ExtraccionFallida(f"{args[0]} excedió el tiempo límite") from e
    if r.returncode != 0:
        raise ExtraccionFallida(f"{args[0]} falló: {r.stderr.decode(errors='replace')[:300]}")
    return r.stdout.decode(errors="replace")


SUELTO = "[SELLOS Y TEXTO SUELTO]"


def _de_tsv(tsv: str) -> tuple[str, float, int]:
    """(text, mean word confidence, words) from Tesseract's TSV: one line per text line, a
    blank line between paragraphs."""
    lineas: list[str] = []
    actual, clave_linea, clave_par, confs = [], None, None, []
    for fila in tsv.splitlines()[1:]:
        c = fila.split("\t")
        if len(c) < 12 or c[0] != "5" or not c[11].strip():
            continue
        par, linea = (c[2], c[3]), (c[2], c[3], c[4])
        if linea != clave_linea and actual:
            lineas.append(" ".join(actual))
            actual = []
            if par != clave_par:
                lineas.append("")
        clave_linea, clave_par = linea, par
        actual.append(c[11].strip())
        confs.append(float(c[10]))
    if actual:
        lineas.append(" ".join(actual))
    media = round(sum(confs) / len(confs), 1) if confs else 0.0
    return "\n".join(lineas).strip(), media, len(confs)


def _leer(imagen: Path, limite: float, psm: str | None = None) -> tuple[str, float, int]:
    extra = ["--psm", psm] if psm else []
    return _de_tsv(_run(["tesseract", str(imagen), "stdout", "-l", "spa", *extra, "tsv"], limite))


def _preparar(imagen: Path, destino: Path) -> Path:
    """Grey, contrast stretched, enlarged and binarised: what helps faint ink and phone photos."""
    with Image.open(imagen) as img:
        g = ImageOps.autocontrast(ImageOps.grayscale(img), cutoff=2)
        if max(g.size) < 3000:
            g = g.resize((int(g.width * 1.5), int(g.height * 1.5)), Image.LANCZOS)
        g.point(lambda v: 255 if v > 150 else 0).save(destino)
    return destino


def _ocr(imagen: Path, limite: float) -> tuple[str, float, int]:
    """Up to three local reads, the first good one wins, else the best: as is; prepared
    (`_preparar`); prepared as one block of text. Then a sparse pass (--psm 11) for seals and
    stamps the layout pass skips; only the lines not read yet are appended, under SUELTO. All
    local (no image leaves the server)."""
    mejor = _leer(imagen, limite)
    if mejor[1] < CONFIANZA_MINIMA:
        with tempfile.TemporaryDirectory() as tmp:
            prep = _preparar(imagen, Path(tmp) / "prep.png")
            for psm in (None, "6"):
                mejor = max(mejor, _leer(prep, limite, psm), key=lambda x: x[1])
                if mejor[1] >= CONFIANZA_MINIMA:
                    break
    texto, conf, n = mejor
    return _con_sueltos(texto, _run(_disperso(imagen), limite)), conf, n


def _disperso(imagen: Path) -> list[str]:
    return ["tesseract", str(imagen), "stdout", "-l", "spa", "--psm", "11"]


def _con_sueltos(texto: str, disperso: str) -> str:
    leido = {" ".join(x.lower().split()) for x in texto.splitlines()}
    nuevas = []
    for linea in disperso.splitlines():
        clave = " ".join(linea.lower().split())
        if len(clave) >= 3 and clave not in leido:
            leido.add(clave)
            nuevas.append(linea.strip())
    return f"{texto.rstrip()}\n\n{SUELTO}\n" + "\n".join(nuevas) if nuevas else texto


class _DocxTexto(HTMLParser):
    def __init__(self):
        super().__init__()
        self.partes: list[str] = []
        self._en_t = False

    def handle_starttag(self, tag, attrs):
        self._en_t = tag == "w:t"
        if tag == "w:tab":
            self.partes.append("\t")
        elif tag == "w:br":
            self.partes.append("\n")

    def handle_endtag(self, tag):
        if tag == "w:t":
            self._en_t = False
        elif tag == "w:p":
            self.partes.append("\n")

    def handle_data(self, data):
        if self._en_t:
            self.partes.append(data)


def _docx(ruta: Path) -> TextoExtraido:
    try:
        with zipfile.ZipFile(ruta) as z:
            if z.getinfo("word/document.xml").file_size > MAX_DOCX_XML:
                raise ValueError("El documento DOCX es demasiado grande.")
            xml = z.read("word/document.xml").decode("utf-8", errors="replace")
    except (zipfile.BadZipFile, zlib.error, KeyError, UnicodeDecodeError) as e:
        raise ExtraccionFallida("El documento DOCX está dañado.") from e
    p = _DocxTexto()
    p.feed(xml)
    return TextoExtraido("".join(p.partes).strip(), "docx", 1)


def _pdf(ruta: Path, limite: float) -> TextoExtraido:
    info = _run(["pdfinfo", str(ruta)], limite)
    m = re.search(r"^Pages:\s+(\d+)", info, re.M)
    paginas = int(m.group(1)) if m else 1
    texto = _run(["pdftotext", "-layout", str(ruta), "-"], limite)
    if len(texto.strip()) >= MIN_CARACTERES_POR_PAGINA * paginas:
        return TextoExtraido(texto.strip(), "pdf_texto", paginas)
    hasta = min(paginas, settings.ocr_max_paginas)
    with tempfile.TemporaryDirectory() as tmp:
        cmd = ["pdftoppm", "-scale-to", "3000", "-gray", "-png", "-f", "1", "-l", str(hasta)]
        _run([*cmd, str(ruta), f"{tmp}/p"], limite)
        leidas = [_ocr(img, limite) for img in sorted(Path(tmp).glob("p-*.png"))]
    return TextoExtraido(
        "\n\n".join(t.strip() for t, _, _ in leidas), "ocr", paginas, paginas > hasta, hasta,
        _media(leidas),
    )  # fmt: skip


def _media(leidas: list[tuple[str, float, int]]) -> float | None:
    """Document confidence: the pages' means weighted by their words. None when no word was
    read at all: a blank scan is not illegible, it has nothing to transcribe."""
    palabras = sum(n for _, _, n in leidas)
    return round(sum(c * n for _, c, n in leidas) / palabras, 1) if palabras else None


def extraer_texto(ruta: Path, formato: str, presupuesto: float = PRESUPUESTO) -> TextoExtraido:
    limite = time.monotonic() + presupuesto
    if formato == "pdf":
        return _pdf(ruta, limite)
    if formato == "docx":
        return _docx(ruta)
    try:
        with Image.open(ruta) as img:
            ancho, alto = img.size
    except (OSError, Image.DecompressionBombError) as e:
        raise ExtraccionFallida("La imagen no es válida.") from e
    if ancho * alto > MAX_MEGAPIXELES * 1_000_000:
        raise ValueError("La imagen es demasiado grande.")
    texto, conf, n = _ocr(ruta, limite)
    return TextoExtraido(texto.strip(), "ocr", 1, confianza_ocr=_media([(texto, conf, n)]))
