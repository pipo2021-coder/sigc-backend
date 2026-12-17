import asyncio
import logging

from sqlalchemy import text

from app.core.config import settings
from app.workers.celery_app import celery_app

log = logging.getLogger(__name__)


@celery_app.task(name="abc.leer")
def leer() -> None:
    asyncio.run(_leer())


async def _leer() -> None:
    from app.core import db  # noqa: PLC0415
    from app.core.dates import ahora  # noqa: PLC0415
    from app.core.logging import setup_logging  # noqa: PLC0415
    from app.integrations.abc.cliente import abrir  # noqa: PLC0415
    from app.services import abc  # noqa: PLC0415

    setup_logging()
    try:
        if not (settings.abc_activo and settings.abc_api_url):
            return
        async with db.engine.connect() as lock:  # one run at a time, for as long as it lives
            if not await lock.scalar(text("SELECT pg_try_advisory_lock(:k)"), {"k": abc.LOCK_ABC}):
                return
            try:
                async with abrir() as http, db.SessionLocal() as session:
                    await abc.leer(session, http, ahora())
            finally:
                await lock.scalar(text("SELECT pg_advisory_unlock(:k)"), {"k": abc.LOCK_ABC})
    finally:
        await db.engine.dispose()  # each Celery run has its own event loop


@celery_app.task(name="abc.capas")
def capas() -> None:
    asyncio.run(_capas())


async def _capas() -> None:
    from app.core import db  # noqa: PLC0415
    from app.core.logging import setup_logging  # noqa: PLC0415
    from app.integrations.abc.cliente import abrir  # noqa: PLC0415
    from app.services import abc  # noqa: PLC0415

    setup_logging()
    try:
        if settings.abc_activo and settings.abc_api_url:
            async with abrir() as http:
                log.info("abc.capas: %s", await abc.refrescar_puntos(settings.capas_dir, http))
    finally:
        await db.engine.dispose()
