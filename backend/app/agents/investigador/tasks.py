"""Re-research of one card, queued by an analyst from its record (B2-43)."""

import asyncio
import logging
import uuid
from datetime import datetime

from app.core.dates import ahora
from app.services.gasto_ia import investigador_habilitado
from app.workers.celery_app import celery_app

log = logging.getLogger("sigc.agents.investigador")


@celery_app.task(name="investigador.reinvestigar")
def reinvestigar(
    conocimiento_id: str, estado_previo: str = "pendiente", vence_previo: str | None = None
) -> None:
    vence = datetime.fromisoformat(vence_previo) if vence_previo else None
    asyncio.run(_run(conocimiento_id, estado_previo, vence))


async def reinvestigar_ficha(
    session,
    conocimiento_id: uuid.UUID,
    estado_previo: str = "pendiente",
    vence_previo: datetime | None = None,
) -> None:
    """`estado_previo`/`vence_previo`: what the card goes back to if nothing is saved."""
    from app.models.conocimiento import Conocimiento  # noqa: PLC0415

    # another run holding the row skips this one: the paid call happens once
    c = await session.get(Conocimiento, conocimiento_id, with_for_update={"skip_locked": True})
    if c is None or c.estado != "en_cola":
        return
    c.estado, c.vence_at = "investigando", ahora()  # vence_at: start time while investigating
    await session.commit()
    previo = estado_previo, vence_previo
    try:
        await _investigar(session, c, previo)
    except Exception as e:  # any failure: undo the half-done work, never leave it investigating
        log.warning("investigador: reinvestigación fallida (%s)", type(e).__name__)
        await session.rollback()
        c = await session.get(Conocimiento, conocimiento_id, populate_existing=True)
        if c is not None and c.estado == "investigando":
            c.estado, c.vence_at = previo
            await session.commit()


async def _investigar(session, c, previo) -> None:
    from app.agents.investigador.agent import investigar  # noqa: PLC0415
    from app.agents.investigador.schema import ItemInvestigar  # noqa: PLC0415
    from app.services.carga_simat import institucion_simat  # noqa: PLC0415

    if await investigador_habilitado(session):
        actor = c.tipo in ("organizacion", "persona")
        datos = (c.datos or {}) if c.tipo == "persona" else {}
        extra = {k: v[:120] for k in ("cargo", "representa") if isinstance(v := datos.get(k), str)}
        item = ItemInvestigar(nombre=c.nombre[:150], tipo=c.tipo, rol="actor" if actor else "cita",
                              **extra)  # fmt: skip
        await investigar(session, [item], await institucion_simat(session))
    # nothing saved (no budget, filtered, or a fully corrected card): back to what it was;
    # a failed call already left it pending
    if c.estado == "investigando":
        c.estado, c.vence_at = previo
    await session.commit()


async def _run(conocimiento_id: str, estado_previo: str, vence_previo: datetime | None) -> None:
    from app.core.db import SessionLocal, engine  # noqa: PLC0415
    from app.core.logging import setup_logging  # noqa: PLC0415

    setup_logging()
    try:
        async with SessionLocal() as session:
            await reinvestigar_ficha(
                session, uuid.UUID(conocimiento_id), estado_previo, vence_previo
            )
    finally:
        await engine.dispose()  # each Celery run gets a fresh event loop
