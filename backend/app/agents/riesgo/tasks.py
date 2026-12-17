import asyncio
import logging
from datetime import timedelta

from app.core.dates import LA_PAZ, ahora
from app.workers.celery_app import celery_app

VENCIDO_DIAS = 7
log = logging.getLogger("sigc.agents.riesgo")


@celery_app.task(name="riesgo.evaluar")
def evaluar(caso_id: str) -> None:
    asyncio.run(_run(caso_id))


@celery_app.task(name="riesgo.diario")
def diario() -> None:
    asyncio.run(_diario())


@celery_app.task(name="semaforo.diario")
def semaforo_diario() -> None:
    asyncio.run(_semaforo())


@celery_app.task(name="riesgo.preventivo")
def preventivo() -> None:
    asyncio.run(_preventivo())


async def _preventivo() -> None:
    from app.core.dates import hoy_la_paz  # noqa: PLC0415
    from app.core.db import SessionLocal, engine  # noqa: PLC0415
    from app.core.logging import setup_logging  # noqa: PLC0415
    from app.services.riesgo_preventivo import alertar  # noqa: PLC0415

    setup_logging()
    try:
        async with SessionLocal() as session:
            await alertar(session, hoy_la_paz())
    finally:
        await engine.dispose()


async def _semaforo() -> None:
    from app.core.dates import hoy_la_paz  # noqa: PLC0415
    from app.core.db import SessionLocal, engine  # noqa: PLC0415
    from app.core.logging import setup_logging  # noqa: PLC0415
    from app.services.semaforo import calcular  # noqa: PLC0415

    setup_logging()
    try:
        async with SessionLocal() as session:
            await calcular(session, hoy_la_paz())
    finally:
        await engine.dispose()


async def _run(caso_id: str) -> None:
    import uuid  # noqa: PLC0415

    from app.agents.riesgo.agent import evaluar_riesgo  # noqa: PLC0415
    from app.core.db import SessionLocal, engine  # noqa: PLC0415
    from app.core.logging import setup_logging  # noqa: PLC0415
    from app.services.riesgo_cola import correr  # noqa: PLC0415

    setup_logging()

    async def una_vez(cid):
        async with SessionLocal() as session:
            await evaluar_riesgo(session, cid)

    try:
        await correr(uuid.UUID(caso_id), una_vez)
    finally:
        await engine.dispose()  # each Celery run gets a fresh event loop


async def primera_del_dia(hoy=None) -> bool:
    """True once per La Paz day: a second Beat or a run by hand does not sweep again (B3-22)."""
    from redis.asyncio import Redis  # noqa: PLC0415

    from app.core.config import settings  # noqa: PLC0415
    from app.core.dates import hoy_la_paz  # noqa: PLC0415

    r = Redis.from_url(settings.redis_url)
    try:
        clave = f"riesgo:diario:{(hoy or hoy_la_paz()).isoformat()}"
        return bool(await r.set(clave, 1, nx=True, ex=2 * 86400))
    finally:
        await r.aclose()


async def _diario(hoy=None) -> None:
    from app.core.db import SessionLocal, engine  # noqa: PLC0415
    from app.core.logging import setup_logging  # noqa: PLC0415

    setup_logging()
    if not await primera_del_dia(hoy):
        return
    try:
        async with SessionLocal() as session:
            await encolar_vencidos(session)
    finally:
        await engine.dispose()


async def encolar_vencidos(session) -> int:
    """Active cases whose latest risk evaluation is older than a week, or that have none; a
    failed one (requiere_revision) does not count. Oldest first, cases still failing last.
    Each candidate's fingerprint is checked here (agent.por_evaluar), so the daily cap counts
    only cases the model has something new to read: an unchanged one (B3-21) or one out of
    attempts on the same text (B3-19) is left out, and either comes back as soon as its text
    changes, even if no trigger marked it."""
    from sqlalchemy import exists, func, select  # noqa: PLC0415

    from app.agents.riesgo.agent import por_evaluar  # noqa: PLC0415
    from app.core.config import settings  # noqa: PLC0415
    from app.models import Caso, Propuesta  # noqa: PLC0415
    from app.models.propuesta import EstadoPropuesta  # noqa: PLC0415
    from app.services.mapa import ACTIVO  # noqa: PLC0415

    if not settings.riesgo_activo:
        return 0

    def del_caso(*cond):
        return (
            Propuesta.agente == "riesgo",
            Propuesta.objeto_tipo == "riesgo_caso",
            Propuesta.objeto_id == Caso.id,
            Propuesta.historica.is_(False),
            *cond,
        )

    ultima = (
        select(func.max(Propuesta.created_at))
        .where(*del_caso(Propuesta.estado != EstadoPropuesta.requiere_revision))
        .scalar_subquery()
    )
    fallida = exists().where(*del_caso(Propuesta.estado == EstadoPropuesta.requiere_revision))
    ahora_ = ahora().astimezone(LA_PAZ)
    corte = ahora_ - timedelta(days=VENCIDO_DIAS)
    candidatos = (
        await session.scalars(
            select(Caso.id)
            .where(ACTIVO, (ultima.is_(None)) | (ultima < corte))
            .order_by(fallida.asc(), ultima.asc().nulls_first(), Caso.id)
        )
    ).all()
    ids = []
    for i in candidatos:
        if len(ids) >= settings.riesgo_diario_max:
            break
        try:
            caso = await session.get(Caso, i)
            nuevo = await por_evaluar(session, caso, ahora_) is not None
        except Exception:  # cannot tell: let the evaluation try (it logs its own failure)
            log.warning("riesgo: no se pudo revisar la huella del caso %s", i, exc_info=True)
            await session.rollback()
            nuevo = True
        session.expunge_all()  # one case at a time in memory
        if nuevo:
            ids.append(i)
    await session.rollback()  # the check only reads; never commit what reading a document cached
    for i in ids:
        evaluar.delay(str(i))
    return len(ids)
