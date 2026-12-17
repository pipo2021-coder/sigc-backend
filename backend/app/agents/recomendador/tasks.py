import asyncio
import logging

from app.core.config import settings
from app.workers.celery_app import celery_app

log = logging.getLogger("sigc.agents.recomendador")


def _apagado() -> bool:
    if not settings.recomendador_activo:  # spec §4.4: on only after measuring its evals
        log.info("recomendador apagado (RECOMENDADOR_ACTIVO=false): no se llama al modelo")
    return not settings.recomendador_activo


@celery_app.task(name="recomendador.caso")
def caso(caso_id: str, usuario_id: str | None = None) -> None:
    if not _apagado():
        asyncio.run(_run(caso_id, usuario_id))


@celery_app.task(name="recomendador.inicial")
def inicial(caso_id: str) -> None:
    """First reading of a case that has none yet (the daily run only covers the urgent ones)."""
    if not _apagado():
        asyncio.run(_run(caso_id, solo_si_falta=True))


@celery_app.task(name="recomendador.urgentes")
def urgentes() -> None:
    if not _apagado():
        asyncio.run(_run(None))


async def _run(
    caso_id: str | None, usuario_id: str | None = None, solo_si_falta: bool = False
) -> None:
    import uuid  # noqa: PLC0415

    from app.agents.recomendador import agent  # noqa: PLC0415
    from app.core.db import SessionLocal, engine  # noqa: PLC0415
    from app.core.logging import setup_logging  # noqa: PLC0415
    from app.services import reporte_urgente  # noqa: PLC0415

    setup_logging()
    try:
        async with SessionLocal() as session:
            if caso_id is None:
                await reporte_urgente.marcar_recomendador("running")  # the report waits (B4-25)
                try:
                    await agent.urgentes(session)
                finally:
                    await reporte_urgente.marcar_recomendador("done")
            elif solo_si_falta:
                from app.models import RecomendacionCaso  # noqa: PLC0415

                if await session.get(RecomendacionCaso, uuid.UUID(caso_id)) is None:
                    await agent.generar(session, uuid.UUID(caso_id))
            else:
                quien = uuid.UUID(usuario_id) if usuario_id else None  # «Volver a generar» (B4-28)
                await agent.generar(session, uuid.UUID(caso_id), forzar=True, usuario_id=quien)
    finally:
        await engine.dispose()  # each Celery run gets a fresh event loop
