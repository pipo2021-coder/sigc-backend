import asyncio
import logging

from app.workers.celery_app import celery_app


@celery_app.task(name="prisma.importar")
def importar_prisma(forzar: bool = False, aceptar_desde: int | None = None) -> dict:
    from app.services.fallas import vigilar

    return vigilar("prisma", lambda: asyncio.run(_importar(forzar, aceptar_desde)))


@celery_app.task(name="embeddings.demanda")
def embeber_demanda(demanda_id: str) -> dict:
    return asyncio.run(_embeber_demanda(demanda_id))


async def _embeber_demanda(demanda_id: str) -> dict:
    import uuid

    from app.agents.normalizer.__main__ import build_embedder
    from app.core.db import SessionLocal, engine
    from app.core.logging import setup_logging
    from app.services.embeddings import embeber_demandas

    setup_logging()
    try:
        async with SessionLocal() as session:
            r = await embeber_demandas(session, build_embedder(), [uuid.UUID(demanda_id)])
            await session.commit()
            return r
    finally:
        await engine.dispose()


async def _importar(forzar: bool = False, aceptar_desde: int | None = None) -> dict:
    from app.core.db import SessionLocal, engine
    from app.core.logging import setup_logging
    from app.integrations.prisma import leer_proyectos
    from app.services.prisma import importar

    setup_logging()
    try:
        filas = await leer_proyectos()
        async with SessionLocal() as session:
            resultado = await importar(session, filas, forzar=forzar, aceptar_desde=aceptar_desde)
            await session.commit()
            try:  # the import is already committed; embedding trouble must not undo it
                from app.agents.normalizer.__main__ import build_embedder
                from app.services.embeddings import embeber_cambiados, embeber_demandas

                embedder = build_embedder()
                resultado["embeddings"] = await embeber_cambiados(session, embedder)
                # Demands whose per-demand enqueue failed.
                resultado["embeddings_demandas"] = await embeber_demandas(session, embedder)
                await session.commit()
            except Exception:
                # Drop half-paired vectors and leave the session usable for the alerts.
                await session.rollback()
                logging.getLogger(__name__).warning(
                    "embeddings de proyectos fallaron", exc_info=True
                )
            try:  # same: alerts are derived data, the import stands
                from app.services.panorama import recalcular_alertas

                resultado["alertas"] = await recalcular_alertas(session)
            except Exception:
                await session.rollback()
                logging.getLogger(__name__).warning("alertas de inversión fallaron", exc_info=True)
    finally:
        # Each Celery run gets a fresh event loop; pooled connections must not outlive this one.
        await engine.dispose()
    return resultado
