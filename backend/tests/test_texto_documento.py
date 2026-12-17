import io
import zipfile

import pytest
from PIL import Image, ImageDraw, ImageFont

from app.core.config import settings
from app.services.texto_documento import ExtraccionFallida, detectar_formato, extraer_texto

TEXTO = "PLIEGO PETITORIO 1. AGUA POTABLE"


def _imagen() -> Image.Image:
    img = Image.new("L", (1600, 300), 255)
    fuente = ImageFont.load_default(size=70)
    ImageDraw.Draw(img).text((40, 100), TEXTO, fill=0, font=fuente)
    return img


def _pdf_con_texto() -> bytes:
    flujo = b"BT /F1 18 Tf 50 700 Td (PLIEGO PETITORIO 1. AGUA POTABLE y saneamiento basico) Tj ET"
    objs = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Contents 4 0 R "
        b"/Resources << /Font << /F1 5 0 R >> >> >>",
        b"<< /Length %d >>\nstream\n" % len(flujo) + flujo + b"\nendstream",
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
    ]
    out = b"%PDF-1.4\n"
    offsets = []
    for i, o in enumerate(objs, 1):
        offsets.append(len(out))
        out += b"%d 0 obj\n" % i + o + b"\nendobj\n"
    xref = len(out)
    out += b"xref\n0 %d\n0000000000 65535 f \n" % (len(objs) + 1)
    for off in offsets:
        out += b"%010d 00000 n \n" % off
    out += b"trailer\n<< /Size %d /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF\n" % (len(objs) + 1, xref)
    return out


def _bytes(img: Image.Image, fmt: str, **kw) -> bytes:
    b = io.BytesIO()
    img.save(b, fmt, **kw)
    return b.getvalue()


def test_detectar_formato():
    assert detectar_formato(_pdf_con_texto()) == "pdf"
    assert detectar_formato(b"\xff\xd8\xff\xe0abc") == "jpg"
    assert detectar_formato(_bytes(_imagen(), "PNG")) == "png"
    assert detectar_formato(_bytes(_imagen(), "TIFF")) == "tif"
    assert detectar_formato(b"MM\x00*rest") == "tif"
    assert detectar_formato(b"MZ\x90\x00\x03") is None
    assert detectar_formato(b"PK\x03\x04") is None  # ZIP without word/document.xml


def test_pdf_con_texto(tmp_path):
    ruta = tmp_path / "a.pdf"
    ruta.write_bytes(_pdf_con_texto())
    r = extraer_texto(ruta, "pdf")
    assert r.metodo == "pdf_texto"
    assert "pliego" in r.texto.lower()
    assert r.paginas == 1 and not r.truncado


def test_png_ocr(tmp_path):
    ruta = tmp_path / "a.png"
    ruta.write_bytes(_bytes(_imagen(), "PNG"))
    r = extraer_texto(ruta, "png")
    assert r.metodo == "ocr"
    assert "pliego" in r.texto.lower()


def test_docx(tmp_path):
    ruta = tmp_path / "a.docx"
    with zipfile.ZipFile(ruta, "w") as z:
        z.writestr(
            "word/document.xml",
            "<w:document><w:body><w:p><w:r><w:t>Acta de reunión AGUA</w:t></w:r></w:p>"
            "</w:body></w:document>",
        )
    r = extraer_texto(ruta, "docx")
    assert r.metodo == "docx"
    assert "agua" in r.texto.lower()


def test_pdf_escaneado_truncado(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "ocr_max_paginas", 1)
    ruta = tmp_path / "e.pdf"
    ruta.write_bytes(_bytes(_imagen(), "PDF", save_all=True, append_images=[_imagen()]))
    r = extraer_texto(ruta, "pdf")
    assert r.metodo == "ocr"
    assert r.truncado and r.paginas == 2 and r.paginas_leidas == 1
    assert "pliego" in r.texto.lower()


def test_imagen_corrupta(tmp_path):
    ruta = tmp_path / "x.png"
    ruta.write_bytes(b"not an image")
    with pytest.raises(ValueError):
        extraer_texto(ruta, "png")


def test_docx_bomba(tmp_path):
    ruta = tmp_path / "b.docx"
    with zipfile.ZipFile(ruta, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("word/document.xml", b"<w:p>" + b"a" * (21 * 1024 * 1024))
    with pytest.raises(ValueError, match="DOCX es demasiado grande"):
        extraer_texto(ruta, "docx")


def test_imagen_gigante(tmp_path):
    ruta = tmp_path / "g.png"
    Image.new("1", (8000, 6000), 1).save(ruta)
    with pytest.raises(ValueError, match="demasiado grande"):
        extraer_texto(ruta, "png")


def test_presupuesto_agotado(tmp_path):
    ruta = tmp_path / "a.png"
    ruta.write_bytes(_bytes(_imagen(), "PNG"))
    with pytest.raises(ExtraccionFallida, match="tiempo"):
        extraer_texto(ruta, "png", presupuesto=0)


def test_docx_conserva_saltos(tmp_path):
    ruta = tmp_path / "s.docx"
    with zipfile.ZipFile(ruta, "w") as z:
        z.writestr(
            "word/document.xml",
            "<w:p><w:r><w:t>uno</w:t><w:tab/><w:t>dos</w:t><w:br/><w:t>tres</w:t></w:r></w:p>",
        )
    assert extraer_texto(ruta, "docx").texto == "uno\tdos\ntres"


def test_bomba_de_descompresion_es_extraccion_fallida(tmp_path, monkeypatch):
    ruta = tmp_path / "a.png"
    ruta.write_bytes(_bytes(_imagen(), "PNG"))
    monkeypatch.setattr(Image, "MAX_IMAGE_PIXELS", 10)
    monkeypatch.setattr(
        "warnings.warn",
        lambda *a, **k: (_ for _ in ()).throw(Image.DecompressionBombError("bomba")),
    )
    with pytest.raises(ExtraccionFallida):
        extraer_texto(ruta, "png")


def test_docx_corrupto_es_extraccion_fallida(tmp_path):
    ruta = tmp_path / "c.docx"
    with zipfile.ZipFile(ruta, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("word/document.xml", b"<w:p>" + b"hola mundo " * 200)
    datos = bytearray(ruta.read_bytes())
    datos[60] ^= 0xFF  # inside the compressed stream of document.xml
    ruta.write_bytes(bytes(datos))
    with pytest.raises(ExtraccionFallida):
        extraer_texto(ruta, "docx")


def test_docx_sin_document_xml_es_extraccion_fallida(tmp_path):
    ruta = tmp_path / "d.docx"
    with zipfile.ZipFile(ruta, "w") as z:
        z.writestr("otro.xml", "x")
    with pytest.raises(ExtraccionFallida):
        extraer_texto(ruta, "docx")


def test_ocr_suma_texto_suelto_de_sellos(tmp_path, monkeypatch):
    from app.services import texto_documento

    def falso(args, limite):
        if "11" in args:  # sparse pass: picks up the seal text the normal pass misses
            return "PLIEGO PETITORIO\nFEDERACION SINDICAL UNICA\nSECRETARIO EJECUTIVO\n"
        return _tsv([["PLIEGO", "PETITORIO"], ["1.", "Agua", "potable"]], 90)

    monkeypatch.setattr(texto_documento, "_run", falso)
    ruta = tmp_path / "s.png"
    ruta.write_bytes(_bytes(_imagen(), "PNG"))
    texto = extraer_texto(ruta, "png").texto
    principal, sueltos = texto.split("[SELLOS Y TEXTO SUELTO]")
    assert "1. Agua potable" in principal
    assert "FEDERACION SINDICAL UNICA" in sueltos and "SECRETARIO EJECUTIVO" in sueltos
    assert "PLIEGO PETITORIO" not in sueltos  # already read by the normal pass


def test_each_ocr_runs_on_one_thread(monkeypatch):
    """Simulacro 05/11/2026: 13 scans at once timed out (each tesseract took every core, ten
    worker processes); 8 OCRs in parallel took 39 s with threads, 2 s with one each."""
    import subprocess

    from app.services import texto_documento as td

    vistos = []

    def run(args, **kw):
        vistos.append(kw.get("env", {}).get("OMP_THREAD_LIMIT"))
        return subprocess.CompletedProcess(args, 0, b"texto", b"")

    monkeypatch.setattr(td.subprocess, "run", run)
    assert td._run(["tesseract", "x.png", "stdout"], td.time.monotonic() + 10) == "texto"
    assert vistos == ["1"]


def _tsv(lineas: list[list[str]], conf: float, par: int = 1) -> str:
    """Tesseract's TSV for `lineas` of words, every word at `conf`."""
    cab = "level page_num block_num par_num line_num word_num left top width height conf text"
    filas = [cab.replace(" ", "\t")]
    for n, palabras in enumerate(lineas, 1):
        linea = ["4", "1", "1", str(par), str(n), "0", "0", "0", "0", "0", "-1", ""]
        filas.append("\t".join(linea))
        for i, w in enumerate(palabras, 1):
            fila = ["5", "1", "1", str(par), str(n), str(i), "0", "0", "0", "0", str(conf), w]
            filas.append("\t".join(fila))
    return "\n".join(filas) + "\n"


def test_tsv_gives_the_text_and_the_mean_word_confidence():
    from app.services.texto_documento import _de_tsv

    texto, conf, n = _de_tsv(_tsv([["Señor", "Ministro"], ["Presente.-"]], 80.5))
    assert texto == "Señor Ministro\nPresente.-" and conf == 80.5 and n == 3


def test_a_poor_ocr_is_tried_twice_more_and_keeps_the_best(tmp_path, monkeypatch):
    """Simulacro 05/11/2026, handwriting: real CÓDICE scans read at 73-95 mean confidence, a
    handwritten pliego at 39. Below 60 the scan is tried again prepared, then as one block."""
    from app.services import texto_documento

    intentos = []

    def falso(args, limite):
        if "11" in args:
            return ""
        intentos.append(args)
        return _tsv([[f"intento{len(intentos)}"]], {1: 30, 2: 45, 3: 41}[len(intentos)])

    monkeypatch.setattr(texto_documento, "_run", falso)
    ruta = tmp_path / "m.png"
    ruta.write_bytes(_bytes(_imagen(), "PNG"))
    r = extraer_texto(ruta, "png")
    assert len(intentos) == 3 and "6" in intentos[2]  # the third reads it as one block
    assert r.texto == "intento2" and r.confianza_ocr == 45 and r.ilegible


def test_a_good_ocr_is_read_once(tmp_path, monkeypatch):
    from app.services import texto_documento

    intentos = []

    def falso(args, limite):
        if "11" in args:
            return ""
        intentos.append(args)
        return _tsv([["Pliego"]], 88)

    monkeypatch.setattr(texto_documento, "_run", falso)
    ruta = tmp_path / "b.png"
    ruta.write_bytes(_bytes(_imagen(), "PNG"))
    r = extraer_texto(ruta, "png")
    assert len(intentos) == 1 and r.confianza_ocr == 88 and not r.ilegible


def test_a_blank_scan_is_not_illegible(tmp_path, monkeypatch):
    from app.services import texto_documento

    monkeypatch.setattr(
        texto_documento, "_run", lambda args, limite: "" if "11" in args else _tsv([], 0)
    )
    ruta = tmp_path / "blanco.png"
    ruta.write_bytes(_bytes(_imagen(), "PNG"))
    r = extraer_texto(ruta, "png")
    assert r.confianza_ocr is None and not r.ilegible
