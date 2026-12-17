import asyncio

from app.workers.celery_app import celery_app


async def _en_sesion(fn):
    from app.core.db import SessionLocal, engine

    async with SessionLocal() as session:
        resultado = await fn(session)
    # Each Celery run gets a fresh event loop; pooled connections must not outlive this one.
    await engine.dispose()
    return resultado


@celery_app.task(name="sync_simat.encolar")
def encolar_simat() -> dict:
    from app.services.sync_simat import encolar

    return asyncio.run(_en_sesion(encolar))


@celery_app.task(name="sync_simat.enviar")
def enviar_simat() -> dict:
    from app.services.simat_envio import enviar_pendientes

    return asyncio.run(_en_sesion(enviar_pendientes))


@celery_app.task(name="simat.conciliar")
def conciliar_simat() -> dict:
    from app.services.simat_conciliacion import conciliar

    return asyncio.run(_en_sesion(conciliar))


@celery_app.task(name="simat.extraer")
def extraer_simat() -> dict:
    """Nightly whole read of the SIMAT into staging (read-only there); a failed read keeps the
    previous copy and is dated for the Histórico (B5-17, B5-23)."""
    from app.integrations.simat.extract import extraer

    return asyncio.run(_en_sesion(extraer))


def reintentar_simat() -> int:
    """Not scheduled: run by hand after fixing the data (make simat-reintentar)."""
    from app.services.simat_envio import reintentar_errores

    return asyncio.run(_en_sesion(reintentar_errores))
