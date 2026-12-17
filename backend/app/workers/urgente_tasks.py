import asyncio

from app.workers.celery_app import celery_app


@celery_app.task(name="urgente.reporte_diario")
def reporte_diario() -> None:
    asyncio.run(_reporte_diario())


async def _reporte_diario(reintento: bool = False) -> None:
    from app.core.db import SessionLocal, engine  # noqa: PLC0415
    from app.core.logging import setup_logging  # noqa: PLC0415
    from app.services import reporte_urgente  # noqa: PLC0415

    setup_logging()
    try:
        async with SessionLocal() as session:
            await (reporte_urgente.reintento if reintento else reporte_urgente.correr)(session)
    finally:
        await engine.dispose()  # each Celery run gets a fresh event loop


@celery_app.task(name="urgente.reporte_reintento")
def reporte_reintento() -> None:
    asyncio.run(_reporte_diario(reintento=True))


@celery_app.task(name="urgente.cifras_diarias")
def cifras_diarias() -> None:
    asyncio.run(_cifras_diarias())


async def _cifras_diarias() -> None:
    from app.core.dates import ahora, hoy_la_paz  # noqa: PLC0415
    from app.core.db import SessionLocal, engine  # noqa: PLC0415
    from app.core.logging import setup_logging  # noqa: PLC0415
    from app.services import cifras_diarias as cifras  # noqa: PLC0415

    setup_logging()
    try:
        async with SessionLocal() as session:
            await cifras.guardar(session, hoy_la_paz(), ahora())
    finally:
        await engine.dispose()
