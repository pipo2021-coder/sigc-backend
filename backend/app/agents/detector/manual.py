"""Detector for a scan an analyst uploads by hand (a petition or agreement not yet in CÓDICE).

Same prompt and schema as the CÓDICE detector; the scan's OCR text stands in for the HDR. Writes
only a `propuesta` (`caso_codice`, fuente "manual"); the case is created when it is approved.
"""

import asyncio
import logging
import re
import uuid

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.agents import llm
from app.agents.detector.agent import (
    AGENTE,
    CONFIANZA_MINIMA,
    OBJETO,
    PROMPT,
    PROMPT_VERSION,
    REACTIVACION,
    RESPUESTA_SIN_CASO,
    aplicar_si_no_espera,
    destinos_del_detector,
    justificar,
    listas_v3,
    mensaje_y_telefonos,
    proponer_reactivacion,
)
from app.agents.detector.enriquecer import (
    MAX_ESCANEO,
    PROMPT_PUNTOS,
    _Codice,
    _escribir,
    procesar_texto,
    turno,
)
from app.agents.detector.schema import DeteccionV3
from app.agents.normalizer.agent import load_context
from app.agents.reiteracion import agent as reiteracion
from app.core.context import con_propuesta
from app.core.dates import ahora
from app.integrations.codice import fuente_de_codigo
from app.models import Caso, CasoDocumento, Documento, Propuesta, Usuario
from app.models.base import Origen
from app.models.propuesta import EstadoPropuesta
from app.services.almacen import texto_de
from app.services.consultas import caso_activo_sql
from app.services.hdr import hdr_con_caso
from app.services.propuestas import REVISABLES

log = logging.getLogger("sigc.agents.detector")
# Document uploaded onto an existing case: its points become demands or an agreement of that case.
OBJETOS_CASO = ("pliego_caso", "acta_caso")
CLAVES_CASO = ("documento_id", "cargado_por", "escaneo", "error")


# A CITE as written in a letter: ASTRAN-OR-CAP/0041/2026, IBMETRO/DN/N° 0087/2026, MMAyA-1/2026
CITE_RE = re.compile(
    r"\b[A-ZÁÉÍÓÚÑ][A-Za-z0-9ÁÉÍÓÚÑ\-]*(?:/[A-Za-z0-9ÁÉÍÓÚÑ\-]+)*(?:/\s*N[°º.]\s*)?/?\s*\d{1,6}/\d{4}\b"
)


async def caso_por_cite(session, texto: str, usuario_id, documento_id) -> uuid.UUID | None:
    """The one active case of the uploader's institution whose pliego quotes a CITE this letter
    quotes. Deterministic (no model); none or several cases → None and a person decides."""
    citas = {" ".join(m.group().split()) for m in CITE_RE.finditer(texto)}
    if not citas:
        return None
    usuario = await session.get(Usuario, usuario_id)
    if usuario is None or usuario.institucion_id is None:
        return None
    casos = set()
    for cita in citas:
        casos.update(
            await session.scalars(
                select(Caso.id)
                .join(CasoDocumento, CasoDocumento.caso_id == Caso.id)
                .join(Documento, Documento.id == CasoDocumento.documento_id)
                .where(
                    Caso.institucion_propietaria_id == usuario.institucion_id,
                    caso_activo_sql(),
                    Documento.id != documento_id,
                    Documento.texto_extraido.contains(cita),
                )
            )
        )
    return casos.pop() if len(casos) == 1 else None


SIN_TEXTO = "El documento no tiene texto legible: revise el archivo o súbalo de nuevo."
SIN_LECTURA = "No se pudo leer el documento: revise el archivo o súbalo de nuevo."


async def carga_manual(
    session: AsyncSession,
    documento_id: uuid.UUID,
    usuario_id: uuid.UUID,
    tipo: str,
    nur: str | None,
    completar=llm.completar_json,
    error_previo: str | None = None,
    caso_id: uuid.UUID | None = None,
) -> Propuesta | None:
    previa = await session.scalar(
        select(Propuesta).where(
            Propuesta.objeto_tipo.in_(OBJETOS_CASO if caso_id else (OBJETO, REACTIVACION)),
            Propuesta.contenido["documento_id"].astext == str(documento_id),
            Propuesta.estado.in_(REVISABLES),
            *([Propuesta.objeto_id == caso_id] if caso_id else []),
        )
    )
    if previa:  # Celery may deliver twice; a decided proposal lets the same scan be re-uploaded
        return previa
    documento = await session.get(Documento, documento_id)
    if documento is None:
        return None
    if nur and not caso_id:
        esperando = await session.scalar(
            select(Propuesta)
            .where(
                Propuesta.agente == AGENTE,
                Propuesta.objeto_tipo == OBJETO,
                Propuesta.estado == EstadoPropuesta.requiere_revision,
                Propuesta.contenido["nur"].astext == nur,  # any fuente (spec decision 7)
                Propuesta.contenido["falta_documento"].astext == "true",
            )
            .order_by(Propuesta.created_at)
            .limit(1)
        )
        if esperando is not None:
            await _adjuntar(session, esperando.id, documento, completar, error_previo)
            return esperando
    justificacion = None
    revisar, d, res, error = [], None, None, error_previo  # error_previo: retries ran out
    ilegible = False  # OCR and model both failed (handwriting): a person reads it
    try:
        if error:
            raise ValueError(error)
        r = await texto_de(session, documento)
        escaneo = {
            "documento_ids": [str(documento_id)], "metodo": r.metodo, "paginas": r.paginas,
            "paginas_leidas": r.paginas_leidas, "truncado": r.truncado, "version": PROMPT_VERSION,
        }  # fmt: skip
        texto, ilegible = r.texto[:MAX_ESCANEO], r.ilegible
        if ilegible:
            revisar.append("manuscrito_ilegible")
    except ValueError as e:  # includes ExtraccionFallida: the same file fails every time
        error, texto = error or type(e).__name__, ""
        escaneo = {"documento_ids": [str(documento_id)], "error": error, "version": PROMPT_VERSION}
    contenido = {
        "fuente": "manual", "nur": nur, "documento_id": str(documento_id),
        "cargado_por": str(usuario_id), "referencia": "Carga manual", "escaneo": escaneo,
        "municipio_ine": None,
    }  # fmt: skip
    if error:
        revisar.append("escaneo_error")
    elif not texto.strip():
        revisar.append("escaneo_vacio")  # nothing for the LLM to read
    else:
        try:
            destinos = await destinos_del_detector(session)
            listas, ctx = await listas_v3(session, destinos)
            msg, contenido["telefonos"] = mensaje_y_telefonos({"referencia": "Carga manual"}, texto)
            res = await completar(PROMPT, msg + "\n\n" + listas, DeteccionV3, contexto=ctx)
        except (ValueError, *llm.PERMANENTES) as e:
            error = type(e).__name__
            revisar.append("escaneo_error")
        else:
            d = res.datos
            if d is None:
                revisar.append("salida_invalida")
                error = res.error
    if error:
        contenido["error"] = error
    if d is not None:
        if d.tipo == "otro" and caso_id is None and not ilegible:
            # Not a case (Álvaro 05/11/2026): discarded by the system with the Detector's reason;
            # the uploader's type no longer overrides it (uploads default to "pliego").
            contenido["deteccion"] = d.model_dump(mode="json")
            contenido["revision"] = ["no_es_caso"]
            p = Propuesta(
                agente=AGENTE, version_prompt=PROMPT_VERSION, objeto_tipo=OBJETO,
                contenido=contenido, confianza=d.confianza, justificacion=d.justificacion,
                estado=EstadoPropuesta.rechazada, motivo=d.justificacion, revisado_at=ahora(),
            )  # fmt: skip
            session.add(p)
            await session.commit()
            return p
        if d.tipo == "otro":  # on a case, the uploader knows what they attached
            d.tipo = tipo
            revisar.append("tipo_indicado_por_usuario")
            if d.fase is None and "fase" not in d.faltantes:  # v3 asks no phase for "otro"
                d.faltantes.append("fase")
        contenido["deteccion"] = d.model_dump(mode="json")
        justificacion = justificar(destinos, d)
        geo = (await load_context(session)).geo.resolve(d.departamento, d.municipio)
        contenido["municipio_ine"] = geo.municipio_ine
        if geo.problema and (d.departamento or d.municipio):
            revisar.append(geo.problema)
        if d.confianza < CONFIANZA_MINIMA:
            revisar.append("confianza_baja")
    if caso_id is None and d is not None and d.tipo == "respuesta" and texto:
        caso_id = await caso_por_cite(session, texto, usuario_id, documento_id)
        if caso_id:  # its CITE points at one case: the response joins it
            justificacion = f"Asociada al caso por el CITE que cita. {justificacion or ''}".strip()
            session.add(
                CasoDocumento(caso_id=caso_id, documento_id=documento_id, origen=Origen.manual)
            )
            await session.flush()
    if caso_id:
        return await _proponer_en_caso(session, contenido, d, tipo, caso_id, revisar, justificacion)
    ligado = select(CasoDocumento.caso_id).where(CasoDocumento.documento_id == documento_id)
    if await session.scalar(ligado):
        revisar.append("documento_con_caso")  # re-upload of a scan whose case already exists
    contenido["revision"] = revisar
    reactivacion = await proponer_reactivacion(
        session, contenido, d, justificacion, documento_id=str(documento_id)
    )
    if reactivacion is not None:
        session.add(reactivacion)
        await session.flush()
        await aplicar_si_no_espera(session, reactivacion)
        await session.commit()
        return reactivacion
    if nur and await hdr_con_caso(session, fuente_de_codigo(nur), nur):
        revisar.append("hdr_con_caso")
    if d is not None and d.tipo == "respuesta":  # parked: its approval refuses (carga_codice)
        revisar.append("respuesta_sin_caso")
        justificacion = f"{RESPUESTA_SIN_CASO} {justificacion or ''}".strip()
    if not justificacion:  # say what happened: an unread file is not a model failure
        justificacion = (
            SIN_TEXTO if "escaneo_vacio" in revisar
            else SIN_LECTURA if "escaneo_error" in revisar
            else "La salida no validó."
        )  # fmt: skip
    p = Propuesta(
        agente=AGENTE, version_prompt=PROMPT_VERSION, objeto_tipo=OBJETO,
        contenido=contenido, confianza=d.confianza if d else None,
        justificacion=justificacion,
        estado=EstadoPropuesta.requiere_revision if revisar else EstadoPropuesta.pendiente,
    )  # fmt: skip
    session.add(p)
    await session.flush()
    if "respuesta_sin_caso" not in revisar:  # parked: its approval refuses, a person decides
        await aplicar_si_no_espera(session, p)
    await session.commit()
    return p


async def _proponer_en_caso(
    session, contenido, d, tipo, caso_id, revisar, justificacion=None
) -> Propuesta:
    """`pliego_caso` / `acta_caso`: the document is already linked, so no case is created."""
    dump = d.model_dump(mode="json") if d else {}
    respuesta = d is not None and d.tipo == "respuesta"
    contenido = {
        **{k: v for k, v in contenido.items() if k in CLAVES_CASO},
        "fuente": "manual", "fecha": None,
        # a response joins as a follow-up instead (carga_codice.agregar_a_caso)
        **({"tipo": "respuesta", "justificacion": d.justificacion} if respuesta else {}),
        "puntos": dump.get("puntos", []),
        "fecha_documento": dump.get("fecha_documento"),
        "medidas": dump.get("medidas", []),
        "revision": revisar,
    }  # fmt: skip
    if d is not None and d.confianza < CONFIANZA_MINIMA and "confianza_baja" not in revisar:
        revisar.append("confianza_baja")
    if d is not None and not d.puntos and not respuesta:
        revisar.append("sin_puntos")
    p = Propuesta(
        agente=AGENTE, version_prompt=PROMPT_VERSION,
        objeto_tipo="pliego_caso" if tipo == "pliego" else "acta_caso", objeto_id=caso_id,
        contenido=contenido, confianza=d.confianza if d else None,
        justificacion=justificacion or "La salida no validó.",
        estado=EstadoPropuesta.requiere_revision if revisar else EstadoPropuesta.pendiente,
    )  # fmt: skip
    session.add(p)
    if p.objeto_tipo == "pliego_caso" and not respuesta:
        reiteracion.encolar(session, p)  # E20: points the case already has
    await session.flush()
    await aplicar_si_no_espera(session, p)
    await session.commit()
    return p


async def _adjuntar(session, pid, documento: Documento, completar, error_previo) -> None:
    """Spec A.4: the upload is the scan a parked CÓDICE proposal waits for. Unless the hourly
    re-check got there first, it joins `escaneo.documento_ids` (the approval links those to the
    case) and the enrichment runs on its OCR."""
    async with turno(session, pid) as libre:
        if not libre:  # the re-check found a scan first: this upload changes nothing
            return
        p = await session.get(Propuesta, pid, populate_existing=True)
        ids = [*p.contenido.get("escaneo", {}).get("documento_ids", []), str(documento.id)]
        try:
            if error_previo:  # retries ran out
                raise ValueError(error_previo)
            try:
                r = await texto_de(session, documento)
            except ValueError:  # unreadable upload: still no readable document (decision 5)
                texto, metodo, extra, ilegible = "", None, {}, False
            else:
                texto, metodo, ilegible = r.texto, r.metodo, r.ilegible
                extra = {"paginas": r.paginas, "paginas_leidas": r.paginas_leidas}
                extra["truncado"] = r.truncado
            hdr = await _hdr(p.contenido["fuente"], p.contenido["nur"], pid)
            await procesar_texto(
                session, pid, texto, ids, metodo,
                completar=completar, hdr=hdr, extra=extra, ilegible=ilegible,
            )  # fmt: skip
        except (ValueError, *llm.PERMANENTES) as e:  # same file fails every time: a human looks
            await session.rollback()
            escaneo = {"documento_ids": ids, "error": error_previo or type(e).__name__}
            await _escribir(
                session, pid, None, escaneo | {"version": PROMPT_PUNTOS}, "escaneo_error",
                EstadoPropuesta.requiere_revision,
            )  # fmt: skip
            await session.commit()


async def _hdr(fuente: str, nur: str, pid) -> str:
    """HDR text as on the CÓDICE path (cut in the simulation); a CÓDICE failure must not lose
    the upload, so it goes on without it."""
    codice = _Codice()
    try:
        return await asyncio.to_thread(codice.hdr, fuente, nur)
    except Exception as e:
        with con_propuesta(pid):
            log.warning("carga: propuesta %s sin texto de HDR (%s)", pid, type(e).__name__)
        return ""
    finally:
        codice.cerrar()
