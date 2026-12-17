"""Risk agent: scores the 9-factor Bolivian rubric with citations; the code does the arithmetic.

It only inserts a `propuesta` (project rule) and mirrors it on the case as "propuesto";
the analyst's approval validates it (services.riesgo_caso).
"""

import hashlib
import logging
import re
import unicodedata
from dataclasses import asdict
from datetime import date, datetime
from pathlib import Path
from uuid import UUID

from sqlalchemy import exists, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.agents import llm
from app.agents.riesgo import rubrica
from app.agents.riesgo.schema import EvaluacionRiesgo
from app.agents.riesgo.texto import texto_del_caso
from app.core import dates
from app.core.audit import audit_bulk
from app.core.config import settings
from app.core.context import con_propuesta
from app.core.dates import LA_PAZ
from app.models import Caso, Evento, Propuesta
from app.models.propuesta import EstadoPropuesta
from app.services import aprobacion_automatica, gasto_ia, riesgo_caso
from app.services.ejemplos import con_ejemplos, ejemplos_para, tokens_aprox
from app.services.mapa import INACTIVOS
from app.services.parecidos_desenlace import buscar as buscar_parecidos

log = logging.getLogger("sigc.agents.riesgo")
AGENTE = "riesgo"
PROMPT_VERSION = "prompt_v1"
PROMPT = (Path(__file__).parent / f"{PROMPT_VERSION}.md").read_text(encoding="utf-8")
OBJETO = "riesgo_caso"
MIN_CITA = 8
PENDIENTES = (EstadoPropuesta.pendiente, EstadoPropuesta.requiere_revision)
REINTENTOS = 3  # failed evaluations of the same case text before it waits for a person (B3-19)
PARECIDOS = "\n\nCASOS PARECIDOS (solo contexto):\n"
_DIAS_ABIERTO = re.compile(r", \d+ días abierto,")


def huella(texto: str, escalado: bool, medida_activa: bool) -> str:
    """What the model and the rubric read, without the calendar (days an escalation has been
    open): the same fingerprint means a new call would see the same case (B3-21)."""
    base = _DIAS_ABIERTO.sub(",", texto)
    return hashlib.sha256(f"{escalado}|{medida_activa}|{base}".encode()).hexdigest()


def _normal(t: str) -> str:
    t = unicodedata.normalize("NFD", t.casefold())
    t = "".join(c for c in t if not unicodedata.combining(c))
    t = re.sub(r"^[\s«»\"'“”‘’….]+|[\s«»\"'“”‘’….]+$", "", t)
    return " ".join(t.replace("...", " ").split())


def _citada(evidencia: str | None, texto: str) -> bool:
    """A quote counts only if it really appears in the text the model saw (anti-invention)."""
    e = _normal(evidencia or "")
    return len(e) >= MIN_CITA and e in texto


def _linea(p: dict) -> str:
    cabeza = f"{p.get('codigo')} ({p.get('anio')}) {p.get('titulo', '')}".strip()
    return f"{cabeza} | {p['desenlace']} | {p.get('resumen', '')}" if "desenlace" in p else cabeza


def puntuar(
    datos: EvaluacionRiesgo,
    usuario: str,
    fecha: date,
    escalado: bool = False,
    medida_activa: bool = False,
):
    """Keeps only cited factors and lets the rubric do the arithmetic (shared with the eval)."""
    visto = _normal(re.sub(r"\s+", " ", usuario))
    puntos = {
        k: f.puntos if _citada(f.evidencia, visto) else None for k, f in datos.factores.items()
    }
    medida = datos.medida_estatal and _citada(datos.evidencia_medida_estatal, visto)
    return puntos, medida, rubrica.calcular(puntos, medida, fecha, escalado, medida_activa)


async def preparar(
    session: AsyncSession,
    caso: Caso,
    ahora: datetime,
    parecidos: list[dict] | None = None,
    cache: dict | None = None,
    texto: str | None = None,
) -> tuple[str, list[dict], list]:
    """(case text with precedent, without examples; precedent; examples). The text is what
    `puntuar` checks quotes against. Shared with scripts/pasada_historica.py."""
    caso_id = caso.id
    institucion = caso.institucion_propietaria_id  # read now: a rollback below expires `caso`
    usuario = texto if texto is not None else await texto_del_caso(session, caso, ahora)
    if parecidos is None:
        try:
            parecidos = await buscar_parecidos(session, caso)
        except Exception as e:  # precedent is optional: never abort the evaluation
            log.warning("riesgo: sin casos parecidos (%s)", type(e).__name__)
            await session.rollback()
            parecidos = []
    if parecidos:
        usuario += PARECIDOS + "\n".join(f"- {_linea(p)}" for p in parecidos)
    ej = await ejemplos_para(
        session,
        AGENTE,
        OBJETO,
        institucion_id=institucion,
        excluir_objeto_id=caso_id,
        excluir_caso_id=caso_id,
        cache=cache,
    )
    return usuario, parecidos, ej


def nueva_propuesta(
    caso_id: UUID,
    res,
    usuario: str,
    parecidos,
    ej,
    fecha: date,
    fallo="La salida no validó.",
    escalado: bool = False,
    medida_activa: bool = False,
) -> Propuesta:
    datos = res.datos
    if datos is None:
        return Propuesta(
            agente=AGENTE,
            version_prompt=PROMPT_VERSION,
            objeto_tipo=OBJETO,
            objeto_id=caso_id,
            contenido={
                "error": res.error,
                "intentos": res.intentos,
                "tokens": res.tokens,
                "revision": ["salida_invalida"],  # waits for a person (spec decision 2)
            },
            justificacion=fallo,
            estado=EstadoPropuesta.requiere_revision,
        )
    puntos, medida, calculo = puntuar(datos, usuario, fecha, escalado, medida_activa)
    claves = [k for k in rubrica.FACTORES if puntos[k] is not None] or list(rubrica.FACTORES)
    claves = sorted(claves, key=lambda k: -rubrica.PESOS[k])[:3]
    return Propuesta(
        agente=AGENTE,
        version_prompt=PROMPT_VERSION,
        objeto_tipo=OBJETO,
        objeto_id=caso_id,
        contenido={
            "puntos": puntos,
            "razones": {k: f.razon for k, f in datos.factores.items()},
            "evidencias": {k: f.evidencia for k, f in datos.factores.items()},
            "medida_estatal": medida,
            "evidencia_medida_estatal": datos.evidencia_medida_estatal,
            "calculo": asdict(calculo),
            "numero": rubrica.numero(calculo),
            "parecidos": [x.get("codigo") for x in parecidos or []],
            "ejemplos": [str(e.propuesta_id) for e in ej],
            "intentos": res.intentos,
            "tokens": res.tokens,
        },
        confianza=datos.confianza,
        justificacion=" ".join(datos.factores[k].razon for k in claves),
    )


# A road blockade or an occupation still going on keeps the case at alto (rubrica.calcular).
MEDIDAS_EN_CURSO = ("bloqueo", "toma_instalaciones")
EN_CURSO = ("activo", "intermitente")


async def _medida_en_curso(session: AsyncSession, caso_id: UUID) -> bool:
    return bool(
        await session.scalar(
            select(
                exists().where(
                    Evento.caso_id == caso_id,
                    Evento.tipo_evento_id.in_(MEDIDAS_EN_CURSO),
                    Evento.estado.in_(EN_CURSO),
                    Evento.fusionado_en_id.is_(None),
                )
            )
        )
    )


def _del_caso(caso_id: UUID):
    return select(Propuesta).where(
        Propuesta.agente == AGENTE,
        Propuesta.objeto_tipo == OBJETO,
        Propuesta.objeto_id == caso_id,
        Propuesta.historica.is_(False),
    )


async def _ultima_huella(session: AsyncSession, caso_id: UUID) -> str | None:
    """Fingerprint of the latest valid evaluation (pending, applied, corrected or reverted)."""
    p = await session.scalar(
        _del_caso(caso_id)
        .where(
            Propuesta.estado != EstadoPropuesta.requiere_revision,
            Propuesta.contenido.has_key("calculo"),  # a failure a person closed is not one
        )
        .order_by(Propuesta.created_at.desc())
        .limit(1)
    )
    return None if p is None else (p.contenido or {}).get("huella")


async def _fallida(session: AsyncSession, caso_id: UUID) -> Propuesta | None:
    return await session.scalar(
        _del_caso(caso_id)
        .where(Propuesta.estado == EstadoPropuesta.requiere_revision)
        .order_by(Propuesta.created_at.desc())
        .limit(1)
    )


async def por_evaluar(session: AsyncSession, caso: Caso, ahora: datetime):
    """(text, fingerprint, escalado, medida_activa, failures so far) when the model has something
    new to read, else None: same fingerprint as the latest valid evaluation (B3-21), or out of
    attempts on this same text (B3-19). Shared with the daily sweep, so neither a missed trigger
    nor an exhausted case is hidden once its fingerprint changes."""
    escalado = caso.estado == "escalado"
    medida_activa = await _medida_en_curso(session, caso.id)
    texto = await texto_del_caso(session, caso, ahora)
    h = huella(texto, escalado, medida_activa)
    if await _ultima_huella(session, caso.id) == h:
        return None
    fallida = await _fallida(session, caso.id)
    fallos = 0
    if fallida is not None and fallida.contenido.get("huella") == h:  # else a new fact: new round
        fallos = fallida.contenido.get("fallos") or 1
    if fallos >= REINTENTOS:  # waits for a person or a new fact
        return None
    return texto, h, escalado, medida_activa, fallos


async def evaluar_riesgo(
    session: AsyncSession,
    caso_id: UUID,
    ahora: datetime | None = None,
    parecidos: list[dict] | None = None,
    cache: dict | None = None,
) -> Propuesta | None:
    caso = await session.get(Caso, caso_id)
    if caso is None or caso.estado in INACTIVOS:  # every trigger lands here: closed cases rest
        return None
    if not settings.riesgo_activo:  # B3-20: off = no model call, from any trigger
        return None
    ahora = ahora or dates.ahora().astimezone(LA_PAZ)
    # Read before preparar: a rollback there expires `caso`.
    if (pendiente := await por_evaluar(session, caso, ahora)) is None:
        return None
    texto, h, escalado, medida_activa, fallos = pendiente
    if not await gasto_ia.presupuesto_disponible(session):  # B3-20: monthly cap reached
        log.warning("riesgo: presupuesto de IA agotado", extra={"caso_id": str(caso_id)})
        return None
    usuario, parecidos, ej = await preparar(session, caso, ahora, parecidos, cache, texto=texto)
    try:
        # Evidence must quote the case itself, so `usuario` (checked in puntuar) stays clean.
        res = await llm.completar_json(
            PROMPT, con_ejemplos(usuario, ej), EvaluacionRiesgo, agente=AGENTE
        )
    except Exception as e:  # provider down: keep it visible for a human, no text in the log
        log.warning("riesgo: error del modelo (%s)", type(e).__name__)
        res = llm.Resultado(None, 0, 0, type(e).__name__)
        fallo = "Error del modelo"
    else:
        fallo = "La salida no validó."
    p = nueva_propuesta(
        caso_id, res, usuario, parecidos, ej, ahora.date(), fallo, escalado, medida_activa
    )
    p.contenido = {**p.contenido, "huella": h}

    if res.datos is None:
        # B3-19: one pending failure per case, reused; it counts attempts on this case text.
        p.contenido = {**p.contenido, "fallos": fallos + 1}
        previa = await _fallida(session, caso_id)  # again: a rollback in preparar expires rows
        if previa is not None:
            previa.contenido, previa.justificacion = p.contenido, p.justificacion
            p = previa
        else:
            session.add(p)
        await session.flush()
        with con_propuesta(p.id):
            log.info("riesgo sin salida válida")
        await session.commit()
        return p

    viejas = (
        await session.scalars(
            update(Propuesta)
            .where(
                Propuesta.agente == AGENTE,
                Propuesta.objeto_tipo == OBJETO,
                Propuesta.objeto_id == caso_id,
                Propuesta.estado.in_(PENDIENTES),
                Propuesta.historica.is_(False),
            )
            .values(estado=EstadoPropuesta.reemplazada)
            .returning(Propuesta.id)
        )
    ).all()
    session.add(p)
    await session.flush()
    if viejas:  # a core UPDATE skips the before_flush audit (rule 5)
        audit_bulk(
            session,
            "propuesta",
            {"reemplazadas": [str(i) for i in viejas], "por": str(p.id)},
            accion="actualizar",
        )
    await riesgo_caso.reflejar(session, p)
    await aprobacion_automatica.intentar(session, p)
    with con_propuesta(p.id):
        log.info(
            "riesgo",
            extra={"tokens": res.tokens, "ejemplos": len(ej), "tokens_ejemplos": tokens_aprox(ej)},
        )
    await session.commit()
    return p
