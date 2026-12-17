import asyncio

from app.workers.celery_app import celery_app


@celery_app.task(name="escalamiento.run")
def run_escalamiento() -> dict:
    resultado = asyncio.run(_run())
    enviar_avisos.delay()  # new avisos go out right away, not at the next 15-minute tick
    return resultado


@celery_app.task(name="avisos.enviar")
def enviar_avisos() -> dict:
    return asyncio.run(_enviar())


async def _enviar() -> dict:
    from app.core.db import SessionLocal, engine
    from app.services.envio_avisos import enviar_avisos as enviar

    async with SessionLocal() as session:
        resultado = await enviar(session)
    await engine.dispose()
    return resultado


async def _run() -> dict:
    from app.core.db import SessionLocal, engine
    from app.services.escalamiento import run

    async with SessionLocal() as session:
        resultado = await run(session)
    # Each Celery run gets a fresh event loop; pooled connections must not outlive this one.
    await engine.dispose()
    return resultado
