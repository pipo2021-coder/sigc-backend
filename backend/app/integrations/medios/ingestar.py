"""Manual ingest: stores the given article URLs as `nueva` notes of their catalog outlet and runs
the media detector on just them. The reader only sees current listings; this is for a demo or a
backfill of older notes. Run from the worker image:
    python -m app.integrations.medios.ingestar URL [URL ...]
    python -m app.integrations.medios.ingestar --archivo notas.json
The JSON file holds notes already written out (a rehearsal): a list of
{fuente, url, titulo, cuerpo, publicada_at, imagen_url}; `fuente` is the catalog outlet's name.
"""

import asyncio
import json
import logging
import sys
import uuid
from datetime import datetime
from urllib.parse import urlparse

import httpx
from sqlalchemy import select

from app.core.dates import ahora
from app.integrations.medios.articulo import extraer
from app.integrations.medios.lector import _get, _guardar
from app.integrations.medios.listado import normalizar_url
from app.models.medios import EstadoNoticia, FuenteMedio, Noticia

log = logging.getLogger("sigc.medios")
# A note the detector already closed is read again; one it proposed from keeps its proposal.
REABRIBLES = {
    EstadoNoticia.descartada_filtro, EstadoNoticia.sin_conflicto, EstadoNoticia.otro_ministerio,
    EstadoNoticia.error_extraccion, EstadoNoticia.error_ia, EstadoNoticia.vencida,
}  # fmt: skip


def reabrir(n: Noticia) -> None:
    """Back in the detector's queue as if just read: a person asked, so its age does not park
    it again (B3-48)."""
    n.estado, n.evento_propuesta_id, n.en_cola_desde = EstadoNoticia.nueva, None, ahora()


async def completar(client: httpx.AsyncClient, fuente: FuenteMedio, n: Noticia) -> None:
    """Downloads again a note stored without its text (a failed read, or one cleaned since);
    raises when the page still gives no article. With the title alone the detector would judge
    a headline."""
    resp = await _get(client, n.url, fuente.url_base)
    titulo, cuerpo, fecha, imagen = extraer(resp.text, n.url)
    if not cuerpo:
        raise ValueError("la página no trae el texto de la nota")
    n.titulo, n.cuerpo = titulo or n.titulo, cuerpo
    n.publicada_at, n.imagen_url = n.publicada_at or fecha, n.imagen_url or imagen


def _host(url: str) -> str:
    return urlparse(url).netloc.lower().removeprefix("www.")


async def _reabierta(
    session, url: str, client=None, fuente=None, fallos: dict | None = None
) -> uuid.UUID | None | bool:
    """The stored note's id when it is (again) `nueva`, None when it keeps its proposal (or its
    missing text could not be downloaded: the reason goes to `fallos`), False when the URL is
    unknown."""
    n = await session.scalar(select(Noticia).where(Noticia.url == url))
    if n is None:
        return False
    if n.estado in REABRIBLES:
        if client is not None and not n.cuerpo:
            try:
                await completar(client, fuente, n)
            except Exception as exc:  # noqa: BLE001 - one bad article never stops the batch
                log.warning("medios: %s: %s", url, exc)
                if fallos is not None:
                    fallos[url] = f"{type(exc).__name__}: {exc}"
                return None
        reabrir(n)
    elif n.estado == EstadoNoticia.nueva:
        n.en_cola_desde = ahora()  # still waiting, and a person asked for it: its wait restarts
    return n.id if n.estado == EstadoNoticia.nueva else None


async def ingestar_notas(session, notas: list[dict]) -> list[uuid.UUID]:
    """Stores notes written out in a file (no fetch); returns the ids that are now `nueva`."""
    fuentes = {f.nombre: f for f in await session.scalars(select(FuenteMedio))}
    ids = []
    for nota in notas:
        fuente = fuentes.get(nota.get("fuente"))
        if fuente is None:
            log.warning("medios: %s: el medio no está en el catálogo, se omite", nota.get("url"))
            continue
        previa = await _reabierta(session, nota["url"])
        if previa is not False:
            ids += [previa] if previa else []
            continue
        fecha = nota.get("publicada_at") and datetime.fromisoformat(nota["publicada_at"])
        await _guardar(session, fuente, nota["url"], EstadoNoticia.nueva, nota["titulo"],
                       nota["cuerpo"], fecha, nota.get("imagen_url"))  # fmt: skip
        ids.append(await session.scalar(select(Noticia.id).where(Noticia.url == nota["url"])))
    await session.commit()
    return ids


async def ingestar(
    session, client: httpx.AsyncClient, urls: list[str], fallos: dict[str, str] | None = None
) -> list[uuid.UUID]:
    """Stores each URL under its outlet (skips unknown hosts and failed fetches); returns the ids
    that are now `nueva`, ready for the detector. `fallos` collects, by normalised URL, why a
    page could not be read ("Clase: detalle", as `fuente_medio.ultimo_error`)."""
    fallos = {} if fallos is None else fallos
    fuentes = {_host(f.url_base): f for f in await session.scalars(select(FuenteMedio))}
    ids = []
    for url in urls:
        # B3-50: the same canonical form the reader stores; a link pasted from WhatsApp brings
        # tracking params, and it is still the same note.
        url = normalizar_url(url)
        fuente = fuentes.get(_host(url))
        if fuente is None:
            log.warning("medios: %s: el medio no está en el catálogo, se omite", url)
            continue
        previa = await _reabierta(session, url, client, fuente, fallos)
        if previa is not False:
            ids += [previa] if previa else []
            continue
        try:
            resp = await _get(client, url, fuente.url_base)
            titulo, cuerpo, fecha, imagen = extraer(resp.text, url)
        except Exception as exc:  # noqa: BLE001 - one bad article never stops the batch
            log.warning("medios: %s: %s", url, exc)
            fallos[url] = f"{type(exc).__name__}: {exc}"
            continue
        if not titulo or not cuerpo:
            log.warning("medios: %s: sin título o sin cuerpo, se omite", url)
            fallos[url] = "ValueError: la página no trae el texto de la nota"
            continue
        await _guardar(session, fuente, url, EstadoNoticia.nueva, titulo, cuerpo, fecha, imagen)
        ids.append(await session.scalar(select(Noticia.id).where(Noticia.url == url)))
    await session.commit()
    return ids


async def _main(args: list[str], notas: list[dict] | None = None) -> None:
    from app.agents.medios.agent import detectar  # noqa: PLC0415
    from app.agents.normalizer.__main__ import build_embedder  # noqa: PLC0415
    from app.core import db  # noqa: PLC0415
    from app.core.logging import setup_logging  # noqa: PLC0415
    from app.integrations.medios.lector import crear_cliente  # noqa: PLC0415

    setup_logging()
    try:
        async with crear_cliente() as client, db.SessionLocal() as session:
            if notas is not None:
                ids, total = await ingestar_notas(session, notas), len(notas)
            else:
                ids, total = await ingestar(session, client, args), len(args)
            print(f"nuevas: {len(ids)} de {total}")
            if ids:
                print("detector:", await detectar(session, build_embedder(), ids=ids))
                filas = await session.execute(
                    select(Noticia.titulo, Noticia.estado, Noticia.evento_propuesta_id).where(
                        Noticia.id.in_(ids)
                    )
                )
                for titulo, estado, prop in filas:
                    print(f"{estado:20} {str(prop or '-'):38} {(titulo or '')[:70]}")
    finally:
        await db.engine.dispose()


if __name__ == "__main__":
    if sys.argv[1:2] == ["--archivo"]:
        with open(sys.argv[2], encoding="utf-8") as f:
            asyncio.run(_main([], json.load(f)))
    else:
        asyncio.run(_main(sys.argv[1:]))
