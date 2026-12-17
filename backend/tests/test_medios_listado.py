import json
import re
from datetime import UTC, datetime
from pathlib import Path

from app.integrations.medios.articulo import extraer
from app.integrations.medios.listado import (
    es_xml_de,
    mismo_host,
    normalizar_url,
    parse_html_portada,
    parse_rss,
    parse_sitemap_news,
    parse_wp_json,
)

FX = Path(__file__).parent / "fixtures" / "medios"


def fx(nombre: str) -> str:
    return (FX / nombre).read_text(encoding="utf-8")


def test_sitemap_news_fixture():
    items = parse_sitemap_news(fx("eldeber-sitemap-news.xml"))
    assert items
    assert all(u.startswith("http") for u, _, _ in items)
    assert any(t for _, t, _ in items)
    assert any(isinstance(f, datetime) for _, _, f in items)


def test_sitemap_news_garbage_and_single_url():
    assert parse_sitemap_news("<html>no soy un sitemap</html>") == []
    assert parse_sitemap_news("not xml at all &&& <<<") == []
    xml = (
        '<?xml version="1.0"?><urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">'
        "<url><loc>https://ejemplo.bo/nota-1</loc></url></urlset>"
    )
    assert parse_sitemap_news(xml) == [("https://ejemplo.bo/nota-1", None, None)]


def test_rss_fixtures():
    for archivo in ("opinion-rss.xml", "erbol-rss.xml"):
        items = parse_rss(fx(archivo))
        assert items and all(re.match(r"https?://", u) for u, _, _ in items)
    assert parse_rss("<urlset></urlset>") == []
    assert parse_rss("not xml at all &&& <<<") == []


def test_wp_json_fixture():
    items = parse_wp_json(json.loads(fx("abi-wp-json.json")))
    assert items and all(re.match(r"https?://", u) for u, _, _ in items)
    assert parse_wp_json({"code": "rest_forbidden"}) == []


def test_html_portada_fixtures():
    for archivo, base in (
        ("correodelsur-portada.html", "https://correodelsur.com"),
        ("lostiempos-portada.html", "https://www.lostiempos.com"),
    ):
        items = parse_html_portada(fx(archivo), base)
        assert items
        host = base.split("//")[1].replace(".", r"\.")
        for url, _, fecha in items:
            assert re.match(rf"https://{host}/.+/\d{{8}}[/_-]", url)
            assert fecha is not None


def test_html_portada_rules():
    html = (
        '<a href="https://otrositio.bo/x/20260101/nota">x</a>'
        "<a href='/seccion/20260101/mi-nota?utm_source=fb'>a</a>"
        '<a href="/seccion/20260101/mi-nota#comentarios">b</a>'
        '<a href="/seccion/20260101/mi-nota">c</a>'
    )
    # end of the Bolivian day (UTC-4) as the upper bound of the path date
    assert parse_html_portada(html, "https://medio.bo") == [
        ("https://medio.bo/seccion/20260101/mi-nota", None, datetime(2026, 1, 2, 4, tzinfo=UTC))
    ]
    assert parse_html_portada('<a href="/seccion/politica">a</a>', "https://medio.bo") == []
    assert parse_html_portada('<a href="/nota/12345678xyz">a</a>', "https://medio.bo") == []
    potosi = parse_html_portada(
        '<a href="/local/20260729_impulsan-estudio.html">a</a>', "https://elpotosi.net"
    )
    assert potosi[0][2] == datetime(2026, 7, 30, 4, tzinfo=UTC)


def test_html_portada_patron_enlace_accepts_undated_links():
    html = '<a href="/nacional/una-nota-con-titulo-largo-sin-fecha">a</a><a href="/nacional">b</a>'
    items = parse_html_portada(html, "https://erbol.com.bo", r"^/[a-z]+/[^/]{20,}")
    assert items == [
        ("https://erbol.com.bo/nacional/una-nota-con-titulo-largo-sin-fecha", None, None)
    ]


def test_normalizar_url_equivalent_forms():
    base = "https://medio.bo/pa%C3%ADs/nota-x"
    for variante in (
        "http://medio.bo/pa%C3%ADs/nota-x",
        "https://medio.bo/país/nota-x/",
        "https://MEDIO.bo/pa%c3%ads/nota-x?utm_source=a#f",
    ):
        assert normalizar_url(variante) == base, variante
    assert normalizar_url("https://medio.bo/") == "https://medio.bo/"


def test_html_portada_unescapes_hrefs():
    items = parse_html_portada(
        '<a href="/s/20260101/nota?id=1&amp;pag=2">a</a>', "https://medio.bo"
    )
    assert items[0][0] == "https://medio.bo/s/20260101/nota?id=1&pag=2"


def test_normalizar_url():
    assert (
        normalizar_url("HTTPS://WWW.Medio.BO/Nota-X?utm_source=a&id=7&fbclid=z&gclid=1#frag")
        == "https://www.medio.bo/Nota-X?id=7"
    )
    assert normalizar_url("https://medio.bo/a?utm_medium=x") == "https://medio.bo/a"


def test_extractor_three_fixtures():
    for archivo in ("articulo-abi.html", "articulo-eldeber.html", "articulo-lostiempos.html"):
        titulo, cuerpo, _, _ = extraer(fx(archivo), "https://medio.bo/nota")
        assert titulo, archivo
        assert cuerpo and len(cuerpo) > 300, archivo


def test_extractor_garbage():
    assert extraer("<html><body></body></html>", "https://medio.bo/x")[1] is None


def test_mismo_host_compares_the_port():
    assert mismo_host("https://a.bo/x", "https://www.a.bo")
    assert mismo_host("https://a.bo:443/x", "https://a.bo")  # default port is the same
    assert mismo_host("http://a.bo:80/x", "https://a.bo")
    assert not mismo_host("https://a.bo:8443/x", "https://a.bo")
    assert not mismo_host("http://a.bo:8080/x", "http://a.bo")
    assert mismo_host("https://a.bo:8443/x", "https://a.bo:8443")
    assert not mismo_host("https://a.bo:abc/x", "https://a.bo")


def test_rss_with_html_comments_before_the_prolog():
    """El Alteño (Drupal theme debug) prints comments and blanks before <?xml ...?>."""
    xml = (
        "  <!-- THEME DEBUG -->\n<!-- BEGIN OUTPUT -->\n"
        '<?xml version="1.0" encoding="utf-8"?><rss version="2.0"><channel>'
        "<item><title>Bloqueo</title><link>https://ejemplo.bo/nota</link></item>"
        "</channel></rss>"
    )
    assert es_xml_de(xml, "rss")
    assert [u for u, _, _ in parse_rss(xml)] == ["https://ejemplo.bo/nota"]
