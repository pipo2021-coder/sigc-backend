"""Evaluator agent: a registered response vs. what was asked -> satisface/parcial/no_satisface.

It only inserts a `propuesta` (project rule); the system user applies it point by point by
the rule in services/aprobacion_automatica.py (the rest waits for the analyst), through
services.respuestas.evaluar. An incomplete result escalates exactly like silence.
"""

import asyncio
import contextlib
import logging
import re
from pathlib import Path

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.agents import llm
from app.agents.evaluador.schema import Evaluacion, EvaluacionSeguimiento
from app.agents.riesgo.agent import _citada, _normal
from app.core import dates
from app.core.context import con_propuesta
from app.integrations.escaneos import lector_para
from app.models import (
    Acuerdo,
    Caso,
    Compromiso,
    Demanda,
    Documento,
    Propuesta,
    Respuesta,
    Seguimiento,
)
from app.models.base import Origen
from app.models.propuesta import EstadoPropuesta
from app.services import almacen, aprobacion_automatica, avances_hdr
from app.services import lectura_proyectos as lectura_svc

log = logging.getLogger("sigc.agents.evaluador")
AGENTE = "evaluador"
PROMPT_VERSION = "prompt_v6"
PROMPT = (Path(__file__).parent / f"{PROMPT_VERSION}.md").read_text(encoding="utf-8")
MAX_TEXTO = 20_000  # same cap as the detector's scans (enriquecer.MAX_ESCANEO)
CONFIANZA_MINIMA = 0.6  # same threshold as the classifier
VERSION_SEGUIMIENTO = "prompt_seg_v7"  # version_prompt is varchar(20)
PROMPT_SEGUIMIENTO = (Path(__file__).parent / f"{VERSION_SEGUIMIENTO}.md").read_text(
    encoding="utf-8"
)


def _promesa(promesa, texto: str) -> dict | None:
    """The promise as content (ISO date), only if its quote really is in the text read."""
    if promesa is None or not _citada(promesa.cita, _normal(re.sub(r"\s+", " ", texto))):
        return None
    return promesa.model_dump(mode="json")


def _fecha_de(fecha) -> str:
    """The reference date for a yearless promise (the item's own date, else today)."""
    return f"FECHA DE LA RESPUESTA: {(fecha or dates.hoy_la_paz()):%d/%m/%Y}"


def armar_usuario_seguimiento(
    puntos: list[dict], texto: str, fecha=None, proyectos=(), compromisos=()
) -> str:
    """The message for a document read against every open item (`puntos`: dicts with `texto`
    and `demanda_id` or `compromiso_id`); `compromisos`: texts of the acta's own commitments when
    the document is an acta (E12). Also what evals/evaluador sends."""
    lista = "\n".join(
        f"{i}. [{'demanda' if 'demanda_id' in x else 'compromiso'}] {x['texto']}"
        for i, x in enumerate(puntos, 1)
    )
    acta = (
        "COMPROMISOS DEL ACTA:\n"
        + "\n".join(f"[{i}] {t}" for i, t in enumerate(compromisos, 1))[:MAX_TEXTO]
        + "\n\n"
        if compromisos
        else ""
    )
    return (
        f"PUNTOS ABIERTOS DEL CASO:\n{lista[:MAX_TEXTO]}\n\n{acta}{seccion_proyectos(proyectos)}"
        f"{_fecha_de(fecha)}\n\nEL DOCUMENTO:\n{texto[:MAX_TEXTO]}"
    )


async def _compromisos_del_acta(session: AsyncSession, caso_id, documento_id) -> list[tuple]:
    """(id, texto) of the commitments of the case's acta that is this document, if any."""
    filas = await session.execute(
        select(Compromiso.id, Compromiso.texto)
        .join(Acuerdo, Acuerdo.id == Compromiso.acuerdo_id)
        .where(
            Acuerdo.caso_id == caso_id,
            Acuerdo.documento_id == documento_id,
            Acuerdo.es_cumplimiento.is_(False),
        )
        .order_by(Compromiso.created_at, Compromiso.id)
    )
    return list(filas.all())


def seccion_proyectos(proyectos: list[dict]) -> str:
    """The zone's PRISMA projects, numbered for the model to point at (empty list: no section)."""
    if not proyectos:
        return ""
    lineas = [
        f"[{i}] {p['nombre']} · {p['municipio'] or 'sin municipio'} · {p['estado'] or 'sin estado'}"
        + (f" · (sugerido: {p['papel']})" if p.get("papel") else "")
        for i, p in enumerate(proyectos, 1)
    ]
    return "PROYECTOS DE PRISMA EN LA ZONA DEL CASO:\n" + "\n".join(lineas) + "\n\n"


async def _proyectos(session: AsyncSession, caso_id) -> list[dict]:
    """The political reading's candidates for the case, marked with the role it suggested."""
    papeles = await lectura_svc.sugeridos(session, caso_id)
    return [
        c | {"papel": papeles.get(c["id"])}
        for c in await lectura_svc.candidatos(session, await session.get(Caso, caso_id))
    ]


def _id_proyecto(numero: int | None, proyectos: list[dict]) -> str | None:
    return proyectos[numero - 1]["id"] if numero else None


def armar_usuario(pedido: str, texto: str, fecha=None, proyectos: list[dict] = ()) -> str:
    return (
        f"LO PEDIDO:\n{pedido[:MAX_TEXTO]}\n\n{seccion_proyectos(proyectos)}{_fecha_de(fecha)}\n\n"
        f"LA RESPUESTA:\n{texto[:MAX_TEXTO]}"
    )


async def _pedido(session: AsyncSession, r: Respuesta):
    """(texto de lo pedido, caso_id) of the demand or commitment the response answers."""
    if r.demanda_id:
        d = await session.get(Demanda, r.demanda_id)
        return d.texto, d.caso_id
    c = await session.get(Compromiso, r.compromiso_id)
    return c.texto, await session.scalar(select(Acuerdo.caso_id).where(Acuerdo.id == c.acuerdo_id))


async def escaneo_codice(
    session: AsyncSession, fuente: str, documento_id: int, tipo: str, codice, lector
) -> Documento | None:
    """Store the CÓDICE document's scans until the first readable one, which is returned
    (stored, not linked nor committed)."""
    from app.agents.detector import enriquecer  # noqa: PLC0415  (heavy imports, only for CÓDICE)

    propio = codice is None
    codice = codice or enriquecer._Codice()
    try:
        adjuntos = await asyncio.to_thread(codice.adjuntos, fuente, documento_id, interno=True)
        if not adjuntos:
            return None
        with contextlib.ExitStack() as pila:
            lector = lector or pila.enter_context(lector_para(fuente))
            for a in adjuntos:
                datos = await asyncio.to_thread(enriquecer._leer, lector, a)
                doc = await almacen.guardar_documento(session, datos, tipo)
                if (await almacen.texto_de(session, doc)).texto.strip():
                    return doc
            return None
    finally:
        if propio:
            codice.cerrar()


async def _adjunto_codice(session: AsyncSession, r: Respuesta, codice, lector) -> Documento | None:
    """Store the first readable scan of the CÓDICE document and link it to the response."""
    doc = await escaneo_codice(
        session, r.codice_fuente, r.codice_documento_id, "respuesta", codice, lector
    )
    if doc is not None:
        r.documento_id = doc.id
    await session.commit()  # the stored document outlives any later failure
    return doc


async def evaluar_respuesta(
    session: AsyncSession, respuesta_id, codice=None, lector=None
) -> Propuesta | None:
    r = await session.get(Respuesta, respuesta_id)
    if r is None:
        return None
    if r.documento_id is None and r.codice_documento_id is not None:
        try:
            await _adjunto_codice(session, r, codice, lector)
        except Exception:  # CÓDICE or scans server down: nothing to compare now
            await session.rollback()
            log.warning("evaluador: adjunto CÓDICE inaccesible", extra={"respuesta_id": str(r.id)})
            return None
    doc = await session.get(Documento, r.documento_id) if r.documento_id else None
    try:
        texto = (await almacen.texto_de(session, doc)).texto.strip() if doc else ""
    except Exception:  # missing file, OCR failure: the analyst evaluates by hand
        log.warning("evaluador: sin texto legible", extra={"respuesta_id": str(respuesta_id)})
        texto = ""
    if not texto:
        return None  # nothing to compare
    if await session.scalar(
        select(Propuesta.id).where(Propuesta.agente == AGENTE, Propuesta.objeto_id == respuesta_id)
    ):
        return None  # a task retry must not propose twice
    pedido, caso_id = await _pedido(session, r)
    proyectos = await _proyectos(session, caso_id)
    usuario = armar_usuario(pedido, texto, r.fecha, proyectos)
    try:
        res = await llm.completar_json(
            PROMPT, usuario, Evaluacion, contexto={"proyectos": len(proyectos)}
        )
    except Exception as e:  # provider down: keep it visible for a human, no text in the log
        log.warning("evaluador: error del modelo (%s)", type(e).__name__)
        res = llm.Resultado(None, 0, 0, type(e).__name__)
        fallo = "Error del modelo"
    else:
        fallo = "La salida no validó."
    datos = res.datos
    revisar = datos is None or datos.confianza < CONFIANZA_MINIMA
    contenido = {"caso_id": str(caso_id), "intentos": res.intentos, "tokens": res.tokens}
    contenido |= (
        datos.model_dump(mode="json") if datos
        else {"error": res.error, "revision": ["salida_invalida"]}  # waits for a person
    )  # fmt: skip
    for x in contenido.get("puntos", []):  # the list position becomes the project's real id
        x["proyecto"] = _id_proyecto(x["proyecto"], proyectos)
    if datos:  # only a demand's reply can leave a watched promise
        contenido["promesa"] = _promesa(datos.promesa, texto[:MAX_TEXTO]) if r.demanda_id else None
    p = Propuesta(
        agente=AGENTE,
        version_prompt=PROMPT_VERSION,
        objeto_tipo="evaluacion_respuesta",
        objeto_id=respuesta_id,
        contenido=contenido,
        confianza=datos.confianza if datos else None,
        justificacion=datos.justificacion if datos else fallo,
        estado=EstadoPropuesta.requiere_revision if revisar else EstadoPropuesta.pendiente,
    )
    session.add(p)
    await session.flush()
    with con_propuesta(p.id):
        log.info("evaluador")
    # No escalation here: applying the verdict (system or person) opens respuesta_incompleta.
    await aprobacion_automatica.intentar(session, p)
    await session.commit()
    return p


async def evaluar_seguimiento(
    session: AsyncSession, seguimiento_id, codice=None, lector=None
) -> Propuesta | None:
    """The document of a CÓDICE seguimiento, or of a response uploaded through Carga (manual),
    vs. every open item of its case. It proposes (`evaluacion_seguimiento`); the system then
    converts the points the rule lets it (aprobacion_automatica), each an evaluated response."""
    seg = await session.get(Seguimiento, seguimiento_id)
    if seg is None or seg.origen not in (Origen.codice, Origen.manual):
        return None
    if await session.scalar(
        select(Propuesta.id).where(
            Propuesta.objeto_tipo == "evaluacion_seguimiento", Propuesta.objeto_id == seg.id
        )
    ):
        return None  # a task retry must not propose twice
    if seg.documento_id is None and seg.codice_documento_id is not None:
        try:
            doc = await escaneo_codice(
                session, seg.codice_fuente, seg.codice_documento_id, "otro", codice, lector
            )
            # an analyst's upload during the fetch wins: the scan stays stored, unlinked
            await session.refresh(seg, with_for_update=True)
            if doc is not None and seg.documento_id is None:
                await avances_hdr.adjuntar(session, seg, doc, Origen.codice)
            await session.commit()  # the stored document outlives any later failure
        except Exception:  # CÓDICE or scans server down: the analyst can still upload it
            await session.rollback()
            log.warning("evaluador: adjunto CÓDICE inaccesible", extra={"seguimiento": str(seg.id)})
            return None
    if seg.documento_id is None:
        return None  # no scan in CÓDICE: nothing to read until the analyst uploads one
    acta = await _compromisos_del_acta(session, seg.caso_id, seg.documento_id)
    propios = {str(i) for i, _ in acta}  # an acta never answers its own commitments
    puntos = [
        x
        for x in await avances_hdr.puntos_abiertos(session, seg.caso_id)
        if x.get("compromiso_id") not in propios
    ]
    if not puntos:
        return None
    doc = await session.get(Documento, seg.documento_id)
    try:
        texto = (await almacen.texto_de(session, doc)).texto.strip()
    except Exception:  # missing file, OCR failure: the analyst reads it by hand
        log.warning("evaluador: sin texto legible", extra={"seguimiento": str(seg.id)})
        texto = ""
    contenido = {
        "caso_id": str(seg.caso_id), "seguimiento_id": str(seg.id),
        "documento_id": str(seg.documento_id),
    }  # fmt: skip
    datos, fallo = None, "El documento no tiene texto legible."
    if texto:
        proyectos = await _proyectos(session, seg.caso_id)
        usuario = armar_usuario_seguimiento(
            puntos, texto, seg.fecha, proyectos, [t for _, t in acta]
        )
        try:
            res = await llm.completar_json(
                PROMPT_SEGUIMIENTO, usuario, EvaluacionSeguimiento,
                contexto={"n": len(puntos), "proyectos": len(proyectos), "compromisos": len(acta)},
                agente=AGENTE,
            )  # fmt: skip
        except Exception as e:  # provider down: keep it visible for a human, no text in the log
            log.warning("evaluador: error del modelo (%s)", type(e).__name__)
            res, fallo = llm.Resultado(None, 0, 0, type(e).__name__), "Error del modelo"
        else:
            fallo = "La salida no validó."
        datos = res.datos
        contenido |= {"intentos": res.intentos, "tokens": res.tokens}
        if datos is None:
            contenido["error"] = res.error
    else:
        contenido["error"] = "sin_texto"
    if datos is not None:
        por_numero = {x.numero: x for x in datos.puntos}
        contenido |= {
            "puntos": [
                {
                    **{k: v for k, v in x.items() if k.endswith("_id")},
                    "pedido": x["texto"],
                    "respondido": por_numero[i].respondido,
                    "estado": por_numero[i].estado,
                    "promesa": _promesa(por_numero[i].promesa, texto[:MAX_TEXTO]),
                    "proyecto": _id_proyecto(por_numero[i].proyecto, proyectos),
                }
                # E12: only a demand can be answered by the acta's commitment
                | (
                    {"compromiso_acta_id": str(acta[por_numero[i].compromiso - 1][0])}
                    if por_numero[i].compromiso and "demanda_id" in x
                    else {}
                )
                for i, x in enumerate(puntos, 1)
            ],
            "resultado": datos.resultado, "justificacion": datos.justificacion,
            "confianza": datos.confianza, "destinatario": datos.destinatario,
        }  # fmt: skip
    revisar = datos is None or datos.confianza < CONFIANZA_MINIMA
    p = Propuesta(
        agente=AGENTE,
        version_prompt=VERSION_SEGUIMIENTO,
        objeto_tipo="evaluacion_seguimiento",
        objeto_id=seg.id,
        contenido=contenido,
        confianza=datos.confianza if datos else None,
        justificacion=datos.justificacion if datos else fallo,
        estado=EstadoPropuesta.requiere_revision if revisar else EstadoPropuesta.pendiente,
    )
    session.add(p)
    try:
        await session.flush()
    except IntegrityError:  # a concurrent run (upload + sync) proposed it first
        await session.rollback()
        return None
    with con_propuesta(p.id):
        log.info("evaluador seguimiento")
    await aprobacion_automatica.intentar(session, p)
    await session.commit()
    return p
