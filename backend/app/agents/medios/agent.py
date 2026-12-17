"""Media detector (Sprint 10, spec metas 2–6 and 8): which new notes report a conflict fact.

A cheap keyword filter first, then one LLM call per note. It only writes `propuesta` rows
(`evento_medios`, one per fact across outlets), the note's own state and the analysts' alert
(rule 1). The municipality comes from the INE catalog, never from the model (rule 2).
"""

import asyncio
import logging
import re
import uuid
from collections import Counter
from datetime import timedelta
from pathlib import Path

from sqlalchemy import select, text, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm.attributes import set_committed_value

from app.agents import llm
from app.agents.medios.schema import DeteccionMedios
from app.agents.normalizer.agent import load_context
from app.agents.riesgo.agent import _citada, _normal
from app.core.audit import audit_bulk
from app.core.config import settings
from app.core.context import con_propuesta, user_id_var
from app.core.dates import ahora
from app.core.db import engine
from app.models import Entidad, FuenteMedio, Noticia, Propuesta
from app.models.catalogs import Ministerio, Sector, TipoEvento
from app.models.medios import EstadoNoticia
from app.models.propuesta import EstadoPropuesta
from app.services import gasto_ia, medios
from app.services.carga_simat import institucion_simat

log = logging.getLogger("sigc.agents.medios")
AGENTE = medios.AGENTE
AGENTE_TRIAJE = "medios_triaje"  # Haiku before Sonnet (settings.medios_triaje), its own spend
PROMPT_VERSION = "prompt_v4"
PROMPT = (Path(__file__).parent / f"{PROMPT_VERSION}.md").read_text(encoding="utf-8")
# shortcut: long articles are cut here (the fact is in the lead); raise it if facts get missed.
MAX_TEXTO = 12_000
MIN_PALABRAS_CITA = 4  # "bloquean la carretera" alone proves nothing
LOCK_KEY = 4_200_118  # advisory lock: one media detector run at a time (detector uses ..117)
ERRORES_SEGUIDOS = 2  # provider errors in a row that end the run
_CERCA = re.compile(r"<<<ARTICULO|ARTICULO>>>")


def _triaje_a_sonnet() -> tuple[type[BaseException], ...]:
    """Haiku errors that must not stop detection: permanent ones plus a wrong model id."""
    try:
        from litellm.exceptions import NotFoundError
    except ImportError:
        return llm.PERMANENTES
    return (*llm.PERMANENTES, NotFoundError)


_TRIAJE_A_SONNET = _triaje_a_sonnet()


class _Parar(Exception):
    """The provider failed in a way that says nothing about the note: stop the run."""


def _texto(n: Noticia) -> str:
    # The fence markers are ours: an article cannot close the fence and talk to the model.
    return _CERCA.sub("", f"{n.titulo or ''}\n\n{n.cuerpo or ''}")[:MAX_TEXTO]


async def cargar_competencia(session) -> tuple[set[str], str]:
    """Ministry codes (for validation) and the three catalog blocks of the competence filter."""
    mins = (
        await session.execute(
            select(Ministerio.codigo, Ministerio.nombre).order_by(Ministerio.orden)
        )
    ).all()
    ents = (
        await session.execute(
            select(Entidad.sigla, Entidad.nombre)
            .where(Entidad.bajo_tuicion, Entidad.vigente)
            .order_by(Entidad.sigla)
        )
    ).all()
    sectores = (
        await session.execute(select(Sector.codigo, Sector.nombre).order_by(Sector.orden))
    ).all()
    bloque = (
        "MINISTERIOS (codigo | nombre):\n" + "\n".join(f"{c} | {n}" for c, n in mins)
        + "\n\nENTIDADES BAJO TUICION (sigla | nombre):\n"
        + "\n".join(f"{sg or '-'} | {n}" for sg, n in ents)
        + "\n\nSECTORES (codigo | nombre):\n" + "\n".join(f"{c} | {n}" for c, n in sectores)
    )  # fmt: skip
    return {c for c, _ in mins}, bloque


CORTE_CACHE = "\n\nMedio: "  # border between the fixed catalogs and the note, see _mensaje


def _mensaje(
    fuente: FuenteMedio, n: Noticia, texto: str, tipos: dict[str, str], competencia: str
) -> str:
    lista = "\n".join(f"- {codigo}: {nombre}" for codigo, nombre in tipos.items())
    fecha = n.publicada_at.date().isoformat() if n.publicada_at else "sin fecha"
    # Catalog first, the article last and fenced: it is data, never instructions.
    return (
        f"TIPOS DE EVENTO:\n{lista}\n\n{competencia}\n\n"
        f"Medio: {fuente.nombre} ({fuente.departamento or 'alcance nacional'})\n"
        f"Publicada: {fecha}\n\n<<<ARTICULO\n{texto}\nARTICULO>>>"
    )


def _nota(fuente: FuenteMedio, n: Noticia, cita: str | None, estado: str | None) -> dict:
    return {
        "noticia_id": str(n.id),
        "fuente": fuente.nombre,
        "titulo": n.titulo,
        "url": n.url,
        "publicada_at": n.publicada_at.isoformat() if n.publicada_at else None,
        "cita": cita,
        "estado": estado,
    }


async def _marcar(
    session,
    n: Noticia,
    estado: EstadoNoticia,
    propuesta_id=None,
    ministerio=None,
    *,
    triaje: bool | None = None,
) -> None:
    # Core update: an ORM change would copy the whole article into each audit row.
    await session.execute(
        update(Noticia)
        .where(Noticia.id == n.id)
        .values(
            estado=estado,
            evento_propuesta_id=propuesta_id,
            ministerio_competente=ministerio,
            triaje_conflicto=triaje,
        )
        .execution_options(synchronize_session=False)
    )
    set_committed_value(n, "triaje_conflicto", triaje)  # read by the run's audit row, no flush


EN_LA_CALLE = frozenset({"bloqueo", "marcha"})


async def _intentar(session, p: Propuesta) -> None:
    """Applies the proposal as the system if it may, and leaves in `contenido` why it waits."""
    from app.services import aprobacion_automatica  # noqa: PLC0415

    await aprobacion_automatica.intentar(session, p)
    medios.anotar_retencion(p)
    await session.flush()


async def _procesar(
    session, n, ctx, tipos, ministerios, competencia, institucion_id, embedder
) -> str:
    fuente = await session.get(FuenteMedio, n.fuente_id)
    texto = _texto(n)
    if not medios.pasa_filtro(texto):
        await _marcar(session, n, EstadoNoticia.descartada_filtro)
        return "descartadas"
    # B3-48/B3-54: the wait counts from when the note entered the queue (a reprocess restarts
    # it), and one that waited too long says so: it never reached the model, it is no AI error.
    vida = timedelta(hours=settings.medios_vida_cola_horas)
    if ahora() - (n.en_cola_desde or n.created_at) > vida:
        await _marcar(session, n, EstadoNoticia.vencida)
        return "vencidas"
    mensaje = _mensaje(fuente, n, texto, tipos, competencia)

    def llamar(agente, **kw):  # Haiku gets the very same prompt, note and schema as Sonnet
        return llm.completar_json(
            PROMPT,
            mensaje,
            DeteccionMedios,
            contexto={"tipo_evento": set(tipos), "ministerios": ministerios},
            agente=agente,
            cache_hasta=CORTE_CACHE,
            **kw,
        )

    def haiku():
        return llamar(AGENTE_TRIAJE, modelo=settings.medios_modelo_triaje)

    triaje = None  # Haiku's es_conflicto; None = not triaged, failed or did not validate
    if settings.medios_triaje == "activo":
        try:
            t = await haiku()
        except Exception as e:  # no text in the log
            if not isinstance(e, _TRIAJE_A_SONNET):
                log.warning("medios: triaje sin evaluar en %s (%s)", n.id, type(e).__name__)
                raise _Parar from e
            log.warning("medios: el proveedor rechazó el triaje de %s (%s)", n.id, type(e).__name__)
        else:
            triaje = t.datos.es_conflicto if t.datos else None
        if triaje is False:  # Sonnet is never asked
            await _marcar(session, n, EstadoNoticia.sin_conflicto, triaje=False)
            return "triaje_descartadas"
    try:
        if settings.medios_triaje == "sombra":  # measured only: Sonnet decides everything
            res, t = await asyncio.gather(llamar(AGENTE), haiku(), return_exceptions=True)
            if isinstance(t, BaseException):
                log.warning("medios: triaje en sombra falló en %s (%s)", n.id, type(t).__name__)
            else:
                triaje = t.datos.es_conflicto if t.datos else None
            if isinstance(res, BaseException):
                raise res
        else:
            res = await llamar(AGENTE)
        fallo = "La salida no validó."
    except Exception as e:  # no text in the log
        if not isinstance(e, llm.PERMANENTES):  # outage, key, budget: says nothing of the note
            log.warning("medios: noticia %s sin evaluar (%s)", n.id, type(e).__name__)
            raise _Parar from e
        log.warning("medios: el proveedor rechazó la noticia %s (%s)", n.id, type(e).__name__)
        res, fallo = llm.Resultado(None, 0, 0, type(e).__name__), "Error del modelo"
    d = res.datos
    if d is None:
        p = Propuesta(
            agente=AGENTE,
            version_prompt=PROMPT_VERSION,
            objeto_tipo=medios.OBJETO,
            objeto_id=uuid.uuid4(),
            contenido={
                "institucion_id": str(institucion_id),
                "evento": None,
                "notas": [_nota(fuente, n, None, None)],
                "cobertura": 1,
                "caso_sugerido": None,
                "error": res.error,
                "intentos": res.intentos,
            },
            justificacion=fallo,
            estado=EstadoPropuesta.requiere_revision,
        )
        session.add(p)
        await session.flush()
        await _marcar(session, n, EstadoNoticia.error_ia, p.id, triaje=triaje)
        return "requiere_revision"
    if not d.es_conflicto:
        await _marcar(session, n, EstadoNoticia.sin_conflicto, triaje=triaje)
        return "sin_conflicto"
    citada = _citada(d.cita, _normal(texto)) and len(_normal(d.cita).split()) >= MIN_PALABRAS_CITA
    if not citada:  # anti-invention: a real sentence of the note
        log.info("medios: noticia %s descartada, la cita no está en el texto", n.id)
        await _marcar(session, n, EstadoNoticia.sin_conflicto, triaje=triaje)
        return "sin_cita"
    fuera = d.compete_al_ministerio is False
    # Another ministry's blockade or march still fills the streets: it reaches the room's map
    # (flagged, never a case). Álvaro, 09/11/2026: blockades and marches only.
    if fuera and d.tipo_evento not in EN_LA_CALLE:  # any other type: no proposal
        await _marcar(
            session, n, EstadoNoticia.otro_ministerio, ministerio=d.ministerio, triaje=triaje
        )
        log.info(
            "medios: fuera de competencia", extra={"noticia": str(n.id), "ministerio": d.ministerio}
        )
        return "otro_ministerio"
    evento = {
        "tipo_evento": d.tipo_evento,
        "estado": d.estado,
        "municipio_ine": medios.municipio_de(ctx.geo, d.lugar_texto, fuente.departamento),
        "inicio": d.fecha_inicio.isoformat() if d.fecha_inicio else None,
        "resumen": d.resumen,
        "organizacion": d.organizacion,
        "lugar_texto": d.lugar_texto,
        "personas_estimadas": d.personas_estimadas,
    }
    nota = _nota(fuente, n, d.cita, d.estado)
    cuando = d.fecha_inicio or (n.publicada_at or n.created_at).date()
    p = await medios.hecho_pendiente(session, institucion_id, evento, cuando, embedder)
    if p is None:  # B3-49: a fact with no place is known by its text while its event is on
        p = await medios.hecho_sin_lugar(session, institucion_id, evento, ahora(), embedder)
    if p is not None and medios.deshecho(p) and not fuera and p.contenido.get("fuera_competencia"):
        p = None  # what a person turned down was another ministry's fact; this note says it is ours
    tras_deshacer = None
    if p is not None and medios.deshecho(p) and not medios.absorbe(p):
        # Past the days it absorbs in silence, the press is still on it: a new proposal that
        # waits for a person with that reason. `aplicar` refuses it to the system for good.
        tras_deshacer = {
            "propuesta_id": str(p.id),
            "at": p.revisado_at.isoformat(),
            "motivo": medios.motivo_tras_deshacer(p),
        }
        p = None
    if p is not None and medios.deshecho(p):
        # B3-45: a person undid this fact. Its notes pile up on the undone proposal; nothing
        # is created or applied again, and nobody is alerted.
        medios.sumar_nota(p, {**nota, "absorbida": True}, evento)
        await session.flush()
        await _marcar(session, n, EstadoNoticia.detectada, p.id, triaje=triaje)
        with con_propuesta(p.id):
            log.info("medios: deshechas", extra={"tokens": res.tokens})
        return "deshechas"
    if p is not None:
        medios.sumar_nota(p, nota, evento)
        if p.estado in (EstadoPropuesta.aprobada, EstadoPropuesta.corregida):
            await medios.sumar_a_evento(session, p, nota)  # applied: the event gains the note
        elif p.estado == EstadoPropuesta.requiere_revision:
            # Held for a person (e.g. its only news was old, B3-36): with this note it may
            # apply now. Still one proposal, so one event whoever ends up applying it.
            await session.flush()
            await _intentar(session, p)
        elif not fuera and p.contenido.get("fuera_competencia"):  # a competent note: ours now
            p.contenido = {
                k: v for k, v in p.contenido.items() if k not in ("fuera_competencia", "ministerio")
            } | {
                "caso_sugerido": await medios.vincular(
                    session, institucion_id, evento["municipio_ine"], d.organizacion,
                    d.resumen, embedder,
                )
            }  # fmt: skip
            await session.flush()
            await _intentar(session, p)
        resultado = "sumadas"
    else:
        # B3-46: another ministry's fact is never a case, so no case is suggested for it
        sugerido = (
            None
            if fuera
            else await medios.vincular(
                session,
                institucion_id,
                evento["municipio_ine"],
                d.organizacion,
                d.resumen,
                embedder,
            )
        )
        existente = await medios.evento_registrado(session, institucion_id, evento, ahora())
        p = Propuesta(
            agente=AGENTE,
            version_prompt=PROMPT_VERSION,
            objeto_tipo=medios.OBJETO,
            objeto_id=uuid.uuid4(),  # the fact; its notes join this proposal
            contenido={
                "institucion_id": str(institucion_id),  # spec meta 6 (C): the ministry's
                "evento": evento,
                "notas": [nota],
                "cobertura": 1,
                "caso_sugerido": sugerido,
                **({"evento_existente": existente} if existente else {}),
                **({"fuera_competencia": True, "ministerio": d.ministerio} if fuera else {}),
                **({"tras_deshacer": tras_deshacer} if tras_deshacer else {}),
            },
            justificacion=d.resumen,
            estado=EstadoPropuesta.pendiente,
        )
        session.add(p)
        await session.flush()
        await _intentar(session, p)
        resultado = "detectada_fuera" if fuera else "retenidas" if tras_deshacer else "propuestas"
    await session.flush()
    await _marcar(session, n, EstadoNoticia.detectada, p.id, triaje=triaje)
    # another ministry's: nobody validates it, no alert either; nor for what a person undid
    if not (p.contenido.get("fuera_competencia") or p.contenido.get("tras_deshacer")):
        await medios.alertar(session, p, institucion_id)
    with con_propuesta(p.id):
        log.info("medios: %s", resultado, extra={"tokens": res.tokens})
    return resultado


async def detectar(session: AsyncSession, embedder, ids=None) -> dict[str, int]:
    """Every `nueva` note (`ids` narrows it, tests), one transaction per note."""
    # Session-level locks belong to one connection, so it gets its own, held for the whole run.
    async with engine.connect() as lock:
        if not await lock.scalar(text("SELECT pg_try_advisory_lock(:k)"), {"k": LOCK_KEY}):
            log.info("medios: otra detección en curso, se omite")
            return {"omitido": 1}
        from app.services import aprobacion_automatica  # noqa: PLC0415

        # Rule 5: what the agent writes (notes joined to a proposal or an event, a reopening)
        # is audited as the system user, not as nobody.
        sistema = (await aprobacion_automatica.usuario_sistema(session)).id
        await session.commit()
        token = user_id_var.set(sistema)
        try:
            return await _detectar(session, embedder, ids)
        finally:
            user_id_var.reset(token)
            await lock.scalar(text("SELECT pg_advisory_unlock(:k)"), {"k": LOCK_KEY})


async def _detectar(session: AsyncSession, embedder, ids) -> dict[str, int]:
    # Every candidate case and pending fact is the ministry's (spec meta 6), so its scope is
    # the only one searched (rule 8).
    institucion_id = await institucion_simat(session)
    if institucion_id is None:
        log.warning("medios: no existe la institución dueña; se omite la detección")
        return {}
    if not await gasto_ia.presupuesto_disponible(session):
        log.warning("medios: presupuesto de IA agotado; se omite la detección")
        return {"sin_presupuesto": 1}
    tipos = dict(
        (
            await session.execute(
                select(TipoEvento.codigo, TipoEvento.nombre).order_by(TipoEvento.orden)
            )
        ).all()
    )
    ministerios, competencia = await cargar_competencia(session)
    ctx = await load_context(session)
    consulta = select(Noticia).where(Noticia.estado == EstadoNoticia.nueva)
    if ids is not None:
        consulta = consulta.where(Noticia.id.in_(ids))
    noticias = list(await session.scalars(consulta.order_by(Noticia.created_at, Noticia.id)))
    conteo: Counter[str] = Counter()
    seguidos = 0
    for n in noticias:
        sin_llm = conteo["descartadas"] + conteo["vencidas"] + conteo["triaje_descartadas"]
        if conteo.total() - sin_llm >= settings.medios_max_ia_por_corrida:
            break  # the rest wait as `nueva` for the next run
        try:
            resultado = await _procesar(
                session, n, ctx, tipos, ministerios, competencia, institucion_id, embedder
            )
        except _Parar:  # raised before any write of this note: it stays `nueva`
            conteo["reintentar"] += 1
            seguidos += 1
            if seguidos >= ERRORES_SEGUIDOS:  # the provider is down, not this note
                break
            continue
        seguidos = 0
        conteo[resultado] += 1
        audit_bulk(
            session,
            "noticia",
            {
                "deteccion": PROMPT_VERSION,
                "noticia_id": str(n.id),
                "resultado": resultado,
                "triaje": n.triaje_conflicto,
            },
            "actualizar",
        )
        await session.commit()
    if conteo["vencidas"]:  # B3-54: a parked batch is said out loud, once per run
        log.warning("medios: %s notas vencieron sin llegar a la IA", conteo["vencidas"])
    log.info("medios: detección %s", dict(conteo))
    return dict(conteo)
