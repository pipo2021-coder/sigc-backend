"""Article text extraction (trafilatura). No image requirement."""

import re
from datetime import UTC, datetime

import trafilatura
from lxml import html as lxml_html

from app.core.dates import LA_PAZ


def _fecha(html: str, doc) -> datetime | None:
    # Prefer the full timestamp of the meta tag; trafilatura only guarantees the day.
    try:
        tree = lxml_html.fromstring(html)
        meta = tree.xpath('//meta[@property="article:published_time"]/@content')
        crudo = meta[0] if meta else getattr(doc, "date", None)
    except (ValueError, lxml_html.etree.ParserError):
        crudo = getattr(doc, "date", None)
    if not crudo:
        return None
    try:
        f = datetime.fromisoformat(crudo.strip())
    except ValueError:
        return None
    return f.replace(tzinfo=LA_PAZ) if f.tzinfo is None else f.astimezone(UTC)


def _imagen(html: str, doc) -> str | None:
    crudo = getattr(doc, "image", None)
    if not crudo:
        try:
            meta = lxml_html.fromstring(html).xpath('//meta[@property="og:image"]/@content')
            crudo = meta[0] if meta else None
        except (ValueError, lxml_html.etree.ParserError):
            crudo = None
    crudo = (crudo or "").strip()
    return crudo if crudo.startswith(("http://", "https://")) and len(crudo) <= 1000 else None


def extraer(html: str, url: str) -> tuple[str | None, str | None, datetime | None, str | None]:
    """(titulo, cuerpo, fecha, imagen); any of them None when the page does not give it."""
    doc = trafilatura.bare_extraction(html, url=url, with_metadata=True, favor_precision=True)
    if doc is None:
        return None, None, None, None
    titulo = re.sub(r"\s+", " ", doc.title or "").strip() or None
    cuerpo = (doc.text or "").strip() or None
    return titulo, cuerpo, _fecha(html, doc), _imagen(html, doc)
