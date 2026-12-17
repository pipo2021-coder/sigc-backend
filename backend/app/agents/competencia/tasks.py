import asyncio

from app.workers.celery_app import celery_app


@celery_app.task(name="competencia.demanda")
def proponer_competencia(demanda_id: str) -> None:
    asyncio.run(_run(demanda_id))


async def _run(demanda_id: str) -> None:
    import uuid  # noqa: PLC0415

    from app.agents.competencia.agent import proponer_competencia as proponer
    from app.core.db import SessionLocal, engine
    from app.core.logging import setup_logging

    setup_logging()
    try:
        async with SessionLocal() as session:
            await proponer(session, uuid.UUID(demanda_id))
    finally:
        await engine.dispose()  # each Celery run gets a fresh event loop
