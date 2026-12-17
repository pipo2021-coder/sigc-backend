import io

from PIL import Image

from app.services.foto_grupo import foto_grupo


def _abrir(png: bytes) -> Image.Image:
    return Image.open(io.BytesIO(png))


def test_devuelve_png_640():
    im = _abrir(foto_grupo("SENAVEX", "ent"))
    assert im.format == "PNG"
    assert im.size == (640, 640)


def test_fondo_distinto_por_tipo():
    fondos = {
        t: _abrir(foto_grupo("X", t)).convert("RGB").getpixel((2, 2))
        for t in ("admin", "autoridades", "vm", "ent")
    }
    assert len(set(fondos.values())) == 4


def test_sigla_larga_no_desborda():
    im = _abrir(foto_grupo("UC CNAPE", "ent")).convert("RGB")
    fondo = im.getpixel((2, 2))
    # los bordes laterales de la franja del texto siguen siendo fondo
    for y in range(480, 620, 10):
        assert im.getpixel((2, y)) == fondo
        assert im.getpixel((637, y)) == fondo
