"""Foto cuadrada de cada grupo de WhatsApp: logo SIGC arriba, sigla debajo."""

import io
from functools import lru_cache
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

from app.core.config import settings

TAM = 640
FONDOS = {
    "admin": (30, 41, 59),
    "autoridades": (127, 29, 29),
    "analistas": (3, 105, 161),
    "vm": (15, 76, 92),
    "ent": (55, 65, 81),
}
_MARGEN = 40


@lru_cache
def _logo() -> Image.Image:
    return Image.open(Path(settings.catalogs_dir) / "logo-sigc.png").convert("RGBA")


def foto_grupo(sigla: str, tipo: str) -> bytes:
    im = Image.new("RGB", (TAM, TAM), FONDOS.get(tipo, FONDOS["ent"]))
    logo = _logo().resize((360, 360), Image.LANCZOS)
    im.paste(logo, ((TAM - 360) // 2, 30), logo)
    draw = ImageDraw.Draw(im)
    tam = 110
    while True:
        fuente = ImageFont.load_default(size=tam)
        ancho = draw.textlength(sigla, font=fuente)
        if ancho <= TAM - 2 * _MARGEN or tam <= 16:
            break
        tam -= 4
    draw.text((TAM / 2, 540), sigla, font=fuente, fill="white", anchor="mm")
    out = io.BytesIO()
    im.save(out, "PNG")
    return out.getvalue()
