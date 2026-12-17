"""A unit's draft replies to a demand: advice from the Evaluador, never part of the case.
Anything not visible to the caller is a 404, never a 403."""

import logging
import uuid

from fastapi import APIRouter, Depends, File, Form, HTTPException, UploadFile
from fastapi.responses import FileResponse
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.agents.evaluador import tasks
from app.api.deps import filtrar_casos, get_current_user, unidades_bajo
from app.api.documentos import LIMITE, MIME
from app.core.audit import audit_bulk
from app.core.config import settings
from app.core.db import get_session
from app.core.permissions import puede
from app.models import Caso, Demanda, Documento, Usuario
from app.models.base import Rol
from app.models.borrador import BorradorRespuesta, EstadoBorrador
from app.services.almacen import ArchivoDemasiadoGrande, guardar_documento, ruta_absoluta
from app.services.edicion import _no_cerrado
from app.services.estados import DEMANDA_ABIERTA_O_INCUMPLIDA

log = logging.getLogger("sigc.borradores")
router = APIRouter(tags=["borradores"])
NO_ENCONTRADO = "Borrador no encontrado."


async def _unidades(session: AsyncSession, user: Usuario) -> set[uuid.UUID] | None:
    """The liaison's own units (None for analysts/admins, who read every draft of their cases)."""
    if user.rol == Rol.entidad and user.entidad_id:
        return set(await session.scalars(unidades_bajo(user.entidad_id)))
    return None if puede(user.rol, "validar") else set()


async def _demanda(
    session: AsyncSession, demanda_id: uuid.UUID, user: Usuario, propias: set | None
) -> Demanda:
    d = await session.scalar(
        filtrar_casos(select(Demanda).join(Caso, Caso.id == Demanda.caso_id), user).where(
            Demanda.id == demanda_id
        )
    )
    if d is None or (propias is not None and d.entidad_responsable_id not in propias):
        raise HTTPException(404, "Punto no encontrado.")
    return d


def _vista(b: BorradorRespuesta, autor: str | None) -> dict:
    r = b.revision or {}
    return {
        "id": str(b.id),
        "estado": b.estado.value,
        "created_at": b.created_at.isoformat(),
        "revisado_at": b.revisado_at.isoformat() if b.revisado_at else None,
        "autor": autor,
        "comentario": b.comentario,
        "revision": (
            {
                "resultado": r["resultado"],
                "puntos": r.get("puntos", []),
                "falta": r.get("falta", []),
            }
            if r.get("resultado")
            else None
        ),
    }  # fmt: skip


@router.post("/demandas/{demanda_id}/borradores", status_code=202)
async def subir(
    demanda_id: uuid.UUID,
    archivo: UploadFile = File(),
    comentario: str | None = Form(default=None, max_length=2000),
    session: AsyncSession = Depends(get_session),
    user: Usuario = Depends(get_current_user),
):
    if not puede(user.rol, "responder_compromisos"):
        raise HTTPException(403, "No tiene permiso para esta acción.")
    d = await _demanda(session, demanda_id, user, await _unidades(session, user))
    _no_cerrado(await session.get(Caso, d.caso_id))  # a closed case is read-only (B2-08)
    if d.estado not in DEMANDA_ABIERTA_O_INCUMPLIDA:
        raise HTTPException(409, "El punto ya no está abierto.")
    if archivo.size is not None and archivo.size > settings.documento_max_bytes:
        raise HTTPException(413, LIMITE)
    contenido = await archivo.read(settings.documento_max_bytes + 1)
    try:  # no CasoDocumento: the draft file never shows in the case
        doc = await guardar_documento(session, contenido, "borrador")
    except ArchivoDemasiadoGrande as e:
        raise HTTPException(413, str(e)) from None
    except ValueError as e:
        raise HTTPException(415, str(e)) from None
    b = BorradorRespuesta(
        demanda_id=d.id,
        entidad_id=d.entidad_responsable_id,  # the unit a reply of this demand carries
        autor_id=user.id,
        documento_id=doc.id,
        comentario=(comentario or "").strip() or None,
    )
    session.add(b)
    audit_bulk(session, "documento", {"documento_id": str(doc.id), "demanda_id": str(d.id),
                                      "tipo": "borrador", "accion": "borrador"})  # fmt: skip
    await session.commit()
    try:
        tasks.revisar_borrador.delay(str(b.id))  # only after commit: the worker must find the row
    except Exception:  # no broker: don't leave the row in "revisando" forever
        log.warning("borrador: no se pudo encolar", extra={"borrador": str(b.id)})
        b.estado = EstadoBorrador.error
        await session.commit()
    return _vista(b, user.nombre)


@router.get("/demandas/{demanda_id}/borradores")
async def listar(
    demanda_id: uuid.UUID,
    session: AsyncSession = Depends(get_session),
    user: Usuario = Depends(get_current_user),
):
    propias = await _unidades(session, user)
    await _demanda(session, demanda_id, user, propias)
    q = (
        select(BorradorRespuesta, Usuario.nombre)
        .join(Usuario, Usuario.id == BorradorRespuesta.autor_id)
        .where(BorradorRespuesta.demanda_id == demanda_id)
        .order_by(BorradorRespuesta.created_at.desc())
    )
    if propias is not None:
        q = q.where(BorradorRespuesta.entidad_id.in_(propias))
    return [_vista(b, n) for b, n in (await session.execute(q)).all()]


@router.get("/borradores/{borrador_id}/archivo")
async def archivo_de(
    borrador_id: uuid.UUID,
    session: AsyncSession = Depends(get_session),
    user: Usuario = Depends(get_current_user),
):
    propias = await _unidades(session, user)
    b = await session.get(BorradorRespuesta, borrador_id)
    if b is None or (propias is not None and b.entidad_id not in propias):
        raise HTTPException(404, NO_ENCONTRADO)
    try:
        d = await _demanda(session, b.demanda_id, user, None)
    except HTTPException:
        raise HTTPException(404, NO_ENCONTRADO) from None
    ruta = ruta_absoluta(await session.get(Documento, b.documento_id))
    if not ruta.is_file():
        raise HTTPException(404, NO_ENCONTRADO)
    ext = ruta.suffix.lstrip(".")
    caso = await session.get(Caso, d.caso_id)
    # Never the uploaded name: it may carry personal data.
    return FileResponse(ruta, media_type=MIME[ext], filename=f"borrador-{caso.codigo}.{ext}")
