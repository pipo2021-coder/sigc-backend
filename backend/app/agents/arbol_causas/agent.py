"""Cause-tree agent: from the case text proposes the central problem and cited causes.

It inserts a `propuesta` (project rule) that the system applies at once, like every type;
an invalid output waits in Validación. A cause whose quote is not in
the text the model saw is dropped.
"""

import logging
import re
from pathlib import Path
from uuid import UUID

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.agents import llm
from app.agents.arbol_causas.schema import ArbolCausas
from app.agents.riesgo.agent import _citada, _normal
from app.agents.riesgo.texto import texto_del_caso
from app.core.context import con_propuesta
from app.core.dates import ahora
from app.models import Caso, Propuesta
from app.models.propuesta import EstadoPropuesta
from app.services import aprobacion_automatica, arbol_causas

log = logging.getLogger("sigc.agents.arbol_causas")
AGENTE = "arbol_causas"
PROMPT_VERSION = "prompt_v1"
PROMPT = (Path(__file__).parent / f"{PROMPT_VERSION}.md").read_text(encoding="utf-8")
OBJETO = arbol_causas.OBJETO


def _propuesta(caso_id: UUID, res, texto: str, fallo: str) -> Propuesta:
    base = {
        "agente": AGENTE,
        "version_prompt": PROMPT_VERSION,
        "objeto_tipo": OBJETO,
        "objeto_id": caso_id,
    }
    datos = res.datos
    causas = []
    if datos is not None:
        visto = _normal(re.sub(r"\s+", " ", texto))
        causas = [c.model_dump() for c in datos.causas if _citada(c.cita, visto)]
    if not causas:
        error = res.error if datos is None else "Ninguna causa tiene cita en el expediente."
        return Propuesta(
            **base,
            contenido={
                "error": error,
                "intentos": res.intentos,
                "tokens": res.tokens,
                "revision": ["salida_invalida"],  # no usable tree: waits for a person
            },
            justificacion=fallo if datos is None else error,
            estado=EstadoPropuesta.requiere_revision,
        )
    return Propuesta(
        **base,
        contenido={
            "problema": datos.problema,
            "causas": causas,
            "descartadas": len(datos.causas) - len(causas),
            "intentos": res.intentos,
            "tokens": res.tokens,
        },
        confianza=datos.confianza,
        justificacion=datos.problema,
        estado=EstadoPropuesta.pendiente,
    )


async def proponer_arbol(session: AsyncSession, caso_id: UUID) -> Propuesta | None:
    caso = await session.get(Caso, caso_id)
    if caso is None or caso.estado == "cerrado" or await arbol_causas.pendiente(session, caso_id):
        return None  # read-only once closed; one pending proposal per case
    texto = await texto_del_caso(session, caso)
    try:
        res = await llm.completar_json(PROMPT, texto, ArbolCausas, agente=AGENTE)
        fallo = "La salida no validó."
    except Exception as e:  # provider down: keep it visible for a human, no text in the log
        log.warning("arbol_causas: error del modelo (%s)", type(e).__name__)
        res, fallo = llm.Resultado(None, 0, 0, type(e).__name__), "Error del modelo"
    p = _propuesta(caso_id, res, texto, fallo)
    # A failed earlier attempt is superseded by this one: Validación keeps only the newest.
    await session.execute(
        update(Propuesta)
        .where(
            Propuesta.objeto_tipo == OBJETO,
            Propuesta.objeto_id == caso_id,
            Propuesta.estado == EstadoPropuesta.requiere_revision,
        )
        .values(
            estado=EstadoPropuesta.rechazada, revisado_at=ahora(),
            motivo="Reemplazada por un nuevo intento del agente (el anterior falló).",
        )
    )  # fmt: skip
    session.add(p)
    await session.flush()
    with con_propuesta(p.id):
        log.info("arbol_causas", extra={"tokens": res.tokens})
    await aprobacion_automatica.intentar(session, p)
    await session.commit()
    return p


async def casos_sin_arbol(session: AsyncSession, limite: int) -> list[UUID]:
    """Active cases with no tree and no attempt in the last week, newest first."""
    return list(
        await session.scalars(
            select(Caso.id)
            .where(*arbol_causas.por_generar())
            .order_by(Caso.created_at.desc())
            .limit(limite)
        )
    )
