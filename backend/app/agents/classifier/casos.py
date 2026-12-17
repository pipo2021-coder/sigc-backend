"""Classifier over existing cases: CÓDICE, manual and media-born cases with no sector or phase.

Same prompt, schema and validation as the SIMAT mode. It only writes `propuesta` rows
(`clasificacion_caso_existente`); on approval services/propuestas.py fills the empty fields only.
"""

import asyncio
import logging

from sqlalchemy import exists, or_, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.agents import llm
from app.agents.classifier.agent import (
    AGENTE,
    PROMPT_VERSION,
    armar_contenido,
    cargar_catalogos,
    instrucciones,
)
from app.agents.classifier.schema import Clasificacion
from app.agents.normalizer.agent import load_context
from app.core.config import settings
from app.core.db import engine
from app.models import Caso, CasoDocumento, Documento, Fase, Propuesta
from app.models.base import Origen
from app.models.propuesta import EstadoPropuesta
from app.services import aprobacion_automatica
from app.services.carga_simat import institucion_simat

log = logging.getLogger("sigc.agents.classifier")
OBJETO = "clasificacion_caso_existente"
LOCK_KEY = 4_200_121  # advisory lock: one run at a time (Beat + manual `make classify-casos`)
LOTE = 50
MAX_TEXTO = 8_000


async def texto_del_caso(session: AsyncSession, caso: Caso) -> str:
    docs = await session.scalars(
        select(Documento.texto_extraido)
        .join(CasoDocumento, CasoDocumento.documento_id == Documento.id)
        .where(CasoDocumento.caso_id == caso.id, Documento.texto_extraido.is_not(None))
        .order_by(CasoDocumento.created_at)
    )
    partes = [f"Título: {caso.titulo}"]
    if caso.descripcion:
        partes.append(f"Descripción: {caso.descripcion}")
    partes += docs
    return "\n".join(partes)[:MAX_TEXTO]  # full text, contacts included (Álvaro, 2026-10-30)


async def run_casos(session: AsyncSession, completar=llm.completar_json) -> dict[str, int]:
    # Session-level locks belong to one connection, so it gets its own, held for the whole run.
    async with engine.connect() as lock:
        if not await lock.scalar(text("SELECT pg_try_advisory_lock(:k)"), {"k": LOCK_KEY}):
            log.info("classifier casos: otra corrida en curso, se omite")
            return {"omitido": 1}
        await lock.commit()  # do not sit idle in a transaction for the whole run
        try:
            return await _run(session, completar)
        finally:
            await lock.scalar(text("SELECT pg_advisory_unlock(:k)"), {"k": LOCK_KEY})


async def _run(session: AsyncSession, completar) -> dict[str, int]:
    conteo = {"casos": 0, "propuestas": 0}
    duena = await institucion_simat(session)  # these proposals are only reviewable by the owner
    if duena is None:
        return conteo
    # Any earlier proposal (even rejected) excludes the case: a human already answered.
    casos = list(
        await session.scalars(
            select(Caso)
            .where(
                # ia: a case born from a media proposal (ensayo 06/11/2026, no phase)
                Caso.origen.in_((Origen.codice, Origen.manual, Origen.ia)),
                Caso.institucion_propietaria_id == duena,
                or_(Caso.sector_id.is_(None), Caso.fase.is_(None)),
                ~exists().where(
                    Propuesta.objeto_tipo == OBJETO,
                    Propuesta.objeto_id == Caso.id,
                    Propuesta.historica.is_(False),
                ),
            )
            .order_by(Caso.created_at.desc())
            .limit(LOTE)
        )
    )
    conteo["casos"] = len(casos)
    conteo["propuestas"] = await _proponer(session, casos, completar)
    return conteo


async def _proponer(
    session: AsyncSession, casos: list[Caso], completar, motivo: str | None = None
) -> int:
    if not casos:
        return 0
    ctx = await load_context(session)
    catalogos = await cargar_catalogos(session)
    sistema = instrucciones(catalogos)
    textos = [await texto_del_caso(session, c) for c in casos]
    limite = asyncio.Semaphore(settings.llm_concurrency)

    async def clasificar(texto: str):
        async with limite:
            return await completar(sistema, texto, Clasificacion, contexto=catalogos)

    resultados = await asyncio.gather(*map(clasificar, textos), return_exceptions=True)
    n = 0
    for caso, res in zip(casos, resultados, strict=True):
        if isinstance(res, Exception):
            # Provider down or rejecting: nothing is saved, the next run retries the case.
            log.warning(
                "classifier casos: caso %s sin clasificar (%s)", caso.codigo, type(res).__name__
            )
            continue
        contenido, revisar = armar_contenido(res, ctx)
        if motivo:
            contenido["motivo"] = motivo
            await _solo_si_sube(session, caso, contenido)
        p = nueva_propuesta(caso.id, res, contenido, revisar)
        session.add(p)
        await session.flush()
        await aprobacion_automatica.intentar(session, p)
        n += 1
    await session.commit()
    log.info("classifier casos: %s propuestas (%s)", n, motivo or "barrido")
    return n


def nueva_propuesta(caso_id, res, contenido: dict, revisar: list) -> Propuesta:
    """Shared with scripts/pasada_historica.py."""
    return Propuesta(
        agente=AGENTE,
        version_prompt=PROMPT_VERSION,
        objeto_tipo=OBJETO,
        objeto_id=caso_id,
        contenido=contenido,
        confianza=res.datos.confianza if res.datos else None,
        justificacion=res.datos.justificacion if res.datos else "La salida no validó.",
        estado=EstadoPropuesta.requiere_revision if revisar else EstadoPropuesta.pendiente,
    )


async def _solo_si_sube(session: AsyncSession, caso: Caso, contenido: dict) -> None:
    """A re-classification may only raise the phase: drop a lower or equal one from the proposal."""
    cls = contenido.get("clasificacion")
    if not cls or not cls.get("fase") or not caso.fase:
        return
    orden = dict(
        (
            await session.execute(
                select(Fase.codigo, Fase.orden).where(Fase.codigo.in_((cls["fase"], caso.fase)))
            )
        ).all()
    )
    if (orden.get(cls["fase"]) or 0) <= (orden.get(caso.fase) or 0):
        cls["fase"] = None


async def reclasificar(
    session: AsyncSession,
    caso_ids: list,
    completar=llm.completar_json,
    motivo: str = "escalamiento",
) -> int:
    """Re-run the classifier over given cases (e.g. after an escalation climb); skips a case that
    already has a proposal waiting for a human, or belongs to another institution (rule 8)."""
    duena = await institucion_simat(session)
    if duena is None:
        return 0
    casos = list(
        await session.scalars(
            select(Caso).where(
                Caso.id.in_(caso_ids),
                Caso.institucion_propietaria_id == duena,
                ~exists().where(
                    Propuesta.objeto_tipo == OBJETO,
                    Propuesta.objeto_id == Caso.id,
                    Propuesta.historica.is_(False),
                    Propuesta.estado.in_(
                        (EstadoPropuesta.pendiente, EstadoPropuesta.requiere_revision)
                    ),
                ),
            )
        )
    )
    return await _proponer(session, casos, completar, motivo)
