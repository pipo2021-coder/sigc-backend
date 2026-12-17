"""Similar past cases and how they ended (fixed rules, no LLM).

Similarity = for each demand of the case, its best cosine match among the other case's demands,
averaged; same sector x1.2 (cap 1.0). Only cases of the same owning institution (rule 8).
"""

import hashlib
import logging
from datetime import UTC, date, datetime, time, timedelta

from redis.asyncio import Redis
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from app.api.deps import filtrar_casos
from app.core.config import settings
from app.models import (
    Acuerdo,
    AnalisisParecidos,
    Caso,
    Compromiso,
    Demanda,
    Evento,
    Seguimiento,
    TipoEvento,
    Usuario,
)
from app.models.base import Rol
from app.models.demanda import EstadoCompromiso

MEDIDAS_EVENTO = ("bloqueo", "toma_instalaciones", "enfrentamiento")
MEDIDAS_FASE = ("confrontacion", "violencia", "crisis")
BONO_SECTOR = 1.2
ESPERA_S = 900
log = logging.getLogger("sigc.services.parecidos_desenlace")


def huella(items: list[dict], version: str = "") -> str:
    """Ids with their outcome (and the prompt version): lessons refresh when any of them changes."""
    claves = sorted(f"{i['id']}:{i.get('desenlace', '')}" for i in items)
    return hashlib.sha256(f"{version}|{','.join(claves)}".encode()).hexdigest()


async def desenlace(
    session: AsyncSession, caso: Caso, desde: date | None = None, hasta: date | None = None
) -> tuple[str, str]:
    """(desenlace, one-line resumen) by the fixed rule.

    With `desde`/`hasta` only measures dated inside that window count (undated ones never do)
    and they are checked before `resuelto`, so a blockade in the window stays a blockade even
    if the case closed later. Without them: the whole history, as before."""
    acuerdo = await session.scalar(
        select(Acuerdo.fecha_firma)
        .where(Acuerdo.caso_id == caso.id, Acuerdo.fecha_firma.is_not(None))
        .order_by(Acuerdo.fecha_firma.desc())
    )
    evento = (
        await session.execute(
            select(TipoEvento.nombre, Evento.inicio)
            .join(TipoEvento, TipoEvento.codigo == Evento.tipo_evento_id)
            .where(Evento.caso_id == caso.id)
            .order_by(Evento.inicio.desc().nullslast())
        )
    ).first()
    if acuerdo:
        texto, ultimo = f"Último acuerdo firmado el {acuerdo:%d/%m/%Y}", acuerdo
    elif evento:
        texto = f"Último hecho: {evento[0]}"
        ultimo = evento[1].date() if evento[1] else None
    else:
        texto, ultimo = "Sin acuerdos ni hechos registrados", None
    if caso.fecha_inicio and ultimo and ultimo >= caso.fecha_inicio:
        texto += f" · duración {(ultimo - caso.fecha_inicio).days} días"

    estados = list(
        await session.scalars(
            select(Compromiso.estado)
            .join(Acuerdo, Acuerdo.id == Compromiso.acuerdo_id)
            .where(Acuerdo.caso_id == caso.id)
        )
    )
    # vigilancia with no compromisos stays open: nothing was fulfilled, so not "every one cumplido"
    if desde is not None and hasta is not None and await _medidas(session, caso, desde, hasta):
        return "medidas_de_hecho", texto
    if caso.estado == "cerrado" or (
        caso.estado == "vigilancia"
        and estados
        and all(e == EstadoCompromiso.cumplido for e in estados)
    ):
        return "resuelto", texto
    hecho = await _medidas(session, caso, desde, hasta)
    return ("medidas_de_hecho" if hecho else "abierto"), texto


async def _medidas(
    session: AsyncSession, caso: Caso, desde: date | None, hasta: date | None
) -> bool:
    """Any event or follow-up phase of force, optionally only dated within [desde, hasta]."""
    ev = select(Evento.id).where(
        Evento.caso_id == caso.id, Evento.tipo_evento_id.in_(MEDIDAS_EVENTO)
    )
    sg = select(Seguimiento.id).where(
        Seguimiento.caso_id == caso.id, Seguimiento.fase.in_(MEDIDAS_FASE)
    )
    if desde is not None and hasta is not None:
        ini = datetime.combine(desde, time.min, UTC)
        fin = datetime.combine(hasta + timedelta(days=1), time.min, UTC)
        ev = ev.where(Evento.inicio >= ini, Evento.inicio < fin)
        sg = sg.where(Seguimiento.fecha >= desde, Seguimiento.fecha <= hasta)
    return bool(await session.scalar(ev.limit(1)) or await session.scalar(sg.limit(1)))


async def _puntajes(session: AsyncSession, caso: Caso) -> dict:
    """Exact in-database mean of each demand's best cosine match, per other case."""
    m, o = aliased(Demanda), aliased(Demanda)
    mejor = (
        select(
            o.caso_id.label("caso_id"),
            func.max(1 - o.embedding.cosine_distance(m.embedding)).label("mejor"),
        )
        .select_from(m)
        .join(o, o.caso_id != m.caso_id)
        .join(Caso, Caso.id == o.caso_id)
        .where(
            m.caso_id == caso.id,
            Caso.institucion_propietaria_id == caso.institucion_propietaria_id,
            m.embedding.is_not(None),
            o.embedding.is_not(None),
        )
        .group_by(m.id, o.caso_id)
        .subquery()
    )
    filas = await session.execute(
        select(mejor.c.caso_id, func.avg(mejor.c.mejor)).group_by(mejor.c.caso_id)
    )
    return {cid: float(v) for cid, v in filas}


async def buscar(
    session: AsyncSession, caso: Caso, limite: int = 5, usuario: Usuario | None = None
) -> list[dict]:
    """With `usuario`, only cases that user may see (rule 8 and the entity's own scope)."""
    puntajes = await _puntajes(session, caso)
    if not puntajes:
        return []
    visibles = select(Caso).where(Caso.id.in_(list(puntajes)))
    if usuario is not None:
        visibles = filtrar_casos(visibles, usuario)
    otros = {c.id: c for c in await session.scalars(visibles)}
    items = []
    for cid, otro in otros.items():
        s = puntajes[cid]
        if caso.sector_id and otro.sector_id == caso.sector_id:
            s = min(1.0, s * BONO_SECTOR)
        if s >= settings.riesgo_parecidos_umbral:
            items.append((s, otro))
    items.sort(key=lambda t: -t[0])
    salida = []
    for s, otro in items[:limite]:
        resultado, resumen = await desenlace(session, otro)
        anio = otro.fecha_inicio.year if otro.fecha_inicio else int(otro.codigo[5:9])
        salida.append(
            {
                "id": otro.id,
                "codigo": otro.codigo,
                "titulo": otro.titulo,
                "anio": anio,
                "similitud": round(s, 4),
                "desenlace": resultado,
                "resumen": resumen,
            }
        )
    return salida


async def parecidos_con_lecciones(
    session: AsyncSession, caso: Caso, usuario: Usuario | None = None
) -> dict:
    """Cases plus cached lessons; queues the lessons agent once per (case, huella) when stale.

    Lessons are built from the whole institution's cases, so a user with a narrower view (rol
    entidad) gets only the cases they can see and no lessons."""
    from app.agents.parecidos.agent import (  # noqa: PLC0415
        MIN_CON_DESENLACE,
        PROMPT_VERSION,
        serializable,
    )

    items = await buscar(session, caso, usuario=usuario)
    base = {
        "total": len(items),
        "resueltos": sum(i["desenlace"] == "resuelto" for i in items),
        "medidas_de_hecho": sum(i["desenlace"] == "medidas_de_hecho" for i in items),
        "lecciones": None,
        "casos": serializable(items),
    }
    if not items:
        return {**base, "estado": "sin_parecidos"}
    if usuario is not None and usuario.rol == Rol.entidad:
        return {**base, "estado": "listo"}
    if sum(i["desenlace"] != "abierto" for i in items) < MIN_CON_DESENLACE:
        return {**base, "estado": "listo"}  # too little history for lessons
    h = huella(items, PROMPT_VERSION)
    fila = await session.get(AnalisisParecidos, caso.id)
    if fila and fila.huella == h:
        return {**base, "estado": "listo", "lecciones": fila.lecciones}
    if caso.estado == "cerrado":  # read-only: the lessons it already had, never the model
        return {**base, "estado": "listo", "lecciones": fila.lecciones if fila else None}
    clave = f"parecidos:{caso.id}:{h}"
    try:
        r = Redis.from_url(settings.redis_url)
        try:
            # one task per (case, huella) for 15 min: polling or a failing model must not storm
            if await r.set(clave, 1, nx=True, ex=ESPERA_S):
                from app.agents.parecidos.tasks import lecciones  # noqa: PLC0415

                lecciones.delay(str(caso.id))
        finally:
            await r.aclose()
    except Exception as e:  # queue down must not fail the request
        log.warning("parecidos: no se pudo encolar (%s)", type(e).__name__)
    return {**base, "estado": "generando"}
