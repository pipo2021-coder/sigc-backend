import asyncio

from app.workers.celery_app import celery_app


@celery_app.task(name="bloqueos.diario")
def diario() -> None:
    asyncio.run(_diario())


async def _diario() -> None:
    from app.core.dates import ahora  # noqa: PLC0415
    from app.core.db import SessionLocal, engine  # noqa: PLC0415
    from app.core.logging import setup_logging  # noqa: PLC0415
    from app.services import aviso_bloqueos  # noqa: PLC0415

    setup_logging()
    async with SessionLocal() as session:
        await aviso_bloqueos.avisar_diario(session, ahora())  # commits, then sends
        await aviso_bloqueos.preguntar_sin_novedad(session, ahora())  # "is it still on?"
    await engine.dispose()  # each Celery run has its own event loop
