"""Ground-truth labels: analyst decision, case outcome (risk) and detector misses.

Precedence (spec decision 1): codice and desenlace beat analista; a labeler never overwrites
codice/desenlace/carga, and codice/desenlace may replace an analista label.
"""

import contextlib
import logging
import uuid
from datetime import date, timedelta

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.agents.detector.agent import pasa_filtro
from app.core.config import settings
from app.core.dates import hoy_la_paz
from app.integrations.codice import connect_codice, fuentes_activas
from app.models import Auditoria, Caso, CasoHdr, Etiqueta, Propuesta
from app.models.aprendizaje import FuenteEtiqueta
from app.models.base import Origen
from app.models.propuesta import EstadoPropuesta
from app.models.staging import StagingCodiceDocumento
from app.services import etiquetas_codice, parecidos_desenlace

log = logging.getLogger("sigc.services.etiquetas")


async def _guardar(
    session: AsyncSession, p: Propuesta, fuente: FuenteEtiqueta, correcta: bool, detalle: dict
) -> Etiqueta | None:
    """Writes the label; a codice/desenlace/carga one already there is returned untouched."""
    previa = await session.scalar(select(Etiqueta).where(Etiqueta.propuesta_id == p.id))
    if previa is not None and previa.fuente not in (fuente, FuenteEtiqueta.analista):
        return previa
    e = previa or Etiqueta(propuesta_id=p.id)
    e.fuente, e.correcta, e.detalle = fuente, correcta, detalle
    session.add(e)
    await session.flush()
    return e


async def _cierre_del_sistema(session: AsyncSession, p: Propuesta) -> bool:
    """Closed by the system (nothing to apply, B1-20) or with an annulled case: no verdict on
    the agent, so no label."""
    from app.services.aprobacion_automatica import id_sistema  # noqa: PLC0415 (import cycle)
    from app.services.reversion import ANULADO  # noqa: PLC0415 (import cycle)

    return p.motivo == ANULADO or (
        p.revisor_id is not None and p.revisor_id == await id_sistema(session)
    )


def _retirada(p: Propuesta) -> bool:
    """Withdrawn unreviewed by a prompt change (`reproponer.retirar`): no verdict on the AI."""
    from app.services.reproponer import MOTIVOS_REEMPLAZO  # noqa: PLC0415 (import cycle)

    return (
        p.estado == EstadoPropuesta.rechazada
        and p.revisor_id is None
        and p.motivo in MOTIVOS_REEMPLAZO
    )


async def etiquetar_analista(session: AsyncSession, p: Propuesta) -> Etiqueta | None:
    if p.estado == EstadoPropuesta.aprobada and not p.aprobada_por_sistema:
        correcta = True
    elif _retirada(p):  # B5-60; an "incorrecta" the daily run wrote before this rule goes
        vieja = await session.scalar(
            select(Etiqueta).where(
                Etiqueta.propuesta_id == p.id, Etiqueta.fuente == FuenteEtiqueta.analista
            )
        )
        if vieja is not None:
            await session.delete(vieja)  # through the ORM: the removal is audited (rule 5)
            await session.flush()
        return None
    elif p.estado == EstadoPropuesta.rechazada and await _cierre_del_sistema(session, p):
        return None
    elif p.estado in (EstadoPropuesta.corregida, EstadoPropuesta.rechazada):
        correcta = False
    else:
        return None
    return await _guardar(  # a codice/desenlace label already there wins (decision 1)
        session, p, FuenteEtiqueta.analista, correcta, {"estado": p.estado.value}
    )


async def _fecha_cierre(session: AsyncSession, caso: Caso) -> date | None:
    """Earliest audited change of the case's estado to cerrado/vigilancia (rule 5), else None."""
    fecha = await session.scalar(
        select(func.min(Auditoria.fecha)).where(
            Auditoria.objeto_tipo == "caso",
            Auditoria.objeto_id == str(caso.id),
            Auditoria.accion == "actualizar",
            Auditoria.despues["estado"].astext.in_(["cerrado", "vigilancia"]),
            Auditoria.antes["estado"].astext.is_distinct_from(Auditoria.despues["estado"].astext),
        )
    )
    return fecha.date() if fecha else None


async def etiquetar_riesgo(
    session: AsyncSession, p: Propuesta, ventana_dias: int | None = None
) -> Etiqueta | None:
    """Was the proposed risk level right, judged by what happened in its window?

    Window = [proposal date, + ventana_dias]; for historical proposals the anchor is the case's
    own date (created_at is just the batch time). Measures in the window decide first; otherwise
    nothing is said until the window ends, except a critical call on a case that already closed.
    A settled desenlace label is never recomputed.
    """
    ventana = settings.riesgo_ventana_dias if ventana_dias is None else ventana_dias
    nivel = ((p.contenido or {}).get("calculo") or {}).get("nivel")
    caso = await session.get(Caso, p.objeto_id) if p.objeto_id else None
    if nivel is None or caso is None:
        return None
    previa = await session.scalar(select(Etiqueta).where(Etiqueta.propuesta_id == p.id))
    if previa is not None and previa.fuente != FuenteEtiqueta.analista:
        return previa
    desde = (caso.fecha_inicio if p.historica else None) or p.created_at.date()
    hasta = desde + timedelta(days=ventana)
    d, _ = await parecidos_desenlace.desenlace(session, caso, desde, hasta)
    if d == "resuelto":
        cierre = await _fecha_cierre(session, caso)
        if cierre is None:
            if nivel == "critico":
                return None  # closed with no audited change (imported): date unknown, no guess
        elif cierre > hasta:
            d = "abierto"  # it closed after the window: calm while it lasted
    if d == "abierto" and hoy_la_paz() <= hasta:
        return None  # window still open
    if d == "medidas_de_hecho":
        errada = nivel in ("bajo", "medio")
    else:
        errada = nivel == "critico" and d == "resuelto"
    return await _guardar(
        session, p, FuenteEtiqueta.desenlace, not errada, {"nivel": nivel, "desenlace": d}
    )


async def falsos_negativos(
    session: AsyncSession, institucion_id: uuid.UUID, palabras: list[str] | None = None
) -> list[dict]:
    """Manual/SIMAT cases of the institution whose HDR the detector's keyword filter dropped.

    `palabras` is the active filter; loaded here only when the caller has not already."""
    if palabras is None:
        from app.services.filtro_detector import palabras_activas  # noqa: PLC0415  (cycle)

        palabras = await palabras_activas(session)
    S = StagingCodiceDocumento
    filas = await session.execute(
        select(Caso.id, CasoHdr.nur, S.payload)
        .join(CasoHdr, CasoHdr.caso_id == Caso.id)
        .join(S, (S.payload["nur"].astext == CasoHdr.nur) & (S.archivo == CasoHdr.fuente))
        .where(
            Caso.origen.in_([Origen.manual, Origen.simat]),
            Caso.institucion_propietaria_id == institucion_id,
        )
        .order_by(Caso.id, CasoHdr.nur, S.id)
    )
    por_hdr: dict[tuple, list[str]] = {}
    for caso_id, nur, payload in filas:
        por_hdr.setdefault((caso_id, nur), []).append(payload.get("referencia") or "")
    # a nur with any document that passes the filter would have been detected; refs[0] is just
    # the first document (arbitrary when the nur has several, none of which pass)
    return [
        {"caso_id": caso_id, "nur": nur, "referencia": refs[0]}
        for (caso_id, nur), refs in por_hdr.items()
        if not any(pasa_filtro(r, palabras) for r in refs)
    ]


def _necesita_codice(p: Propuesta) -> bool:
    return p.objeto_tipo != "riesgo_caso" and bool(etiquetas_codice.puntos(p.contenido or {}))


async def etiquetar_todo(session: AsyncSession) -> dict[str, int]:
    """Labels every proposal with no label or only an analyst one; counts per source."""
    cuenta = {f.value: 0 for f in FuenteEtiqueta}
    con_analista = set(
        await session.scalars(
            select(Etiqueta.propuesta_id).where(Etiqueta.fuente == FuenteEtiqueta.analista)
        )
    )
    pendientes = list(
        await session.scalars(
            select(Propuesta)
            .outerjoin(Etiqueta, Etiqueta.propuesta_id == Propuesta.id)
            .where((Etiqueta.id.is_(None)) | (Etiqueta.fuente == FuenteEtiqueta.analista))
        )
    )
    derivables = [p for p in pendientes if _necesita_codice(p)]
    with contextlib.ExitStack() as pila:
        conns, entidades = [], {}
        if derivables:
            try:
                async with session.begin_nested():
                    entidades = await etiquetas_codice.cargar_entidades(session)
                for fuente in fuentes_activas():
                    try:  # one database down must not drop the other
                        conns.append(pila.enter_context(connect_codice(fuente)))
                    except Exception as e:
                        log.warning(
                            "etiquetas: CÓDICE %s no disponible (%s)", fuente, type(e).__name__
                        )
            except Exception as exc:
                log.warning("etiquetas: sin árbol de entidades (%s)", type(exc).__name__)
                conns = []
        for p in pendientes:
            e = None
            try:  # a DB error rolls back only this proposal: the daily run goes on
                if p.objeto_tipo == "riesgo_caso":
                    async with session.begin_nested():
                        e = await etiquetar_riesgo(session, p)
            except Exception:
                log.warning("etiquetas: riesgo %s sin etiqueta", p.id, exc_info=True)
                continue
            for conn in conns if _necesita_codice(p) else []:
                try:
                    async with session.begin_nested():  # a DB error rolls back only this one
                        e = await etiquetas_codice.etiquetar_derivacion(session, conn, p, entidades)
                except Exception:  # a failed read must not lose the run's other labels
                    log.warning("etiquetas: derivación falló", exc_info=True)
                    continue
                if e:
                    break
            if not e:
                try:
                    async with session.begin_nested():
                        e = await etiquetar_analista(session, p)
                except Exception:
                    log.warning("etiquetas: %s sin etiqueta", p.id, exc_info=True)
                    continue
            if e and not (e.fuente == FuenteEtiqueta.analista and p.id in con_analista):
                cuenta[e.fuente.value] += 1
    return cuenta  # B5-65: silence is no verdict, an applied risk nobody touched gets no label
