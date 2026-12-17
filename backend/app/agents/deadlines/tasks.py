import asyncio

from app.workers.celery_app import celery_app


@celery_app.task(name="deadlines.run")
def run_deadlines() -> None:
    from app.agents.deadlines.__main__ import main

    asyncio.run(main())
    enviar_alertas.delay()  # new alerts go out right away, not at the next 15-minute tick


@celery_app.task(name="alertas.enviar")
def enviar_alertas() -> dict:
    return asyncio.run(_enviar())


async def _enviar() -> dict:
    from app.core.db import SessionLocal, engine
    from app.services.notificaciones import enviar_pendientes

    async with SessionLocal() as session:
        resultado = await enviar_pendientes(session)
    await engine.dispose()
    return resultado
