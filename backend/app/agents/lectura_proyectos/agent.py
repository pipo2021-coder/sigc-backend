"""Political reading agent: per demand, which nearby PRISMA projects answer it, can be extended or
serve to negotiate, plus a suggested move.

It writes only `analisis_proyectos` (a cache, not a business table), so the project rules rule 1 holds.
"""

import logging
from pathlib import Path
from uuid import UUID

from redis.asyncio import Redis
from sqlalchemy import func, null, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.agents import llm
from app.agents.lectura_proyectos import tasks
from app.agents.lectura_proyectos.schema import Lectura
from app.core.audit import audit_bulk
from app.core.config import settings
from app.core.dates import ahora
from app.models import (
    AnalisisProyectos,
    Caso,
    CasoActor,
    Demanda,
    Evento,
    Municipio,
    Organizacion,
    Seguimiento,
)
from app.models.caso import RolActor
from app.services import gasto_ia
from app.services import lectura_proyectos as lp
from app.services.consultas import caso_activo_sql
from app.services.estados import CASO_INACTIVO, DEMANDA_VENCIBLE

log = logging.getLogger("sigc.agents.lectura_proyectos")
PROMPT_VERSION = "prompt_v1"
PROMPT = (Path(__file__).parent / f"{PROMPT_VERSION}.md").read_text(encoding="utf-8")
ESPERA_S = 600
COLA_RETRASO_S = 60  # lets a burst of changes land before the single read
ESCALON_S = 60  # between two readings of one sweep: each checks the monthly cap before its call
MAX_TEXTO = lp.MAX_TEXTO  # each of descripcion and detalle
MAX_INTENTOS = 3  # failed readings in a row before giving up until the case or its zone change
# Provider rejections (429) in a row that stay free; from then on each one is a failed try: an
# account without credit answers 429 for ever, and nothing here retries for ever.
MAX_LIMITES = 24
SIN_HUELLA = ""  # stored after a failed try: no real huella equals it, so the next sweep retries


def _dato(v, sufijo="") -> str:
    """Empty or zero amounts read as "sin dato", never as 0 (spec, designer call 2)."""
    return f"{v}{sufijo}" if v else "sin dato"


def _avance(v) -> str:
    """0 % is a datum (a work that never started); only a missing value is "sin dato" (B5-12)."""
    return "sin dato" if v is None else f"{v}%"


def _proyecto(c: dict) -> str:
    lugar = "en el municipio del caso" if c["distancia_km"] == 0 else f"a {c['distancia_km']} km"
    return (
        f"- id={c['id']} | {c['nombre']} | {c['municipio']} ({lugar})"
        f" | comunidades: {c['comunidades'] or 'sin dato'} | sector: {c['sector'] or 'sin dato'}"
        f" | estado: {c['estado'] or 'sin dato'}"
        f" | avance físico {_avance(c['avance_fisico'])}"
        f", financiero {_avance(c['avance_financiero'])}"
        f" | inversión Bs {_dato(c['inversion_total'])}"
        f" | conclusión: {_dato(c['fecha_conclusion'])}"
        f" | trabas: {', '.join(c['trabas']) or 'ninguna'} | objeto: {c['objeto'] or 'sin dato'}"
    )


async def _usuario(session: AsyncSession, caso: Caso, demandas, cands: list[dict]) -> str:
    muni = await session.get(Municipio, caso.municipio_ine) if caso.municipio_ine else None
    orgs = await session.scalars(
        select(Organizacion.nombre_normalizado)
        .join(CasoActor, CasoActor.organizacion_id == Organizacion.id)
        .where(CasoActor.caso_id == caso.id, CasoActor.rol == RolActor.demandante)
    )
    medidas = (
        await session.execute(
            select(Seguimiento.fecha, Seguimiento.medida_presion_id, Seguimiento.situacion)
            .where(Seguimiento.caso_id == caso.id, Seguimiento.medida_presion_id.is_not(None))
            .order_by(Seguimiento.fecha)
        )
    ).all()
    eventos = (
        await session.execute(
            select(Evento.tipo_evento_id, Evento.estado).where(Evento.caso_id == caso.id)
        )
    ).all()
    # Communities are named in the case's own text: the model reads them there.
    texto = "\n".join(t[:MAX_TEXTO] for t in (caso.descripcion, caso.detalle) if t)
    return armar_usuario(
        titulo=caso.titulo,
        municipio=f"{muni.nombre} ({muni.departamento})" if muni else None,
        fase=caso.fase,
        orgs=list(orgs),
        texto=texto,
        medidas=medidas,
        eventos=eventos,
        demandas=demandas,
        cands=cands,
    )


def armar_usuario(
    *, titulo, municipio, fase, orgs, texto, medidas, eventos, demandas, cands
) -> str:
    """Pure prompt text (no DB): shared with the eval."""
    lineas = [
        f"Caso: {titulo}",
        f"Municipio: {municipio or 'sin dato'}",
        f"Fase: {fase or 'sin dato'}",
        f"Organización demandante: {', '.join(orgs) or 'sin dato'}",
        f"Texto del caso (comunidades y contexto):\n{texto or 'sin dato'}",
        "Medidas de presión:",
        *[f"- {f or 's/f'} {m}: {(s or '')[:300]}" for f, m, s in medidas],
        *[f"- evento {t} ({e})" for t, e in eventos],
        *(["- ninguna"] if not medidas and not eventos else []),
        "Puntos del pliego:",
        *[f"{n}. {t}" + (f" (plazo: {p})" if p else "") for n, t, p in demandas],
        "Proyectos candidatos (los únicos que puedes sugerir):",
        *[_proyecto(c) for c in cands],
    ]
    return "\n".join(lineas)


def _limite(e: Exception) -> bool:
    """Provider rate limit (429): the call was not served, so a passing one is not a failed try."""
    return getattr(e, "status_code", None) == 429 or type(e).__name__ == "RateLimitError"


async def leer(session: AsyncSession, caso_id: UUID) -> AnalisisProyectos | None:
    if not settings.lectura_proyectos_activo:
        return None
    caso = await session.get(Caso, caso_id)
    if caso is None or caso.estado in CASO_INACTIVO:  # closed or under watch (B5-09)
        return None
    cands = await lp.candidatos(session, caso)
    h = await lp.huella(session, caso, None)  # before the call: later changes get re-read
    # Only the points still awaiting a response: an attended one is not a live request (B5-02).
    demandas = (
        (
            await session.execute(
                select(Demanda.numero, Demanda.texto, Demanda.plazo)
                .where(Demanda.caso_id == caso.id, Demanda.estado.in_(DEMANDA_VENCIBLE))
                .order_by(Demanda.numero)
            )
        ).all()
        if cands
        else []
    )
    if demandas and not await gasto_ia.presupuesto_disponible(session):
        log.warning("lectura_proyectos: presupuesto de IA agotado", extra={"caso_id": str(caso_id)})
        return None  # row untouched, no try spent: retried on the next sweep
    previa = await session.get(AnalisisProyectos, caso_id)
    lectura, foto, intentos = None, {}, 0
    resultado = "sin_candidatos" if not cands else "sin_puntos_pendientes"
    if demandas:
        contexto = {"ids": {c["id"] for c in cands}, "numeros": {n for n, _, _ in demandas}}
        usuario = await _usuario(session, caso, demandas, cands)
        datos, limite = None, False
        try:
            res = await llm.completar_json(
                PROMPT, usuario, Lectura, contexto=contexto, agente="lectura_proyectos"
            )
            datos = res.datos
        except Exception as e:  # provider down: a failed try, unless it only was a rate limit
            limite = _limite(e)
            log.warning("lectura_proyectos: error del modelo (%s)", type(e).__name__,
                        extra={"caso_id": str(caso_id)})  # fmt: skip
        if datos is None:
            # Retried by the next sweeps; after MAX_INTENTOS in a row it keeps the real huella
            # and waits for a change of the case or its zone, one try per change (B5-01). The
            # last good reading stays (points and foto) so the ficha, Palancas and the evaluador
            # do not lose it over a transient failure; the endpoint marks it as out of date.
            anterior = (previa and previa.lectura) or {}
            limites = anterior.get("limites", 0) + 1 if limite else 0  # in a row
            cuenta = not limite or limites >= MAX_LIMITES
            intentos = anterior.get("intentos", 0) + cuenta
            buena = {k: anterior.get(k) for k in ("jugada", "puntos") if anterior.get("puntos")}
            lectura = {**buena, "fallida": True, "intentos": intentos}
            if limites:
                lectura["limites"] = limites
            foto = dict(previa.foto) if buena else {}
            agotada = cuenta and intentos >= MAX_INTENTOS
            h = await lp.huella(session, caso, foto) if agotada else SIN_HUELLA
            resultado = "limite_del_proveedor" if limite else "fallida"
            log.warning("lectura_proyectos: sin lectura válida (intento %s)", intentos,
                        extra={"caso_id": str(caso_id)})  # fmt: skip
        else:
            puntos = [p.model_dump(mode="json") for p in datos.puntos if p.proyectos]
            lectura = {"jugada": datos.jugada, "puntos": puntos}
            foto = lp.foto_de(cands, {s["proyecto_id"] for p in puntos for s in p["proyectos"]})
            resultado = "con_sugerencias" if puntos else "sin_sugerencias"
            if foto:
                # The pre-call huella has no suggested projects yet. Take the one with them only
                # if the case did not change during the call; else keep it stale: re-read.
                await session.refresh(caso)
                if await lp.huella(session, caso, None) == h:
                    h = await lp.huella(session, caso, foto)
    valores = {
        "huella": h,
        "lectura": null() if lectura is None else lectura,
        "foto": foto,
        "version_prompt": PROMPT_VERSION if cands else None,
    }
    if not (lectura or {}).get("puntos") or resultado == "con_sugerencias":
        valores["actualizado_at"] = ahora()  # a kept reading keeps the date it was generated
    # Upsert: two readings of a new case landing together must not collide on the key (B5-03).
    await session.execute(
        insert(AnalisisProyectos)
        .values(caso_id=caso_id, **valores)
        .on_conflict_do_update(index_elements=["caso_id"], set_=valores)
    )
    # Rule 5: the Core upsert skips the ORM audit listener, so the trace is written here.
    audit_bulk(
        session,
        AnalisisProyectos.__tablename__,
        {
            "caso_id": str(caso_id),
            "resultado": resultado,
            "puntos": len((lectura or {}).get("puntos", [])),
            "intentos": intentos,
            "version_prompt": valores["version_prompt"],
        },
        accion="lectura",
    )
    await session.commit()
    return await session.get(AnalisisProyectos, caso_id, populate_existing=True)


async def encolar_si_cambio(session: AsyncSession, caso: Caso, espera: int = 0) -> bool:
    """`espera`: extra seconds before the read starts (the sweep staggers its readings)."""
    if not settings.lectura_proyectos_activo or caso.estado in CASO_INACTIVO:
        return False
    fila = await session.get(AnalisisProyectos, caso.id)
    h = await lp.huella(session, caso, fila.foto if fila else None)
    if fila is not None and fila.huella == h:
        return False
    try:
        r = Redis.from_url(settings.redis_url)
        try:
            # one reading per case every 10 min: grouped triggers, no retry storm (B5-03)
            if not await r.set(f"lectura_proyectos:{caso.id}", 1, nx=True, ex=ESPERA_S + espera):
                return False
            tasks.leer.apply_async(args=[str(caso.id)], countdown=COLA_RETRASO_S + espera)
        finally:
            await r.aclose()
    except Exception as e:  # queue down: the next sweep tries again
        log.warning("lectura_proyectos: no se pudo encolar (%s)", type(e).__name__,
                    extra={"caso_id": str(caso.id)})  # fmt: skip
        return False
    return True


async def fila_de_espera(session: AsyncSession) -> list[UUID]:
    """Active cases in the order the sweep serves them: never read, then the oldest readings,
    and last the ones whose latest try failed. A failed reading that kept the good one keeps
    its old date too: at the front it would take a slot of every run while the provider is
    down, ahead of the cases that can be read."""
    fallida = func.coalesce(AnalisisProyectos.lectura["fallida"].as_boolean(), False)
    return list(
        await session.scalars(
            select(Caso.id)
            .outerjoin(AnalisisProyectos, AnalisisProyectos.caso_id == Caso.id)
            .where(caso_activo_sql())
            .order_by(fallida, AnalisisProyectos.actualizado_at.asc().nulls_first(), Caso.id)
        )
    )


async def revisar(session: AsyncSession) -> int:
    """Hourly sweep over every institution's active cases; returns how many were enqueued.

    At most LECTURA_PROYECTOS_MAX_POR_CORRIDA per run, one every ESCALON_S: a change of the
    huella's shape (a deploy) or a big PRISMA load must not fire every case at once past the
    monthly cap and the provider's rate limit. What does not fit waits for a later run, in the
    order of `fila_de_espera`."""
    if not settings.lectura_proyectos_activo:
        return 0
    n = 0
    for caso_id in await fila_de_espera(session):
        if n >= settings.lectura_proyectos_max_por_corrida:
            break
        try:  # one bad case must not abort the sweep
            n += await encolar_si_cambio(
                session, await session.get(Caso, caso_id), espera=n * ESCALON_S
            )
        except Exception as e:
            log.warning("lectura_proyectos: falló el caso en la revisión (%s)", type(e).__name__,
                        extra={"caso_id": str(caso_id)})  # fmt: skip
            await session.rollback()
    return n
