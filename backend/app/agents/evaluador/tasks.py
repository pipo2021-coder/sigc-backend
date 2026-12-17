import asyncio

from app.workers.celery_app import celery_app


@celery_app.task(name="evaluador.respuesta")
def evaluar_respuesta(respuesta_id: str) -> None:
    asyncio.run(_run(respuesta_id))


async def _run(respuesta_id: str) -> None:
    import uuid  # noqa: PLC0415

    from app.agents.evaluador.agent import evaluar_respuesta as evaluar
    from app.core.db import SessionLocal, engine
    from app.core.logging import setup_logging

    setup_logging()
    try:
        async with SessionLocal() as session:
            await evaluar(session, uuid.UUID(respuesta_id))
    finally:
        await engine.dispose()  # each Celery run gets a fresh event loop


@celery_app.task(name="evaluador.seguimiento")
def evaluar_seguimiento(seguimiento_id: str) -> None:
    asyncio.run(_run_seguimiento(seguimiento_id))


async def _run_seguimiento(seguimiento_id: str) -> None:
    import uuid  # noqa: PLC0415

    from app.agents.evaluador.agent import evaluar_seguimiento as evaluar
    from app.core.db import SessionLocal, engine
    from app.core.logging import setup_logging

    setup_logging()
    try:
        async with SessionLocal() as session:
            await evaluar(session, uuid.UUID(seguimiento_id))
    finally:
        await engine.dispose()


@celery_app.task(name="evaluador.borrador")
def revisar_borrador(borrador_id: str) -> None:
    asyncio.run(_run_borrador(borrador_id))


async def _run_borrador(borrador_id: str) -> None:
    import uuid  # noqa: PLC0415

    from app.agents.evaluador.borrador import revisar_borrador as revisar
    from app.core.db import SessionLocal, engine
    from app.core.logging import setup_logging

    setup_logging()
    try:
        async with SessionLocal() as session:
            await revisar(session, uuid.UUID(borrador_id))
    finally:
        await engine.dispose()
