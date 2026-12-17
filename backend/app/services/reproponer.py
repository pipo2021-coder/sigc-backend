"""Re-propose what the current prompt replaces: retire unreviewed classifier/detector case
proposals of older prompts (v1, v2) and run both agents again (`make reproponer`).

Retired proposals are `rechazada` with no reviewer: the agents' "already answered" checks skip
`MOTIVO_REEMPLAZO`, so the case is proposed again (a human rejection still blocks it)."""

import asyncio
import logging

from sqlalchemy import delete, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.agents import llm
from app.models import Alerta, MuestraRevision, Propuesta
from app.models.alerta import TipoAlerta
from app.models.propuesta import EstadoPropuesta

log = logging.getLogger("sigc.reproponer")
MOTIVO_REEMPLAZO = "Reemplazada por prompt_v3"
# Every retirement text ever written: a proposal retired by an older run is not a human answer.
MOTIVOS_REEMPLAZO = ("Reemplazada por prompt_v2", MOTIVO_REEMPLAZO)
ANTERIORES = ("prompt_v1", "prompt_v2")
_SIN_REVISAR = (EstadoPropuesta.pendiente, EstadoPropuesta.requiere_revision)
TIPOS = (("classifier", "clasificacion_caso"), ("detector", "caso_codice"))


def no_retirada():
    """SQL filter: proposals not retired by a re-proposal run (NULL motivo included)."""
    return or_(Propuesta.motivo.is_(None), Propuesta.motivo.notin_(MOTIVOS_REEMPLAZO))


async def retirar_v1(session: AsyncSession) -> int:
    return await retirar(session, "prompt_v1")


async def retirar(
    session: AsyncSession, version: str, tipos=TIPOS, motivo: str = MOTIVO_REEMPLAZO
) -> int:
    """Retires the unreviewed proposals of `version` (of `tipos`); returns how many."""
    ids = []
    for agente, objeto in tipos:
        filas = await session.scalars(
            select(Propuesta)
            .where(
                Propuesta.agente == agente,
                Propuesta.objeto_tipo == objeto,
                Propuesta.version_prompt == version,
                Propuesta.estado.in_(_SIN_REVISAR),
                Propuesta.revisor_id.is_(None),
            )
            .with_for_update()
        )
        for p in filas:
            p.estado, p.motivo = EstadoPropuesta.rechazada, motivo
            ids.append(p.id)
    if ids:  # their alerts would point at nothing reviewable
        await session.execute(
            delete(Alerta).where(
                Alerta.objeto_id.in_(ids), Alerta.tipo == TipoAlerta.propuesta_nueva
            )
        )
        await session.execute(  # nothing left to decide on them (as reversion)
            delete(MuestraRevision).where(
                MuestraRevision.propuesta_id.in_(ids), ~MuestraRevision.revisada
            )
        )
    await session.commit()
    return len(ids)


async def reproponer(session: AsyncSession, completar=llm.completar_json, texto_hdr=None) -> dict:
    from app.agents.classifier.agent import run as clasificar  # noqa: PLC0415
    from app.agents.detector.agent import run as detectar  # noqa: PLC0415

    retiradas = sum([await retirar(session, v) for v in ANTERIORES])
    resultado = {
        "retiradas": retiradas,
        "classifier": await clasificar(session, completar),
        "detector": await detectar(session, completar, texto_hdr),
    }
    log.info("reproponer: %s", resultado)
    return resultado


async def main() -> None:
    from app.core.db import SessionLocal, engine  # noqa: PLC0415
    from app.core.logging import setup_logging  # noqa: PLC0415

    setup_logging()
    try:
        async with SessionLocal() as session:
            await reproponer(session)
    finally:
        await engine.dispose()


if __name__ == "__main__":
    asyncio.run(main())
