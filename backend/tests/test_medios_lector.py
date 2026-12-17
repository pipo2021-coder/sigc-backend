import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import pytest
from sqlalchemy import select

from app.core.config import settings
from app.core.db import SessionLocal
from app.integrations.medios import lector
from app.models.medios import EstadoNoticia, FuenteMedio, Noticia

FX = Path(__file__).parent / "fixtures" / "medios"
AHORA = datetime(2026, 7, 29, 12, 0, tzinfo=UTC)
ARTICULO = (FX / "articulo-eldeber.html").read_text(encoding="utf-8")


@pytest.fixture(autouse=True)
def sin_fecha_del_articulo(monkeypatch):
    # The fixture article carries its real (old) date: the window is tested with the listing's.
    real = lector.extraer
    monkeypatch.setattr(
        lector, "extraer", lambda html, url: (*real(html, url)[:2], None, real(html, url)[3])
    )


async def sin_pausa(_):
    return None


def sitemap(urls: list[tuple[str, str]]) -> str:
    filas = "".join(
        f"<url><loc>{u}</loc><news:news><news:title>T</news:title>"
        f"<news:publication_date>{f}</news:publication_date></news:news></url>"
        for u, f in urls
    )
    return (
        '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9" '
        f'xmlns:news="http://www.google.com/schemas/sitemap-news/0.9">{filas}</urlset>'
    )


class Sitio:
    """MockTransport: listing XML at /sitemap, the fixture article elsewhere; records requests."""

    def __init__(self, listado: str | None = None, caidos: tuple[str, ...] = ()):
        self.listado, self.caidos, self.pedidas = listado, caidos, []

    def __call__(self, req: httpx.Request) -> httpx.Response:
        self.pedidas.append(str(req.url))
        if any(c in str(req.url) for c in self.caidos):
            return httpx.Response(404)
        if req.url.path == "/sitemap":
            return httpx.Response(200, text=self.listado or "")
        return httpx.Response(200, text=ARTICULO)

    def client(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(transport=httpx.MockTransport(self))


async def nueva_fuente(host: str | None = None) -> FuenteMedio:
    host = host or f"m{uuid.uuid4().hex[:8]}.test"
    async with SessionLocal() as s:
        f = FuenteMedio(
            nombre=host,
            url_base=f"https://{host}",
            estrategia="sitemap-news",
            url_listado=f"https://{host}/sitemap",
        )
        s.add(f)
        await s.commit()
        return f


async def noticias(fuente_id) -> dict[str, Noticia]:
    async with SessionLocal() as s:
        rows = (await s.scalars(select(Noticia).where(Noticia.fuente_id == fuente_id))).all()
        return {n.url: n for n in rows}


async def test_stores_new_and_does_not_refetch_known():
    f = await nueva_fuente()
    h = f.url_base
    sitio = Sitio(sitemap([(f"{h}/a?utm_source=x#c", "2026-07-29T11:00:00Z")]))
    async with SessionLocal() as s, sitio.client() as c:
        assert await lector.leer_fuente(s, f, c, AHORA, sin_pausa) == 1
        await s.commit()
    n = (await noticias(f.id))[f"{h}/a"]  # tracking stripped before the unique check
    assert n.estado == EstadoNoticia.nueva and n.titulo and len(n.cuerpo) > 300
    assert n.imagen_url.startswith("https://pxcdn.eldeber.com.bo/")
    sitio.pedidas.clear()
    async with SessionLocal() as s, sitio.client() as c:
        assert await lector.leer_fuente(s, f, c, AHORA, sin_pausa) == 0
    assert sitio.pedidas == [f"{h}/sitemap"]


async def test_window_drops_old_items_and_keeps_undated():
    f = await nueva_fuente()
    h = f.url_base
    sitio = Sitio(
        sitemap([(f"{h}/vieja", "2026-07-28T00:00:00Z"), (f"{h}/reciente", "2026-07-29T10:00:00Z")])
    )
    async with SessionLocal() as s, sitio.client() as c:
        await lector.leer_fuente(s, f, c, AHORA, sin_pausa)
        await s.commit()
    assert f"{h}/vieja" not in await noticias(f.id)
    assert f"{h}/vieja" not in " ".join(sitio.pedidas)
    assert f"{h}/reciente" in await noticias(f.id)


async def test_article_real_date_out_of_window_is_stored_as_discarded(monkeypatch):
    f = await nueva_fuente()
    url = f"{f.url_base}/sin-fecha"
    monkeypatch.setattr(
        lector,
        "extraer",
        lambda html, u: ("Titulo", "x" * 400, datetime(2026, 7, 1, tzinfo=UTC), None),
    )
    sitio = Sitio(sitemap([(url, "2026-07-29T11:00:00Z")]))
    async with SessionLocal() as s, sitio.client() as c:
        assert await lector.leer_fuente(s, f, c, AHORA, sin_pausa) == 0
        await s.commit()
    assert (await noticias(f.id))[url].estado == EstadoNoticia.descartada_filtro


async def test_cap_per_run(monkeypatch):
    monkeypatch.setattr(settings, "medios_max_por_corrida", 3)
    f = await nueva_fuente()
    sitio = Sitio(sitemap([(f"{f.url_base}/n{i}", "2026-07-29T11:00:00Z") for i in range(10)]))
    async with SessionLocal() as s, sitio.client() as c:
        assert await lector.leer_fuente(s, f, c, AHORA, sin_pausa) == 3
        await s.commit()
    assert len(await noticias(f.id)) == 3


def test_default_cap_is_30():
    assert settings.medios_max_por_corrida == 30


async def test_failing_article_is_recorded_and_not_retried():
    f = await nueva_fuente()
    h = f.url_base
    sitio = Sitio(
        sitemap([(f"{h}/rota", "2026-07-29T11:00:00Z"), (f"{h}/buena", "2026-07-29T11:00:00Z")]),
        caidos=("/rota",),
    )
    async with SessionLocal() as s, sitio.client() as c:
        assert await lector.leer_fuente(s, f, c, AHORA, sin_pausa) == 1
        await s.commit()
    ns = await noticias(f.id)
    assert ns[f"{h}/rota"].estado == EstadoNoticia.error_extraccion
    assert ns[f"{h}/buena"].estado == EstadoNoticia.nueva


async def test_failing_source_sets_error_next_runs_and_success_clears(monkeypatch):
    mala = await nueva_fuente()
    buena = await nueva_fuente()
    # only this test's two sources take part
    async with SessionLocal() as s:
        previas = {}
        for otra in await s.scalars(
            select(FuenteMedio).where(FuenteMedio.id.not_in([mala.id, buena.id]))
        ):
            previas[otra.id] = otra.activa
            otra.activa = False
        await s.commit()
    try:
        listados = {
            mala.url_listado: httpx.Response(500),
            buena.url_listado: httpx.Response(
                200, text=sitemap([(f"{buena.url_base}/x", "2026-07-29T11:00:00Z")])
            ),
        }

        def handler(req):
            return listados.get(str(req.url)) or httpx.Response(200, text=ARTICULO)

        async def correr():
            async with (
                SessionLocal() as s,
                httpx.AsyncClient(transport=httpx.MockTransport(handler)) as c,
            ):
                return await lector.leer_todas(s, c, AHORA, sin_pausa)

        res = await correr()
        assert res[buena.nombre] == 1 and mala.nombre not in res
        async with SessionLocal() as s:
            b = await s.get(FuenteMedio, buena.id)
            assert b.ultima_lectura == AHORA and b.notas_ultima_lectura == 1
            assert (await s.get(FuenteMedio, mala.id)).ultima_lectura is None
            assert "500" in (await s.get(FuenteMedio, mala.id)).ultimo_error
            assert (await s.get(FuenteMedio, buena.id)).ultimo_error is None
        listados[mala.url_listado] = httpx.Response(200, text=sitemap([]))  # recovers
        await correr()
        async with SessionLocal() as s:
            m = await s.get(FuenteMedio, mala.id)
            assert m.ultimo_error is None
            assert m.ultima_lectura == AHORA and m.notas_ultima_lectura == 0  # read, nothing new
    finally:  # leave nothing active for the next test
        async with SessionLocal() as s:
            for fid in (mala.id, buena.id):
                (await s.get(FuenteMedio, fid)).activa = False
            for fid, activa in previas.items():
                (await s.get(FuenteMedio, fid)).activa = activa
            await s.commit()


async def test_medios_activo_false_reads_nothing(monkeypatch):
    monkeypatch.setattr(settings, "medios_activo", False)

    def handler(req):
        raise AssertionError("no request expected")

    async with SessionLocal() as s, httpx.AsyncClient(transport=httpx.MockTransport(handler)) as c:
        assert await lector.leer_todas(s, c, AHORA, sin_pausa) == {}


async def test_seed_upserts_without_flipping_activa():
    from scripts.seed import seed_fuentes_medios  # noqa: PLC0415

    base = Path(settings.catalogs_dir)
    async with SessionLocal() as s:
        await seed_fuentes_medios(s, base)
        erbol = await s.scalar(select(FuenteMedio).where(FuenteMedio.nombre == "Erbol"))
        assert erbol.patron_enlace and erbol.estrategia == "html"
        activa_antes = erbol.activa
        erbol.activa, erbol.url_listado = False, "https://viejo.test"
        await s.commit()
        await seed_fuentes_medios(s, base)
        await s.commit()
        await s.refresh(erbol)
        assert erbol.activa is False and erbol.url_listado == "https://erbol.com.bo/nacional"
        erbol.activa = activa_antes
        await s.commit()


# ---- fix round 1


async def test_items_and_redirects_stay_on_the_source_host():
    f = await nueva_fuente()
    h = f.url_base
    pedidas = []

    def handler(req):
        pedidas.append(str(req.url))
        if req.url.path == "/sitemap":
            return httpx.Response(
                200,
                text=sitemap(
                    [
                        ("http://169.254.169.254/latest", "2026-07-29T11:00:00Z"),
                        ("ftp://x.test/a", "2026-07-29T11:00:00Z"),
                        (f"{h}/redir", "2026-07-29T11:00:00Z"),
                    ]
                ),
            )
        if req.url.path == "/redir":
            return httpx.Response(302, headers={"location": "http://interno.test/x"})
        return httpx.Response(200, text=ARTICULO)

    async with SessionLocal() as s, httpx.AsyncClient(transport=httpx.MockTransport(handler)) as c:
        assert await lector.leer_fuente(s, f, c, AHORA, sin_pausa) == 0
    assert not any("169.254" in u or "interno.test" in u or "ftp" in u for u in pedidas)


async def test_www_is_tolerated_and_same_host_redirect_followed():
    f = await nueva_fuente()
    host = f.url_base.removeprefix("https://")

    def handler(req):
        if req.url.path == "/sitemap":
            return httpx.Response(
                200, text=sitemap([(f"https://www.{host}/a", "2026-07-29T11:00:00Z")])
            )
        if req.url.path == "/a":
            return httpx.Response(301, headers={"location": f"https://{host}/b"})
        return httpx.Response(200, text=ARTICULO)

    async with SessionLocal() as s, httpx.AsyncClient(transport=httpx.MockTransport(handler)) as c:
        assert await lector.leer_fuente(s, f, c, AHORA, sin_pausa) == 1


@pytest.mark.parametrize("estrategia", ["sitemap-news", "rss", "wp-json"])
async def test_garbage_listing_raises(estrategia):
    f = await nueva_fuente()
    f.estrategia = estrategia

    def handler(req):
        if estrategia == "wp-json":
            return httpx.Response(200, json={"code": "rest_forbidden"})
        return httpx.Response(200, text="<html><body>captcha</body></html>")

    async with SessionLocal() as s, httpx.AsyncClient(transport=httpx.MockTransport(handler)) as c:
        with pytest.raises(ValueError):
            await lector.leer_fuente(s, f, c, AHORA, sin_pausa)


async def test_valid_empty_feeds_are_ok():
    f = await nueva_fuente()
    async with SessionLocal() as s, Sitio(sitemap([])).client() as c:
        assert await lector.leer_fuente(s, f, c, AHORA, sin_pausa) == 0
    f.estrategia = "wp-json"
    async with (
        SessionLocal() as s,
        httpx.AsyncClient(
            transport=httpx.MockTransport(lambda r: httpx.Response(200, json=[]))
        ) as c,
    ):
        assert await lector.leer_fuente(s, f, c, AHORA, sin_pausa) == 0


async def test_transient_failures_are_not_stored_but_4xx_is():
    f = await nueva_fuente()
    h = f.url_base

    def handler(req):
        if req.url.path == "/sitemap":
            urls = [
                (f"{h}/{n}", "2026-07-29T11:00:00Z") for n in ("e503", "e429", "e404", "timeout")
            ]
            return httpx.Response(200, text=sitemap(urls))
        if req.url.path == "/e503":
            return httpx.Response(503)
        if req.url.path == "/e429":  # rate limited: retried next run, not stored
            return httpx.Response(429)
        if req.url.path == "/e404":
            return httpx.Response(404)
        raise httpx.ConnectTimeout("lento")

    async with SessionLocal() as s, httpx.AsyncClient(transport=httpx.MockTransport(handler)) as c:
        await lector.leer_fuente(s, f, c, AHORA, sin_pausa)
        await s.commit()
    ns = await noticias(f.id)
    assert set(ns) == {f"{h}/e404"}


async def test_oversize_response_is_rejected(monkeypatch):
    monkeypatch.setattr(lector, "MAX_BYTES", 1000)
    f = await nueva_fuente()
    sitio = Sitio(sitemap([(f"{f.url_base}/grande", "2026-07-29T11:00:00Z")]))
    async with SessionLocal() as s, sitio.client() as c:
        assert await lector.leer_fuente(s, f, c, AHORA, sin_pausa) == 0
        await s.commit()
    assert (await noticias(f.id))[f"{f.url_base}/grande"].estado == EstadoNoticia.error_extraccion


async def test_short_flash_note_is_kept(monkeypatch):
    monkeypatch.setattr(lector, "extraer", lambda h, u: ("Bloqueo", "x" * 150, None, None))
    f = await nueva_fuente()
    sitio = Sitio(sitemap([(f"{f.url_base}/flash", "2026-07-29T11:00:00Z")]))
    async with SessionLocal() as s, sitio.client() as c:
        assert await lector.leer_fuente(s, f, c, AHORA, sin_pausa) == 1


def test_min_cuerpo_setting_and_no_interval_setting():
    assert settings.medios_min_cuerpo == 120
    assert not hasattr(settings, "medios_intervalo_min")


async def test_db_error_in_a_source_does_not_stop_the_next(monkeypatch):
    from sqlalchemy import text  # noqa: PLC0415

    mala = await nueva_fuente()
    buena = await nueva_fuente()
    real = lector.leer_fuente

    async def leer(session, fuente, *a, **k):
        if fuente.id == mala.id:
            await session.execute(text("select 1/0"))
        return await real(session, fuente, *a, **k)

    monkeypatch.setattr(lector, "leer_fuente", leer)
    async with SessionLocal() as s:
        previas = {}
        for otra in await s.scalars(
            select(FuenteMedio).where(FuenteMedio.id.not_in([mala.id, buena.id]))
        ):
            previas[otra.id] = otra.activa
            otra.activa = False
        await s.commit()
    try:
        sitio = Sitio(sitemap([(f"{buena.url_base}/x", "2026-07-29T11:00:00Z")]))
        async with SessionLocal() as s, sitio.client() as c:
            res = await lector.leer_todas(s, c, AHORA, sin_pausa)
        assert res == {buena.nombre: 1}
        async with SessionLocal() as s:
            assert (
                "DataError" in (await s.get(FuenteMedio, mala.id)).ultimo_error
                or "Error" in (await s.get(FuenteMedio, mala.id)).ultimo_error
            )
    finally:
        async with SessionLocal() as s:
            for fid in (mala.id, buena.id):
                (await s.get(FuenteMedio, fid)).activa = False
            for fid, activa in previas.items():
                (await s.get(FuenteMedio, fid)).activa = activa
            await s.commit()


async def test_lock_blocks_overlapping_runs():
    from sqlalchemy import text  # noqa: PLC0415

    from app.core.db import engine  # noqa: PLC0415
    from app.workers import medios_tasks  # noqa: PLC0415

    llamadas = []

    async def trabajo():
        llamadas.append(1)
        # while we hold the lock a second run must not start
        assert await medios_tasks.con_candado(trabajo_interno) is False

    async def trabajo_interno():
        llamadas.append("no")

    assert await medios_tasks.con_candado(trabajo) is True
    assert llamadas == [1]
    # a Postgres session lock, not Redis: another connection holding it blocks the run
    async with engine.connect() as otra:
        k = {"k": medios_tasks.LOCK_LEER}
        assert await otra.scalar(text("SELECT pg_try_advisory_lock(:k)"), k)
        try:
            assert await medios_tasks.con_candado(trabajo_interno) is False
        finally:
            await otra.scalar(text("SELECT pg_advisory_unlock(:k)"), k)
    assert await medios_tasks.con_candado(trabajo_interno) is True  # released afterwards
    assert llamadas == [1, "no"]


async def test_leer_disposes_the_engine_even_when_it_fails(monkeypatch):
    from app.core import db  # noqa: PLC0415
    from app.integrations.medios import lector as lector_mod  # noqa: PLC0415
    from app.workers import medios_tasks  # noqa: PLC0415

    dispuesto = []

    async def roto(*a, **k):
        raise RuntimeError("caído")

    class Motor:  # the real engine for the lock; dispose only recorded
        connect = db.engine.connect

        async def dispose(self):
            dispuesto.append(1)

    monkeypatch.setattr(lector_mod, "leer_todas", roto)
    monkeypatch.setattr(db, "engine", Motor())
    with pytest.raises(RuntimeError):
        await medios_tasks._leer()
    assert dispuesto == [1]


async def test_reading_telemetry_is_not_audited_but_a_real_change_is():
    from app.models import Auditoria

    f = await nueva_fuente()
    async with SessionLocal() as s:
        previas = {}
        for otra in await s.scalars(select(FuenteMedio).where(FuenteMedio.id != f.id)):
            previas[otra.id] = otra.activa
            otra.activa = False
        await s.commit()
    sitio = Sitio(sitemap([]))

    async def filas():
        async with SessionLocal() as s:
            return len(
                (
                    await s.scalars(select(Auditoria.id).where(Auditoria.objeto_id == str(f.id)))
                ).all()
            )

    try:
        base = await filas()
        for _ in range(2):
            async with SessionLocal() as s, sitio.client() as c:
                await lector.leer_todas(s, c, AHORA, sin_pausa)
        async with SessionLocal() as s:
            assert (await s.get(FuenteMedio, f.id)).ultima_lectura == AHORA
        assert await filas() == base  # two successful reads: no audit rows
        sitio.caidos = ("/sitemap",)
        async with SessionLocal() as s, sitio.client() as c:
            await lector.leer_todas(s, c, AHORA, sin_pausa)
        assert await filas() == base + 1  # ultimo_error changed
    finally:
        async with SessionLocal() as s:
            (await s.get(FuenteMedio, f.id)).activa = False
            for fid, activa in previas.items():
                (await s.get(FuenteMedio, fid)).activa = activa
            await s.commit()


async def test_sitemap_index_follows_its_newest_child_on_the_same_host():
    """Visión 360 publishes a <sitemapindex>: read its newest child sitemap, never another host."""
    f = await nueva_fuente()
    h = f.url_base
    indice = (
        '<sitemapindex xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">'
        f"<sitemap><loc>{h}/viejo.xml</loc><lastmod>2026-10-01</lastmod></sitemap>"
        f"<sitemap><loc>{h}/nuevo.xml</loc><lastmod>2026-11-02</lastmod></sitemap>"
        "<sitemap><loc>https://otro.test/x.xml</loc><lastmod>2026-11-03</lastmod></sitemap>"
        "</sitemapindex>"
    )
    hijo = sitemap([(f"{h}/nota-indice", "2026-11-02T10:00:00-04:00")])
    pedidas = []

    def handler(req):
        pedidas.append(str(req.url))
        if req.url.path == "/sitemap":
            return httpx.Response(200, text=indice)
        if req.url.path == "/nuevo.xml":
            return httpx.Response(200, text=hijo)
        return httpx.Response(200, text=ARTICULO)

    async with SessionLocal() as s, httpx.AsyncClient(transport=httpx.MockTransport(handler)) as c:
        assert await lector.leer_fuente(s, f, c, AHORA, sin_pausa) == 1
        await s.commit()
    assert f"{h}/nota-indice" in await noticias(f.id)
    assert not any("otro.test" in u or "viejo.xml" in u for u in pedidas)


def test_extraer_image_is_og_image_and_only_absolute_http():
    from app.integrations.medios.articulo import extraer  # noqa: PLC0415

    assert extraer(ARTICULO, "https://x.test/a")[3].startswith("https://pxcdn.eldeber.com.bo/")
    relativa = ARTICULO.replace("https://pxcdn.eldeber.com.bo/", "/")
    assert extraer(relativa, "https://x.test/a")[3] is None


async def test_rellenar_imagenes_fills_recent_notes_without_image():
    from app.integrations.medios.imagenes import rellenar_imagenes  # noqa: PLC0415

    f = await nueva_fuente()
    async with SessionLocal() as s:
        for nombre, dias in (("nueva", 1), ("vieja", 30)):
            s.add(Noticia(fuente_id=f.id, url=f"{f.url_base}/{nombre}", titulo="T",
                          publicada_at=AHORA - timedelta(days=dias)))  # fmt: skip
        await s.commit()
    async with SessionLocal() as s, Sitio().client() as c:
        assert await rellenar_imagenes(s, c, AHORA) >= 1  # shared DB
    n = await noticias(f.id)
    assert n[f"{f.url_base}/nueva"].imagen_url and n[f"{f.url_base}/vieja"].imagen_url is None
