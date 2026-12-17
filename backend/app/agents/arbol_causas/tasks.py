import asyncio

from app.workers.celery_app import celery_app


@celery_app.task(name="arbol_causas.generar")
def generar(caso_id: str) -> None:
    asyncio.run(_run(caso_id))


LOTE = 10  # cases per run: keeps the model cost of a first pass over old cases spread out


@celery_app.task(name="arbol_causas.pendientes")
def pendientes() -> None:
    asyncio.run(_pendientes())


async def _pendientes() -> None:
    from app.agents.arbol_causas.agent import casos_sin_arbol, proponer_arbol  # noqa: PLC0415
    from app.core.db import SessionLocal, engine  # noqa: PLC0415
    from app.core.logging import setup_logging  # noqa: PLC0415

    setup_logging()
    try:
        async with SessionLocal() as session:
            for caso_id in await casos_sin_arbol(session, LOTE):
                await proponer_arbol(session, caso_id)
    finally:
        await engine.dispose()


async def _run(caso_id: str) -> None:
    import uuid  # noqa: PLC0415

    from app.agents.arbol_causas.agent import proponer_arbol  # noqa: PLC0415
    from app.core.db import SessionLocal, engine  # noqa: PLC0415
    from app.core.logging import setup_logging  # noqa: PLC0415

    setup_logging()
    try:
        async with SessionLocal() as session:
            await proponer_arbol(session, uuid.UUID(caso_id))
    finally:
        await engine.dispose()  # each Celery run gets a fresh event loop
