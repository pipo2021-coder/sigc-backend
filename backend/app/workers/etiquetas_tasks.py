import asyncio
import logging

from app.workers.celery_app import celery_app

log = logging.getLogger("sigc.workers.etiquetas")


@celery_app.task(name="etiquetas.diario")
def diario() -> None:
    asyncio.run(_diario())


async def _diario() -> None:
    from app.core.db import SessionLocal, engine  # noqa: PLC0415
    from app.core.logging import setup_logging  # noqa: PLC0415
    from app.services import etiquetas, filtro_detector  # noqa: PLC0415

    setup_logging()
    async with SessionLocal() as session:
        await etiquetas.etiquetar_todo(session)
        await session.commit()
        try:  # a failed suggestion never costs the labels, already committed
            await filtro_detector.proponer(session)
        except Exception:
            await session.rollback()
            log.exception("detector filter suggestion failed")
    await engine.dispose()  # each Celery run has its own event loop
