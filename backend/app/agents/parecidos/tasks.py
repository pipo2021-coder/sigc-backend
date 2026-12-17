import asyncio

from app.workers.celery_app import celery_app


@celery_app.task(name="parecidos.lecciones")
def lecciones(caso_id: str) -> None:
    asyncio.run(_run(caso_id))


async def _run(caso_id: str) -> None:
    import uuid  # noqa: PLC0415

    from app.agents.parecidos.agent import generar  # noqa: PLC0415
    from app.core.db import SessionLocal, engine  # noqa: PLC0415
    from app.core.logging import setup_logging  # noqa: PLC0415

    setup_logging()
    try:
        async with SessionLocal() as session:
            await generar(session, uuid.UUID(caso_id))
    finally:
        await engine.dispose()  # each Celery run gets a fresh event loop
