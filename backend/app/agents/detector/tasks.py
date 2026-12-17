import asyncio
import uuid

from celery import Task

from app.agents.detector.agent import TRANSITORIOS
from app.workers.celery_app import celery_app


class _Carga(Task):
    def on_failure(self, exc, task_id, args, kwargs, einfo):
        """Retries ran out: park the upload for a human instead of losing it."""
        documento_id, usuario_id, tipo, nur, *resto = args
        extra = {"caso_id": uuid.UUID(resto[0])} if resto else {}
        asyncio.run(
            _carga_manual(
                uuid.UUID(documento_id),
                uuid.UUID(usuario_id),
                tipo,
                nur,
                type(exc).__name__,
                **extra,
            )
        )


# ~30+ minutes of retries in total (60 s doubling, capped at 15 min, with jitter)
@celery_app.task(
    base=_Carga, name="detector.carga_manual", autoretry_for=TRANSITORIOS,
    retry_backoff=60, retry_backoff_max=900, retry_jitter=True, max_retries=6,
)  # fmt: skip
def carga_manual(
    documento_id: str, usuario_id: str, tipo: str, nur: str | None, caso_id: str | None = None
) -> None:
    caso = uuid.UUID(caso_id) if caso_id else None
    asyncio.run(
        _carga_manual(uuid.UUID(documento_id), uuid.UUID(usuario_id), tipo, nur, caso_id=caso)
    )


async def _carga_manual(
    documento_id, usuario_id, tipo, nur, error_previo=None, caso_id=None
) -> None:
    from app.agents.detector.manual import carga_manual as agente
    from app.core.db import SessionLocal, engine

    try:
        async with SessionLocal() as session:
            await agente(
                session,
                documento_id,
                usuario_id,
                tipo,
                nur,
                error_previo=error_previo,
                caso_id=caso_id,
            )
    finally:
        await engine.dispose()  # each Celery run has its own event loop


@celery_app.task(name="detector.recordar_documentos")
def recordar_documentos() -> dict:
    return asyncio.run(_recordar())


async def _recordar() -> dict:
    from app.core.db import SessionLocal, engine
    from app.services.falta_documento import recordar

    try:
        async with SessionLocal() as session:
            return await recordar(session)
    finally:
        await engine.dispose()  # each Celery run has its own event loop


@celery_app.task(name="alertas.resumen_diario")
def resumen_diario() -> int:
    return asyncio.run(_resumen_diario())


async def _resumen_diario() -> int:
    from app.core.db import SessionLocal, engine
    from app.services.resumen_diario import generar

    try:
        async with SessionLocal() as session:
            return await generar(session)
    finally:
        await engine.dispose()  # each Celery run has its own event loop
