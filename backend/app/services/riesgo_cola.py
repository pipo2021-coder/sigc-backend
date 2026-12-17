"""Risk re-evaluation queue: facts mark a case, commit enqueues it, one run per case."""

import logging
from collections.abc import Awaitable, Callable

from redis.asyncio import Redis
from sqlalchemy import event, text
from sqlalchemy.orm import Session

from app.core.config import settings
from app.core.db import engine

log = logging.getLogger(__name__)
_CLAVE = text("select pg_try_advisory_lock(hashtextextended('riesgo:' || :c, 0))")
_LIBERAR = text("select pg_advisory_unlock(hashtextextended('riesgo:' || :c, 0))")


def marcar(session, caso_id) -> None:
    """Remember the case; the evaluation is queued only once the transaction commits."""
    session.info.setdefault("riesgo", set()).add(caso_id)


def marcar_reclasificacion(session, caso_id) -> None:
    """Same deferral for re-classification: an escalation climb may change the case phase."""
    session.info.setdefault("reclasificar", set()).add(caso_id)


def marcar_envio(session, que: str = "avisos") -> None:
    """An urgent aviso/alert was composed: its send (`avisos` or `alertas`) is dispatched on
    commit, not at the next tick."""
    session.info.setdefault("envios_urgentes", set()).add(que)


@event.listens_for(Session, "after_commit")
def _encolar(session: Session) -> None:
    if session.in_nested_transaction():  # a savepoint release is not a commit
        return
    ids = session.info.pop("riesgo", None)
    rec = session.info.pop("reclasificar", None)
    for que in session.info.pop("envios_urgentes", ()):
        try:
            if que == "alertas":
                from app.agents.deadlines.tasks import enviar_alertas as tarea  # noqa: PLC0415
            else:
                from app.agents.escalamiento.tasks import enviar_avisos as tarea  # noqa: PLC0415
            tarea.delay()
        except Exception:
            log.warning("no se pudo encolar el envío de %s", que, exc_info=True)
    if ids:
        try:
            from app.agents.riesgo.tasks import evaluar  # noqa: PLC0415

            from app.agents.recomendador.tasks import inicial  # noqa: PLC0415

            for i in ids:
                evaluar.delay(str(i))
                inicial.delay(str(i))  # no-op once the case has its recommendations
        except Exception:  # queue down must not fail the request
            log.warning("no se pudo encolar la evaluación de riesgo", exc_info=True)
    if rec:
        try:
            from app.agents.classifier.tasks import clasificar_casos  # noqa: PLC0415

            clasificar_casos.delay([str(i) for i in rec], motivo="escalamiento")
        except Exception:
            log.warning("no se pudo encolar la reclasificación", exc_info=True)


@event.listens_for(Session, "after_soft_rollback")
def _olvidar(session: Session, previous) -> None:
    if previous.parent is None:  # a savepoint rollback keeps the outer transaction's ids
        session.info.pop("riesgo", None)
        session.info.pop("reclasificar", None)
        session.info.pop("envios_urgentes", None)


async def correr(caso_id, evaluar: Callable[..., Awaitable]) -> bool:
    """Run `evaluar(caso_id)` unless another worker holds the case: then leave a flag so that
    worker runs once more when done. The lock is session-level, so it gets its own connection
    (the evaluation commits and would hand its pooled connection back)."""
    otra = f"riesgo:otra:{caso_id}"
    r = Redis.from_url(settings.redis_url)
    try:
        async with engine.connect() as conn:
            conn = await conn.execution_options(isolation_level="AUTOCOMMIT")
            await r.set(otra, 1, ex=3600)  # flag first: a holder finishing now still sees it
            while True:
                if not (await conn.execute(_CLAVE, {"c": str(caso_id)})).scalar():
                    return False
                try:
                    while await r.getdel(otra):  # consume the flag (ours or a waiter's), then run
                        await evaluar(caso_id)
                except BaseException:
                    await r.delete(otra)  # a failed run leaves no flag; the daily sweep retries
                    raise
                finally:
                    await conn.execute(_LIBERAR, {"c": str(caso_id)})
                if not await r.exists(otra):  # a waiter flagged between our last check and unlock
                    return True
    finally:
        await r.aclose()
