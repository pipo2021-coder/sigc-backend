"""Listing parsers for the four source strategies. Each returns [(url, titulo|None, fecha|None)]."""

import html as htmllib
import re
from datetime import UTC, datetime, timedelta
from email.utils import parsedate_to_datetime
from urllib.parse import parse_qsl, quote, unquote, urlencode, urljoin, urlsplit, urlunsplit

from lxml import etree

from app.core.dates import LA_PAZ

Item = tuple[str, str | None, datetime | None]

_TRACKING = ("utm_", "fbclid", "gclid")
# AAAAMMDD between separators in the path (Correo del Sur, Los Tiempos, El Potosí).
_FECHA_PATH = re.compile(r"/(\d{4})(\d{2})(\d{2})[/_-]")


_PUERTO = {"http": 80, "https": 443}


def _host(u) -> tuple[str, int | None]:
    puerto = u.port if u.port != _PUERTO.get(u.scheme) else None  # default port = no port
    return (u.hostname or "").lower().removeprefix("www."), puerto


def mismo_host(url: str, url_base: str) -> bool:
    """http(s) URL on the host and port of `url_base` (a leading www. is tolerated)."""
    u = urlsplit(url)
    try:
        return u.scheme in ("http", "https") and _host(u) == _host(urlsplit(url_base))
    except ValueError:  # a malformed port in a feed is just a foreign URL
        return False


def normalizar_url(url: str) -> str:
    """Canonical form so the same note is the same row: https, lowercase host, no fragment, no
    tracking params, no trailing slash, path percent-encoding unified."""
    p = urlsplit(url.strip())
    query = [
        (k, v)
        for k, v in parse_qsl(p.query, keep_blank_values=True)
        if not k.lower().startswith(_TRACKING)
    ]
    path = quote(unquote(p.path), safe="/:@!$&'()*+,;=~-._")
    if len(path) > 1:
        path = path.rstrip("/") or "/"
    scheme = "https" if p.scheme.lower() == "http" else p.scheme.lower()
    return urlunsplit((scheme, p.netloc.lower(), path, urlencode(query), ""))


def _fecha(valor) -> datetime | None:
    """ISO or RFC 2822; a naive value is Bolivian local time."""
    if valor is None:
        return None
    try:
        texto = str(valor).strip()
        try:
            f = datetime.fromisoformat(texto)
        except ValueError:
            f = parsedate_to_datetime(texto)
    except (ValueError, TypeError):
        return None
    return f.replace(tzinfo=LA_PAZ) if f.tzinfo is None else f.astimezone(UTC)


def _xml(texto: str | bytes):
    try:
        parser = etree.XMLParser(resolve_entities=False, no_network=True)
        if isinstance(texto, str):
            texto = texto.encode()
        # Some CMSs print debug comments or blanks before the prolog, which XML forbids there.
        prolog = texto.find(b"<?xml")
        if prolog > 0:
            texto = texto[prolog:]
        else:
            texto = texto.lstrip()
        # bytes: lxml honours the encoding declared in the prolog
        return etree.fromstring(texto, parser)  # noqa: S320 - entities/network off
    except (etree.XMLSyntaxError, ValueError):
        return None


def es_xml_de(contenido: str | bytes, raiz: str) -> bool:
    """True when the document parses and its root element is `raiz` (garbage pages are not)."""
    nodo = _xml(contenido)
    return nodo is not None and etree.QName(nodo).localname == raiz


def _hijo(nodo, nombre: str) -> str | None:
    h = nodo.find(f"{{*}}{nombre}")
    return h.text.strip() if h is not None and h.text and h.text.strip() else None


def parse_sitemap_news(xml: str | bytes) -> list[Item]:
    raiz = _xml(xml)
    if raiz is None:
        return []
    items = []
    for u in raiz.iter("{*}url"):
        loc = _hijo(u, "loc")
        if not loc:
            continue
        news = u.find("{*}news")
        titulo = _hijo(news, "title") if news is not None else None
        fecha = _hijo(news, "publication_date") if news is not None else None
        items.append((loc, titulo, _fecha(fecha or _hijo(u, "lastmod"))))
    return items


def hijos_sitemap_index(xml: str | bytes, url_base: str, maximo: int = 1) -> list[str]:
    """Child sitemaps of a <sitemapindex> on the source host, newest `lastmod` first."""
    raiz = _xml(xml)
    if raiz is None:
        return []
    hijos = []
    for sm in raiz.iter("{*}sitemap"):
        loc = _hijo(sm, "loc")
        if loc and mismo_host(loc, url_base):
            fecha = _fecha(_hijo(sm, "lastmod"))
            hijos.append((fecha.timestamp() if fecha else 0.0, loc))
    hijos.sort(reverse=True)
    return [loc for _, loc in hijos[:maximo]]


def parse_rss(xml: str | bytes) -> list[Item]:
    raiz = _xml(xml)
    if raiz is None:
        return []
    items = []
    for i in raiz.iter("item"):
        link = _hijo(i, "link")
        if link:
            items.append((link, _hijo(i, "title"), _fecha(_hijo(i, "pubDate"))))
    return items


def parse_wp_json(posts) -> list[Item]:
    if not isinstance(posts, list):
        return []
    items = []
    for p in posts:
        if not isinstance(p, dict) or not isinstance(p.get("link"), str):
            continue
        titulo = p.get("title", {}).get("rendered") if isinstance(p.get("title"), dict) else None
        items.append(
            (p["link"], titulo if isinstance(titulo, str) else None, _fecha(p.get("date")))
        )
    return items


def _fecha_del_path(path: str) -> datetime | None:
    """The path gives only the day: return the end of that Bolivian day (an upper bound), so the
    window drops what is surely old without ever dropping a note published late at night."""
    m = _FECHA_PATH.search(path)
    if not m:
        return None
    try:
        dia = datetime(int(m[1]), int(m[2]), int(m[3]), tzinfo=LA_PAZ)
    except ValueError:
        return None
    return (dia + timedelta(days=1)).astimezone(UTC)


def parse_html_portada(html: str, url_base: str, patron: str | None = None) -> list[Item]:
    """Article links of a front page: same host, and either `patron` matches the path or (no
    pattern) the path carries a date."""
    regex = re.compile(patron) if patron else None
    candidatas = set(re.findall(r'href="([^"]+)"', html.replace("'", '"')))
    candidatas |= set(re.findall(r"https?://[^\"'\s<>\\]+", html))  # links inside JSON islands
    candidatas = {htmllib.unescape(c) for c in candidatas}  # `&amp;` in hrefs
    vistas: dict[str, datetime | None] = {}
    for cruda in sorted(candidatas):
        try:
            u = urlsplit(urljoin(url_base, cruda))
        except ValueError:
            continue
        if not mismo_host(urlunsplit(u), url_base):
            continue
        fecha = _fecha_del_path(u.path)
        if regex is not None:
            if not regex.search(u.path):
                continue
        elif fecha is None:
            continue
        vistas[normalizar_url(urlunsplit(u))] = fecha
    return [(url, None, fecha) for url, fecha in vistas.items()]
