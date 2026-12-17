import asyncio

from sqlalchemy import text

from app.core.config import settings
from app.workers.celery_app import celery_app

LOCK_LEER = 4_200_119  # advisory lock: one media read at a time (detector uses ..118)


@celery_app.task(name="medios.leer")
def leer() -> None:
    asyncio.run(_leer())


@celery_app.task(name="medios.detectar")
def detectar() -> None:
    asyncio.run(_detectar())


@celery_app.task(name="medios.limpiar")
def limpiar() -> None:
    asyncio.run(_limpiar())


async def con_candado(trabajo) -> bool:
    """Runs `trabajo()` unless a previous run still holds the lock (polite to the sites). A
    session lock on its own connection: it lives exactly as long as the run, however long."""
    from app.core.db import engine  # noqa: PLC0415

    async with engine.connect() as lock:
        if not await lock.scalar(text("SELECT pg_try_advisory_lock(:k)"), {"k": LOCK_LEER}):
            return False
        try:
            await trabajo()
        finally:
            await lock.scalar(text("SELECT pg_advisory_unlock(:k)"), {"k": LOCK_LEER})
        return True


async def _leer() -> None:
    from app.core import db  # noqa: PLC0415
    from app.core.dates import ahora  # noqa: PLC0415
    from app.core.logging import setup_logging  # noqa: PLC0415
    from app.integrations.medios.lector import crear_cliente, leer_todas  # noqa: PLC0415

    setup_logging()

    async def trabajo():
        async with crear_cliente() as client, db.SessionLocal() as session:
            await leer_todas(session, client, ahora())

    try:
        await con_candado(trabajo)
    finally:
        await db.engine.dispose()  # each Celery run has its own event loop


async def _detectar() -> None:
    from app.agents.medios.agent import detectar  # noqa: PLC0415
    from app.agents.normalizer.__main__ import build_embedder  # noqa: PLC0415
    from app.core import db  # noqa: PLC0415
    from app.core.logging import setup_logging  # noqa: PLC0415

    setup_logging()
    try:
        if settings.medios_activo:
            # One run at a time: detectar holds a Postgres advisory lock for its whole run.
            async with db.SessionLocal() as session:
                await detectar(session, build_embedder())
    finally:
        await db.engine.dispose()  # each Celery run has its own event loop


async def _limpiar() -> None:
    from app.core import db  # noqa: PLC0415
    from app.core.dates import ahora  # noqa: PLC0415
    from app.core.logging import setup_logging  # noqa: PLC0415
    from app.services import medios  # noqa: PLC0415

    setup_logging()
    try:
        async with db.SessionLocal() as session:
            await medios.limpiar(session, ahora())
            await session.commit()
    finally:
        await db.engine.dispose()  # each Celery run has its own event loop
