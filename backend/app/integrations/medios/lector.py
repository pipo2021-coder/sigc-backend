"""Reads the news sites: listing -> new URLs -> article text -> `noticia` rows."""

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable
from datetime import datetime, timedelta

import httpx
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert

from app.core.audit import audit_bulk
from app.core.config import settings
from app.core.context import user_id_var
from app.integrations.medios import listado
from app.integrations.medios.articulo import extraer
from app.models.medios import EstadoNoticia, FuenteMedio, Noticia
from app.services.salud import SIN_FUENTES, registrar

log = logging.getLogger("sigc.medios")

USER_AGENT = "SIGC-monitor/1.0 (+ministerio)"
MAX_BYTES = 5 * 1024 * 1024
MAX_REDIRECTS = 5
TIMEOUT_TOTAL = 60  # seconds per request, however slowly the server drips
# B3-47: a source that keeps failing is asked less often (1 h after the third failure in a row,
# doubling up to ESPERA_MAX), and what it published while down is read when it comes back.
FALLOS_ESPERA = 3
ESPERA_MAX = timedelta(hours=6)
RECUPERA_MAX = timedelta(hours=48)


def _espera(fallos: int) -> timedelta | None:
    if fallos < FALLOS_ESPERA:
        return None
    return min(ESPERA_MAX, timedelta(hours=2 ** min(fallos - FALLOS_ESPERA, 8)))


def crear_cliente() -> httpx.AsyncClient:
    # Redirects are followed by `_get`, which keeps them on the source's host.
    return httpx.AsyncClient(
        headers={"User-Agent": USER_AGENT}, timeout=httpx.Timeout(20), follow_redirects=False
    )


async def _get(client: httpx.AsyncClient, url: str, url_base: str) -> httpx.Response:
    """GET confined to the source's host (also across redirects), capped in size and time."""
    async with asyncio.timeout(TIMEOUT_TOTAL):
        for _ in range(MAX_REDIRECTS + 1):
            if not listado.mismo_host(url, url_base):
                raise ValueError(f"URL fuera del host de la fuente: {url}")
            async with client.stream("GET", url) as resp:
                if resp.is_redirect and (destino := resp.headers.get("location")):
                    url = str(httpx.URL(url).join(destino))
                    continue
                resp.raise_for_status()
                cuerpo = bytearray()
                async for trozo in resp.aiter_bytes():
                    cuerpo += trozo
                    if len(cuerpo) > MAX_BYTES:
                        raise ValueError("respuesta demasiado grande")
                # Already decoded: copy only the content type (charset), not content-encoding.
                tipo = {"content-type": resp.headers.get("content-type", "")}
                return httpx.Response(resp.status_code, headers=tipo, content=bytes(cuerpo))
        raise ValueError("demasiadas redirecciones")


async def _listar(fuente: FuenteMedio, client: httpx.AsyncClient) -> list[listado.Item]:
    resp = await _get(client, fuente.url_listado, fuente.url_base)
    # A 200 that is not the expected document (WAF, captcha) is a broken source, not an empty one.
    match fuente.estrategia:
        case "sitemap-news":
            if listado.es_xml_de(resp.content, "sitemapindex"):
                hijos = listado.hijos_sitemap_index(resp.content, fuente.url_base)
                if not hijos:
                    raise ValueError("el índice de sitemaps no tiene hijos en el sitio")
                resp = await _get(client, hijos[0], fuente.url_base)
            if not listado.es_xml_de(resp.content, "urlset"):
                raise ValueError("el listado no es un sitemap XML válido")
            return listado.parse_sitemap_news(resp.content)
        case "rss":
            if not listado.es_xml_de(resp.content, "rss"):
                raise ValueError("el listado no es un RSS válido")
            return listado.parse_rss(resp.content)
        case "wp-json":
            posts = resp.json()
            if not isinstance(posts, list):
                raise ValueError("el listado wp-json no es una lista")
            return listado.parse_wp_json(posts)
        case "html":
            return listado.parse_html_portada(resp.text, fuente.url_base, fuente.patron_enlace)
    raise ValueError(f"estrategia desconocida: {fuente.estrategia}")


def _permanente(exc: Exception) -> bool:
    """Worth remembering as failed: 4xx or an unusable response. Timeouts, 429, 5xx and
    transport errors are retried on the next run."""
    if isinstance(exc, httpx.HTTPStatusError):
        status = exc.response.status_code
        return status < 500 and status != 429
    return not isinstance(exc, httpx.TransportError | TimeoutError)


async def _guardar(
    session, fuente, url, estado, titulo=None, cuerpo=None, fecha=None, imagen=None
) -> bool:
    # Core insert + ON CONFLICT: a parallel run storing the same URL is not an error. A failed
    # URL is stored too, so it is not fetched again on every run.
    res = await session.execute(
        insert(Noticia)
        .values(
            fuente_id=fuente.id,
            url=url,
            titulo=titulo,
            cuerpo=cuerpo,
            publicada_at=fecha,
            estado=estado,
            imagen_url=imagen,
        )
        .on_conflict_do_nothing(index_elements=["url"])
    )
    return res.rowcount == 1


async def leer_fuente(
    session,
    fuente: FuenteMedio,
    client: httpx.AsyncClient,
    ahora: datetime,
    pausa: Callable[[float], Awaitable[None]] = asyncio.sleep,
) -> int:
    """Stores the new notes of one source; returns how many were extracted. Raises if the
    listing itself fails (the caller records it in `ultimo_error`)."""
    corte = ahora - timedelta(hours=settings.medios_ventana_horas)
    if fuente.error_desde:  # back from an outage: what it published meanwhile is still news
        corte = min(corte, max(fuente.error_desde, ahora - RECUPERA_MAX))
    items = {}
    for url, titulo, fecha in await _listar(fuente, client):
        if listado.mismo_host(url, fuente.url_base):  # a feed cannot send us elsewhere
            items.setdefault(listado.normalizar_url(url), (titulo, fecha))
    conocidas = (
        set(await session.scalars(select(Noticia.url).where(Noticia.url.in_(list(items)))))
        if items
        else set()
    )
    # Stage 1, before downloading anything: only items with a known date can be dropped.
    pendientes = [
        (u, f) for u, (_, f) in items.items() if u not in conocidas and (f is None or f >= corte)
    ][: settings.medios_max_por_corrida]
    nuevas = 0
    for url, fecha_listado in pendientes:
        await pausa(settings.medios_pausa_ms / 1000)
        try:
            resp = await _get(client, url, fuente.url_base)
            titulo, cuerpo, fecha, imagen = extraer(resp.text, url)
        except Exception as exc:  # noqa: BLE001 - one bad article never stops the source
            log.warning("medios: %s: %s", url, exc)
            if _permanente(exc):
                await _guardar(session, fuente, url, EstadoNoticia.error_extraccion)
            continue
        fecha = fecha or fecha_listado
        titulo = titulo or items[url][0]
        if fecha is not None and fecha < corte:  # stage 2: the real date, now known
            await _guardar(
                session, fuente, url, EstadoNoticia.descartada_filtro, titulo, None, fecha
            )
        elif not titulo or not cuerpo or len(cuerpo) < settings.medios_min_cuerpo:
            await _guardar(session, fuente, url, EstadoNoticia.error_extraccion, titulo)
        else:
            nuevas += await _guardar(
                session, fuente, url, EstadoNoticia.nueva, titulo, cuerpo, fecha, imagen
            )
    if pendientes:
        audit_bulk(
            session,
            "noticia",
            {"fuente": fuente.nombre, "leidas": len(pendientes), "nuevas": nuevas},
        )
    return nuevas


async def leer_todas(
    session,
    client: httpx.AsyncClient,
    ahora: datetime,
    pausa: Callable[[float], Awaitable[None]] = asyncio.sleep,
) -> dict[str, int]:
    """Every active source; a broken one sets its `ultimo_error` and the rest still run.

    B3-47: a failing source keeps its streak (`fallos_seguidos`, `error_desde`), waits longer
    between tries (`reintentar_at`) and is logged when its state changes, not on every run."""
    if not settings.medios_activo:
        return {}
    from app.services.aprobacion_automatica import usuario_sistema  # noqa: PLC0415  (cycle)

    resultado, t0 = {}, time.perf_counter()
    ids = (await session.scalars(select(FuenteMedio.id).where(FuenteMedio.activa))).all()
    # Rule 5: the reader's own writes (a source's error, the alert) are the system user's.
    sistema = (await usuario_sistema(session)).id
    await session.commit()  # its first creation must survive a source's rollback
    token = user_id_var.set(sistema)
    try:
        return await _leer_todas(session, client, ahora, pausa, ids, resultado, t0)
    finally:
        user_id_var.reset(token)


async def _leer_todas(session, client, ahora, pausa, ids, resultado, t0) -> dict[str, int]:
    from app.services import medios  # noqa: PLC0415  (it imports the agents' services)

    for fuente_id in ids:
        fuente = await session.get(FuenteMedio, fuente_id)  # refreshed if a rollback expired it
        if fuente.reintentar_at and ahora < fuente.reintentar_at:
            continue  # still down as far as we know: the site is left alone until then
        try:
            resultado[fuente.nombre] = await leer_fuente(session, fuente, client, ahora, pausa)
            error = None
            fuente.ultima_lectura = ahora
            fuente.notas_ultima_lectura = resultado[fuente.nombre]
            if fuente.fallos_seguidos:
                log.info(
                    "medios: fuente %s volvió tras %s lecturas fallidas",
                    fuente.nombre, fuente.fallos_seguidos,
                )  # fmt: skip
            fuente.fallos_seguidos, fuente.error_desde, fuente.reintentar_at = 0, None, None
        except Exception as exc:  # noqa: BLE001
            error = f"{type(exc).__name__}: {exc}"[:500]
            await session.rollback()  # a DB error would leave the session unusable for the rest
            await session.refresh(fuente)
            if fuente.ultimo_error is None:
                log.error("medios: fuente %s: %s", fuente.nombre, exc)
            elif fuente.ultimo_error != error:
                log.warning("medios: fuente %s sigue sin leerse: %s", fuente.nombre, exc)
            fuente.fallos_seguidos += 1
            fuente.error_desde = fuente.error_desde or ahora
            espera = _espera(fuente.fallos_seguidos)
            fuente.reintentar_at = ahora + espera if espera else None
        if fuente.ultimo_error != error:  # only a change is written (and audited)
            fuente.ultimo_error = error
        await session.commit()
    if ids:
        await medios.avisar_fuentes(session, FALLOS_ESPERA)
        await session.commit()
        # One health row per run. B3-52: a broken site does not mean the reader is down, but
        # the row says how many are (waiting ones included), so the screen is not all green.
        caidas = (
            await session.scalars(
                select(FuenteMedio.nombre)
                .where(FuenteMedio.activa, FuenteMedio.ultimo_error.is_not(None))
                .order_by(FuenteMedio.nombre)
            )
        ).all()
        latencia = int((time.perf_counter() - t0) * 1000)
        if len(caidas) == len(ids):
            registrar("medios", False, latencia, f"todas las fuentes fallaron ({len(caidas)})")
        elif caidas:
            nombres = ", ".join(caidas[:5]) + ("…" if len(caidas) > 5 else "")
            registrar(
                "medios", True, latencia,
                f"{len(caidas)} de {len(ids)} fuentes no se pudieron leer: {nombres}",
            )  # fmt: skip
        else:
            registrar("medios", True, latencia, None)
    else:
        # The monitor is on and has nothing to read: without a row it would read «Atrasada».
        latencia = int((time.perf_counter() - t0) * 1000)
        registrar("medios", True, latencia, SIN_FUENTES)
    return resultado
