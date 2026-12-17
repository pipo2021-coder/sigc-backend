import asyncio

from app.workers.celery_app import celery_app


@celery_app.task(name="reiteracion.marcar")
def marcar(propuesta_id: str) -> None:
    asyncio.run(_run(propuesta_id))


async def _run(propuesta_id: str) -> None:
    import uuid  # noqa: PLC0415

    from app.agents.reiteracion.agent import marcar as marcar_propuesta
    from app.core.db import SessionLocal, engine
    from app.core.logging import setup_logging

    setup_logging()
    try:
        async with SessionLocal() as session:
            await marcar_propuesta(session, uuid.UUID(propuesta_id))
    finally:
        await engine.dispose()  # each Celery run gets a fresh event loop
