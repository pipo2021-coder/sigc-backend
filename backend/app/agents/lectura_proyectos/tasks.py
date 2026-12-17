import asyncio

from app.workers.celery_app import celery_app


@celery_app.task(name="lectura_proyectos.leer")
def leer(caso_id: str) -> None:
    asyncio.run(_run(caso_id))


@celery_app.task(name="lectura_proyectos.revisar")
def revisar() -> None:
    asyncio.run(_run(None))


async def _run(caso_id: str | None) -> None:
    import uuid  # noqa: PLC0415

    from app.agents.lectura_proyectos import agent  # noqa: PLC0415
    from app.core.db import SessionLocal, engine  # noqa: PLC0415
    from app.core.logging import setup_logging  # noqa: PLC0415

    setup_logging()
    try:
        async with SessionLocal() as session:
            if caso_id is None:
                await agent.revisar(session)
            else:
                await agent.leer(session, uuid.UUID(caso_id))
    finally:
        await engine.dispose()  # each Celery run gets a fresh event loop
