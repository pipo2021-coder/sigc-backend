"""Reiteration agent (E20, simulacro 06/11/2026): marks which points of a new pliego on a case
claim again an open demand of that case, so approving does not add them as new points.

It only annotates the proposal (`contenido["reiteraciones"]`, rule 1); the analyst sees the mark
and can keep a point as new (`nuevos` in the correction). Approval turns a marked point into a
follow-up of its demand (services.carga_codice.crear_demandas)."""

import logging
import uuid
from pathlib import Path

from sqlalchemy import event, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Session

from app.agents import llm
from app.agents.reiteracion.schema import Reiteraciones
from app.core.context import con_propuesta
from app.models import Demanda, Propuesta
from app.models.propuesta import EstadoPropuesta
from app.services.estados import DEMANDA_ABIERTA_O_INCUMPLIDA
from app.services.notificaciones import avisar_propuesta_nueva

log = logging.getLogger("sigc.agents.reiteracion")
AGENTE = "reiteracion"
PROMPT_VERSION = "prompt_v1"
PROMPT = (Path(__file__).parent / f"{PROMPT_VERSION}.md").read_text(encoding="utf-8")
COLA = "marcar_reiteracion"
REVISABLES = (EstadoPropuesta.pendiente, EstadoPropuesta.requiere_revision)


def encolar(session, p: Propuesta) -> None:
    """Marks `p` once it is committed (the proposal needs its id and its case's demands)."""
    session.info.setdefault(COLA, []).append(p)


@event.listens_for(Session, "after_commit")
def _encolar(session: Session) -> None:
    if session.in_nested_transaction():  # a savepoint release is not a commit
        return
    for p in session.info.pop(COLA, None) or ():
        if p.id is None:
            continue
        try:
            from app.agents.reiteracion.tasks import marcar as tarea  # noqa: PLC0415

            tarea.delay(str(p.id))
        except Exception:  # queue down: the points just stay new, as before E20
            log.warning("no se pudo encolar la reiteración", exc_info=True)


@event.listens_for(Session, "after_soft_rollback")
def _olvidar(session: Session, previous) -> None:
    if previous.parent is None:
        session.info.pop(COLA, None)


def puntos_y_caso(p: Propuesta) -> tuple[uuid.UUID, list[dict]] | None:
    """The case a pliego proposal adds points to, and those points; None for anything else."""
    c = p.contenido or {}
    if p.objeto_tipo == "pliego_caso" and c.get("tipo") in (None, "pliego"):
        return p.objeto_id, c.get("puntos") or []
    if p.objeto_tipo == "reactivacion_caso":
        d = (c.get("deteccion_original") or {}).get("deteccion") or {}
        if d.get("tipo") == "pliego" and c.get("caso_destino"):
            return uuid.UUID(c["caso_destino"]), d.get("puntos") or []
    return None


def armar_usuario(abiertos: list[tuple[int, str]], puntos: list[dict]) -> str:
    return (
        "PUNTOS ABIERTOS DEL CASO:\n"
        + "\n".join(f"{n}. {t}" for n, t in abiertos)
        + "\n\nPUNTOS DEL DOCUMENTO NUEVO:\n"
        + "\n".join(f"{i}. {p.get('texto', '')}" for i, p in enumerate(puntos, start=1))
    )


async def marcar(
    session: AsyncSession, propuesta_id: uuid.UUID, completar=llm.completar_json
) -> dict | None:
    """Writes and returns the marks, then applies the proposal: it waited for them
    (detector.aplicar_si_no_espera). None when there is nothing to compare (every point is new)
    or the model fails: then it is marked `salida_invalida` and waits for a person (spec
    decision 2), since nobody would see the points it repeats."""
    marcas = await _marcar(session, propuesta_id, completar)
    p = await session.get(Propuesta, propuesta_id, with_for_update=True, populate_existing=True)
    from app.services import aprobacion_automatica  # noqa: PLC0415

    if p is not None and await aprobacion_automatica.intentar(session, p):
        await avisar_propuesta_nueva(session, p)  # a reactivation: "reactivó el caso"
    await session.commit()
    return marcas


def _sin_marcas(p: Propuesta) -> None:
    """The model gave no usable marks: `intentar` sees `salida_invalida` and leaves it alone."""
    revision = list((p.contenido or {}).get("revision") or [])
    if "salida_invalida" not in revision:
        revision.append("salida_invalida")
    p.contenido = {**p.contenido, "revision": revision}


async def _marcar(session: AsyncSession, propuesta_id: uuid.UUID, completar) -> dict | None:
    p = await session.get(Propuesta, propuesta_id, with_for_update=True)  # vs. an approval
    if p is None or p.estado not in REVISABLES:
        return None
    par = puntos_y_caso(p)
    if par is None or not par[1]:
        return None
    caso_id, puntos = par
    abiertos = [
        (n, t)
        for n, t in await session.execute(
            select(Demanda.numero, Demanda.texto)
            .where(Demanda.caso_id == caso_id, Demanda.estado.in_(DEMANDA_ABIERTA_O_INCUMPLIDA))
            .order_by(Demanda.numero)
        )
    ]
    if not abiertos:
        return None
    contexto = {"n": len(puntos), "numeros": {n for n, _ in abiertos}}
    try:
        res = await completar(
            PROMPT, armar_usuario(abiertos, puntos), Reiteraciones, contexto=contexto
        )
    except Exception as e:  # provider down: the points stay new; no text in the log
        log.warning("reiteracion: error del modelo (%s)", type(e).__name__)
        _sin_marcas(p)
        return None
    if res.datos is None:
        _sin_marcas(p)
        return None
    marcas = {
        "caso_id": str(caso_id),
        "version": PROMPT_VERSION,
        "puntos": {str(i): n for i, n in enumerate(res.datos.puntos) if n is not None},
        "justificacion": res.datos.justificacion,
    }
    p.contenido = {**p.contenido, "reiteraciones": marcas}
    await session.commit()
    with con_propuesta(p.id):
        log.info("reiteracion", extra={"tokens": res.tokens, "marcados": len(marcas["puntos"])})
    return marcas
