"""Competence agent: which dirección or entity under tutelage owns a demand, or
fuera_de_competencia (spec §1).

It only inserts a `propuesta` (project rule); approving it sets the demand's
`cargo_competente_id` / `entidad_responsable_id` / `fuera_de_competencia`
(services.propuestas._aplicar).
"""

import logging
from pathlib import Path

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.agents import llm
from app.agents.competencia.schema import Competencia
from app.core.context import con_propuesta
from app.core.dates import hoy_la_paz
from app.models import Caso, Demanda, Propuesta
from app.models.propuesta import EstadoPropuesta
from app.services import aprobacion_automatica, asignacion
from app.services.derivacion import cargar_destinos
from app.services.ejemplos import con_ejemplos, ejemplos_para, tokens_aprox
from app.services.riesgo import nivel_agente, riesgo_vigente

log = logging.getLogger("sigc.agents.competencia")
AGENTE = "competencia"
OBJETO = "competencia_demanda"
PROMPT_VERSION = "prompt_v4"
PROMPT = (Path(__file__).parent / f"{PROMPT_VERSION}.md").read_text(encoding="utf-8")
CONFIANZA_MINIMA = 0.6  # same threshold as the classifier


def _linea_cargo(c) -> str:
    nivel = getattr(getattr(c, "nivel", None), "value", getattr(c, "nivel", None)) or "-"
    return f"- {c.id} | {c.nombre} | {nivel} | {c.unidad or '-'} | {c.funciones or '-'}"


def armar_usuario(cargos, texto: str, entidades=(), unidades=()) -> str:
    """`cargos`: id, nombre, nivel, unidad, funciones; `entidades`: sigla, nombre, competencias;
    `unidades`: units that handled the case's route sheets (CÓDICE hint, may be empty)."""
    lista = "\n".join(f"- {e.sigla} | {e.nombre} | {e.competencias or '-'}" for e in entidades)
    hoja = ""
    if unidades:
        nombres = "\n".join(f"- {u.nombre}" for u in unidades)
        hoja = (
            "UNIDADES QUE YA TRAMITARON LAS HOJAS DE RUTA DEL CASO (referencia, no obligatoria):\n"
            f"{nombres}\n\n"
        )
    return (
        "DIRECCIONES Y VICEMINISTERIOS (id | nombre | nivel | unidad | funciones):\n"
        + "\n".join(_linea_cargo(c) for c in cargos)
        + f"\n\nENTIDADES BAJO TUICION (sigla | nombre | funciones):\n{lista}\n\n{hoja}"
        f"DEMANDA:\n{texto[:20_000]}"
    )


async def proponer_competencia(
    session: AsyncSession, demanda_id, cache: dict | None = None
) -> Propuesta | None:
    d = await session.get(Demanda, demanda_id)
    if d is None or d.cargo_competente_id or d.fuera_de_competencia:
        return None  # already decided
    if await session.scalar(
        select(Propuesta.id).where(
            Propuesta.agente == AGENTE,
            Propuesta.objeto_id == demanda_id,
            Propuesta.estado.in_((EstadoPropuesta.pendiente, EstadoPropuesta.requiere_revision)),
            Propuesta.historica.is_(False),
        )
    ):
        return None  # one pending proposal per demand
    caso = await session.get(Caso, d.caso_id)
    if caso is None:
        return None
    preparado = await preparar(session, d, caso, cache)
    if preparado is None:
        return None  # nothing to choose from
    usuario, contexto, ej = preparado
    try:
        res = await llm.completar_json(PROMPT, usuario, Competencia, contexto=contexto)
    except Exception as e:  # provider down: keep it visible for a human, no text in the log
        log.warning("competencia: error del modelo (%s)", type(e).__name__)
        res = llm.Resultado(None, 0, 0, type(e).__name__)
        fallo = "Error del modelo"
    else:
        fallo = "La salida no validó."
    plazo = None
    # Deterministic, never from the model; nothing to schedule when it is not ours.
    if res.datos is not None and not res.datos.fuera_de_competencia:
        plazo = asignacion.plazo_sugerido(
            riesgo_vigente(caso), d.plazo, hoy_la_paz(), nivel=nivel_agente(caso)
        )
    p = nueva_propuesta(d, res, ej, fallo, plazo)
    session.add(p)
    await session.flush()
    await aprobacion_automatica.intentar(session, p)
    await session.commit()
    with con_propuesta(p.id):
        log.info(
            "competencia",
            extra={"tokens": res.tokens, "ejemplos": len(ej), "tokens_ejemplos": tokens_aprox(ej)},
        )
    return p


async def preparar(session: AsyncSession, d: Demanda, caso: Caso, cache: dict | None = None):
    """(user text, validation context, examples), or None with no dirección to choose from.

    Shared with scripts/pasada_historica.py."""
    # Direcciones (inactive too: activo means "can be notified", not "owns no topic") and the
    # entities under tutelage: the same lists the Detector chooses from.
    destinos = await cargar_destinos(
        session, caso.institucion_propietaria_id, con_viceministerios=True
    )
    cargos = destinos.cargos
    if not cargos:
        return None
    ej = await ejemplos_para(
        session,
        AGENTE,
        OBJETO,
        institucion_id=caso.institucion_propietaria_id,
        excluir_objeto_id=d.id,
        excluir_caso_id=d.caso_id,
        cache=cache,
    )
    # CÓDICE down or no sheets: the hint is simply omitted (unidades_tramitadas never raises).
    clave = ("unidades_tramitadas", caso.id)  # same case, same CÓDICE answer: ask once per run
    if cache is not None and clave in cache:
        unidades = cache[clave]
    else:
        unidades = await asignacion.unidades_tramitadas(
            session, caso, caso.institucion_propietaria_id
        )
        if cache is not None:
            cache[clave] = unidades
    usuario = con_ejemplos(armar_usuario(cargos, d.texto, destinos.entidades, unidades), ej)
    contexto = destinos.contexto
    return usuario, {"cargos": contexto["cargos"], "siglas": contexto["siglas"]}, ej


def nueva_propuesta(
    d: Demanda, res, ej: list, fallo: str = "La salida no validó.", plazo=None
) -> Propuesta:
    """`plazo`: (date, rule) from asignacion.plazo_sugerido, stored beside the model's answer."""
    datos = res.datos
    revisar = datos is None or datos.confianza < CONFIANZA_MINIMA
    contenido = {
        "caso_id": str(d.caso_id),
        "intentos": res.intentos,
        "tokens": res.tokens,
        "ejemplos": [str(e.propuesta_id) for e in ej],
    } | (
        datos.model_dump(mode="json") if datos
        else {"error": res.error, "revision": ["salida_invalida"]}  # waits for a person
    )  # fmt: skip
    if plazo:
        contenido |= {"plazo_interno": plazo[0].isoformat(), "regla_plazo": plazo[1]}
    return Propuesta(
        agente=AGENTE,
        version_prompt=PROMPT_VERSION,
        objeto_tipo=OBJETO,
        objeto_id=d.id,
        contenido=contenido,
        confianza=datos.confianza if datos else None,
        justificacion=datos.justificacion if datos else fallo,
        estado=EstadoPropuesta.requiere_revision if revisar else EstadoPropuesta.pendiente,
    )
