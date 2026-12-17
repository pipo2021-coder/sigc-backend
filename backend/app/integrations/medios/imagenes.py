"""Backfill of `noticia.imagen_url` for notes stored before the reader captured it."""

import asyncio
import logging
from datetime import datetime, timedelta

import httpx
from sqlalchemy import func, select

from app.integrations.medios.articulo import extraer
from app.integrations.medios.lector import _get
from app.models.medios import FuenteMedio, Noticia

log = logging.getLogger("sigc.medios")


async def rellenar_imagenes(
    session, client: httpx.AsyncClient, ahora: datetime, dias: int = 7, limite: int = 200
) -> int:
    """Re-fetches recent notes without image; returns how many got one."""
    fecha = func.coalesce(Noticia.publicada_at, Noticia.created_at)
    filas = (
        await session.execute(
            select(Noticia.id, Noticia.url, FuenteMedio.url_base)
            .join(FuenteMedio, FuenteMedio.id == Noticia.fuente_id)
            .where(Noticia.imagen_url.is_(None), fecha >= ahora - timedelta(days=dias))
            .order_by(fecha.desc())
            .limit(limite)
        )
    ).all()
    rellenadas = 0
    for nid, url, url_base in filas:
        try:
            imagen = extraer((await _get(client, url, url_base)).text, url)[3]
        except Exception as exc:  # noqa: BLE001 - one bad page never stops the backfill
            log.warning("medios: imagen %s: %s", url, exc)
            continue
        if imagen:
            nota = await session.get(Noticia, nid)
            nota.imagen_url = imagen
            await session.commit()
            rellenadas += 1
    return rellenadas


async def _main() -> None:
    from app.core import db  # noqa: PLC0415
    from app.core.dates import ahora  # noqa: PLC0415
    from app.core.logging import setup_logging  # noqa: PLC0415
    from app.integrations.medios.lector import crear_cliente  # noqa: PLC0415

    setup_logging()
    try:
        async with crear_cliente() as client, db.SessionLocal() as session:
            print(await rellenar_imagenes(session, client, ahora()))
    finally:
        await db.engine.dispose()


if __name__ == "__main__":
    asyncio.run(_main())
