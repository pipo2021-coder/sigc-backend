"""Case documents: download and extracted text. Anything not visible is a 404, never a 403."""

import hashlib
import logging
import re
import uuid
from datetime import timedelta
from pathlib import PurePath

from fastapi import APIRouter, Depends, File, Form, HTTPException, UploadFile
from fastapi.responses import FileResponse
from sqlalchemy import or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.agents.detector import tasks
from app.api.deps import filtrar_casos, get_current_user
from app.api.propuestas import _duena
from app.core.audit import audit_bulk
from app.core.config import settings
from app.core.dates import ahora
from app.core.db import get_session
from app.core.permissions import puede
from app.integrations.codice import normalizar_codigo_hr
from app.models import Auditoria, Caso, CasoDocumento, Documento, Propuesta, Usuario
from app.models.base import Origen
from app.models.propuesta import EstadoPropuesta
from app.services import carga_codice
from app.services.almacen import ArchivoDemasiadoGrande, guardar_documento, ruta_absoluta
from app.services.aprobacion_automatica import por_que_espera
from app.services.edicion import _no_cerrado

router = APIRouter(prefix="/documentos", tags=["documentos"])
log = logging.getLogger("sigc.documentos")

MIME = {
    "pdf": "application/pdf",
    "jpg": "image/jpeg",
    "png": "image/png",
    "tif": "image/tiff",
    "docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
}


async def _visible(session: AsyncSession, documento_id: uuid.UUID, user: Usuario):
    """(documento, codigo of a visible linked case) or 404; roles without "validar" get 404 too."""
    if not puede(user.rol, "validar"):
        raise HTTPException(404, "Documento no encontrado.")
    fila = (
        await session.execute(
            filtrar_casos(select(Documento, Caso.codigo), user)
            .join(CasoDocumento, CasoDocumento.caso_id == Caso.id)
            .where(CasoDocumento.documento_id == Documento.id, Documento.id == documento_id)
            .limit(1)
        )
    ).first()
    if fila is not None:
        return fila
    # Not linked yet: a proposal in Validación shows it to the owner institution (rule 8).
    if await _duena(session, user):
        documento = await session.scalar(
            select(Documento).where(
                Documento.id == documento_id,
                select(Propuesta.id)
                .where(Propuesta.contenido["documento_id"].astext == str(documento_id))
                .exists(),
            )
        )
        if documento is not None:
            return documento, "sin-caso"
    raise HTTPException(404, "Documento no encontrado.")


@router.get("/{documento_id}/archivo")
async def archivo(
    documento_id: uuid.UUID,
    session: AsyncSession = Depends(get_session),
    user: Usuario = Depends(get_current_user),
):
    documento, codigo = await _visible(session, documento_id, user)
    ruta = ruta_absoluta(documento)
    if not ruta.is_file():
        raise HTTPException(404, "Documento no encontrado.")
    ext = ruta.suffix.lstrip(".")
    # Never the uploaded name: it may carry personal data.
    return FileResponse(ruta, media_type=MIME[ext], filename=f"{documento.tipo}-{codigo}.{ext}")


@router.get("/{documento_id}/texto")
async def texto(
    documento_id: uuid.UUID,
    session: AsyncSession = Depends(get_session),
    user: Usuario = Depends(get_current_user),
):
    documento, _ = await _visible(session, documento_id, user)
    if documento.texto_extraido is None:  # OCR can take minutes: never inside a request
        raise HTTPException(409, "El texto todavía no se extrajo.")
    return {"texto": documento.texto_extraido}


ANALISIS_VENTANA = timedelta(hours=24)
LISTO_VISIBLE = timedelta(minutes=10)
_REVISABLES = (EstadoPropuesta.pendiente, EstadoPropuesta.requiere_revision)


@router.get("/en-analisis")
async def en_analisis(
    session: AsyncSession = Depends(get_session), user: Usuario = Depends(get_current_user)
):
    """Manual uploads of the user's institution the Detector is still reading, and the ones it
    just finished (with their proposal), so Validación shows work in progress (rule 8)."""
    if not puede(user.rol, "validar") or user.institucion_id is None:
        raise HTTPException(404, "No encontrado.")
    hace = ahora()
    filas = (
        await session.execute(
            select(Auditoria.despues, Auditoria.fecha, Usuario.nombre)
            .join(Usuario, Usuario.id == Auditoria.usuario_id)
            .where(
                Auditoria.objeto_tipo == "documento",
                Auditoria.accion == "carga",
                Auditoria.despues["accion"].astext == "carga_manual",
                Auditoria.fecha >= hace - ANALISIS_VENTANA,
                Usuario.institucion_id == user.institucion_id,
            )
            .order_by(Auditoria.fecha.desc())
        )
    ).all()
    existen = {
        str(i)
        for i in await session.scalars(
            select(Documento.id).where(
                Documento.id.in_([uuid.UUID(d["documento_id"]) for d, *_ in filas])
            )
        )
    }  # the audit row outlives a deleted document
    items, apagados = [], {}
    for d, fecha, quien in filas:
        if d.get("caso_id") and d.get("tipo") not in (*TIPOS_NUEVOS, "acta"):
            continue  # attachments to a case are only linked: nothing is analysed
        if d["documento_id"] not in existen:
            continue
        doc = d["documento_id"]
        p = await session.scalar(
            select(Propuesta)
            .where(
                or_(
                    Propuesta.contenido["documento_id"].astext == doc,
                    Propuesta.contenido["escaneo"]["documento_ids"].contains([doc]),
                )
            )
            .order_by(Propuesta.created_at.desc())
            .limit(1)
        )
        # Discarded by the system as not a case: shown a while, with the Detector's reason.
        descartado = p is not None and "no_es_caso" in (p.contenido.get("revision") or [])
        aplicada = (
            p is not None
            and not descartado
            and p.estado == EstadoPropuesta.aprobada
            and p.aprobada_por_sistema
        )
        reciente = p is not None and hace - (p.revisado_at or p.created_at) <= LISTO_VISIBLE
        # Waiting for a person: shown while it can still be reviewed; applied or discarded: a while.
        if (
            p is not None
            and not (reciente and (aplicada or descartado))
            and (descartado or p.estado not in _REVISABLES)
        ):
            continue
        item = {
            "documento_id": doc,
            "nombre": d.get("nombre"),
            "tipo": d.get("tipo"),
            "subido_at": fecha.isoformat(),
            "subido_por": quien,
            "motivo": p.motivo if descartado else None,
            "propuesta_id": p and str(p.id),
            "propuesta_tipo": p and p.objeto_tipo,
        }
        if p is None:
            item["estado"] = "fallido" if hace - fecha > ANALISIS_MAX else "analizando"
        elif descartado:
            item["estado"] = "descartado"
        elif aplicada:
            item["estado"] = "aplicado"
            caso_id = (
                await carga_codice.caso_creado(session, p)
                if p.objeto_tipo == "caso_codice"
                else p.objeto_id
            )
            caso = (
                caso_id
                and (
                    await session.execute(
                        filtrar_casos(
                            select(Caso.id, Caso.codigo, Caso.titulo).where(Caso.id == caso_id),
                            user,
                        )
                    )
                ).first()
            )  # reverted, deleted or out of scope (rule 8): null
            item["caso"] = caso and {
                "id": str(caso.id),
                "codigo": caso.codigo,
                "titulo": caso.titulo,
            }
            item["unido"] = p.objeto_tipo != "caso_codice"
        elif {"escaneo_error", "escaneo_vacio"} & set(p.contenido.get("revision") or []):
            item["estado"] = "ilegible"
        else:
            item["estado"] = "espera"
            espera = await por_que_espera(session, p, apagados)
            item["motivo_espera"] = espera and espera["codigo"]
        items.append(item)
    return {"items": items}


TIPOS_NUEVOS = ("pliego", "acuerdo")
# Attached to an existing case: pliego/acuerdo/acta get a proposal, the rest are only linked.
TIPOS_ENLACE = ("respuesta", "evidencia")
TIPOS_SOBRE_CASO = (*TIPOS_NUEVOS, "acta", "respuesta", "evidencia", "otro")
NUR = re.compile(r"^[A-Za-z0-9/._-]{1,40}$")
YA_EN_CASO = "Este documento ya está en el caso."
LIMITE = "El archivo supera 25 MB."


NO_ENCOLADO = (
    "El documento quedó guardado, pero el sistema no pudo ponerlo en lectura. "
    "Vuelva a subirlo en unos minutos."
)


def encolar(tarea, *args) -> dict:
    """Queue a task after the commit; a queue down is not a 500 (the document is already
    stored): the user gets a warning and uploading the same file again re-queues it."""
    try:
        tarea.delay(*args)
    except Exception:
        log.warning("no se pudo encolar la lectura del documento", exc_info=True)
        return {"aviso": NO_ENCOLADO}
    return {}


EN_ANALISIS = "Este documento ya se está analizando: aparecerá en Validación en unos minutos."
EN_VALIDACION = "Este documento ya se cargó y está en Validación."
ANALISIS_MAX = timedelta(minutes=10)  # a load with no proposal by then failed: it may be retried


async def _en_curso(session: AsyncSession, contenido: bytes) -> str | None:
    """Why a new upload of these bytes is refused: the same file is still being read, or its
    proposal waits in Validación (simulacro 05/11/2026: two tasks at once made two proposals).
    A decided proposal lets the file be uploaded again."""
    doc_id = await session.scalar(
        select(Documento.id).where(Documento.sha256 == hashlib.sha256(contenido).hexdigest())
    )
    if doc_id is None:
        return None
    estados = (
        await session.scalars(
            select(Propuesta.estado).where(
                Propuesta.objeto_tipo.in_(("caso_codice", "reactivacion_caso")),
                Propuesta.contenido["documento_id"].astext == str(doc_id),
            )
        )
    ).all()
    if any(e in _REVISABLES for e in estados):
        return EN_VALIDACION
    if not estados and await session.scalar(
        select(Auditoria.id)
        .where(
            Auditoria.objeto_tipo == "documento",
            Auditoria.accion == "carga",
            Auditoria.despues["accion"].astext == "carga_manual",
            Auditoria.despues["documento_id"].astext == str(doc_id),
            Auditoria.despues["caso_id"].astext.is_(None),
            Auditoria.fecha >= ahora() - ANALISIS_MAX,
        )
        .limit(1)
    ):
        return EN_ANALISIS
    return None


FORMATOS_POR_EXTENSION = {
    "pdf": "PDF", "jpg": "JPG", "jpeg": "JPG", "png": "PNG",
    "tif": "TIFF", "tiff": "TIFF", "docx": "DOCX",
}  # fmt: skip


@router.post("/carga", status_code=202)
async def carga(
    archivo: UploadFile = File(),
    tipo: str = Form(),
    nur: str | None = Form(default=None),
    caso_id: uuid.UUID | None = Form(default=None),
    # The ficha's «Registrar respuesta» then posts /api/respuestas itself: no second reading.
    solo_adjuntar: bool = Form(default=False),
    session: AsyncSession = Depends(get_session),
    user: Usuario = Depends(get_current_user),
):
    if puede(user.rol, "responder_compromisos"):
        # A unit liaison only attaches proof to a case it already sees (filtrar_casos below).
        if not caso_id or tipo not in TIPOS_ENLACE:
            raise HTTPException(
                403, "Solo puede adjuntar respuestas o evidencia a un caso asignado."
            )
    elif not puede(user.rol, "registrar"):
        raise HTTPException(403, "No tiene permiso para esta acción.")
    elif not await _duena(session, user):  # the project rules rule 8
        raise HTTPException(403, "Solo la institución dueña de los casos puede cargar pliegos.")
    if tipo not in (TIPOS_SOBRE_CASO if caso_id else TIPOS_NUEVOS):
        raise HTTPException(422, "Tipo de documento no válido.")
    caso = None
    if caso_id:  # not visible = 404, before anything is stored
        caso = await session.scalar(filtrar_casos(select(Caso), user).where(Caso.id == caso_id))
        if caso is None:
            raise HTTPException(404, "Caso no encontrado.")
        _no_cerrado(caso)  # a closed case is read-only (B2-08), before anything is stored
    nur = (nur or "").strip() or None
    if nur and not NUR.match(nur):
        raise HTTPException(422, "Hoja de ruta no válida: use letras, números, / . _ - (máx. 40).")
    if nur:
        nur = normalizar_codigo_hr(nur)  # v2 codes in CÓDICE's own spelling
    if archivo.size is not None and archivo.size > settings.documento_max_bytes:
        raise HTTPException(413, LIMITE)
    contenido = await archivo.read(settings.documento_max_bytes + 1)
    if not contenido:
        raise HTTPException(422, "El archivo está vacío.")
    existente = caso and await session.scalar(
        select(Documento.id)
        .join(CasoDocumento, Documento.id == CasoDocumento.documento_id)
        .where(
            CasoDocumento.caso_id == caso.id,
            Documento.sha256 == hashlib.sha256(contenido).hexdigest(),
        )
    )
    if caso is None and (ocupado := await _en_curso(session, contenido)):
        raise HTTPException(409, ocupado)
    if existente:  # before anything is written to disk
        if tipo in ("pliego", "acuerdo", "acta") and not await session.scalar(
            select(Propuesta.id)
            .where(
                Propuesta.objeto_tipo.in_(("pliego_caso", "acta_caso")),
                Propuesta.objeto_id == caso.id,
                Propuesta.contenido["documento_id"].astext == str(existente),
                Propuesta.estado.in_(
                    (
                        EstadoPropuesta.pendiente,
                        EstadoPropuesta.requiere_revision,
                        EstadoPropuesta.aprobada,
                        EstadoPropuesta.corregida,
                    )
                ),
            )
            .limit(1)
        ):  # processing failed earlier: retry on the same document
            args = (str(existente), str(user.id), tipo, nur, str(caso.id))
            return {"documento_id": str(existente), **encolar(tasks.carga_manual, *args)}
        raise HTTPException(409, YA_EN_CASO, headers={"X-Documento-Id": str(existente)})
    try:
        # tipo_documento has no "acuerdo": an agreement's scan is stored as "acta".
        guardado = tipo if tipo in ("respuesta", "evidencia", "otro", "pliego") else "acta"
        doc = await guardar_documento(session, contenido, guardado)
    except ArchivoDemasiadoGrande as e:
        raise HTTPException(413, str(e)) from None
    except ValueError as e:
        ext = PurePath(archivo.filename or "").suffix.lstrip(".").lower()
        msg = str(e)
        if ext in FORMATOS_POR_EXTENSION:  # a known extension whose bytes do not match
            msg = f"El archivo no es un {FORMATOS_POR_EXTENSION[ext]} válido o está dañado."
        raise HTTPException(415, msg) from None
    if caso:
        session.add(CasoDocumento(caso_id=caso.id, documento_id=doc.id, origen=Origen.manual))
    if caso and tipo == "respuesta" and not solo_adjuntar:  # read like a CÓDICE reply
        await carga_codice.registrar_respuesta(session, user, caso, None, None, doc.id)
    audit_bulk(
        session, "documento",
        {
            "documento_id": str(doc.id), "tipo": tipo, "nur": nur, "accion": "carga_manual",
            "nombre": (archivo.filename or "")[:120] or None,
            "caso_id": str(caso.id) if caso else None,
        },
    )  # fmt: skip
    try:
        await session.commit()
    except IntegrityError:  # same file uploaded to the case at the same time
        await session.rollback()
        raise HTTPException(409, YA_EN_CASO) from None
    if caso is None or tipo in TIPOS_NUEVOS or tipo == "acta":
        extra = (str(caso.id),) if caso else ()  # old 4-argument calls stay valid
        args = (str(doc.id), str(user.id), tipo, nur, *extra)
        if caso is None:  # Carga (block 1) keeps its own error handling
            tasks.carga_manual.delay(*args)
        else:
            return {"documento_id": str(doc.id), **encolar(tasks.carga_manual, *args)}
    return {"documento_id": str(doc.id)}
