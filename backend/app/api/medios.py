import uuid
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import require_permission
from app.core.audit import audit_bulk
from app.core.db import get_session
from app.integrations.medios.ingestar import ingestar
from app.integrations.medios.lector import crear_cliente
from app.integrations.medios.listado import normalizar_url
from app.models import Usuario
from app.models.medios import EstadoNoticia, FuenteMedio, Noticia
from app.services import medios as servicio
from app.services.carga_simat import institucion_simat
from app.workers import medios_tasks

router = APIRouter(prefix="/medios", tags=["medios"])
_admin = require_permission("administrar")
_validar = require_permission("validar")


async def solo_admin(
    session: AsyncSession = Depends(get_session), admin: Usuario = Depends(_admin)
) -> Usuario:
    # The sources feed the ministry's monitor (rule 8): another institution's admin sees nothing.
    if admin.institucion_id is None or admin.institucion_id != await institucion_simat(session):
        raise HTTPException(404, "No encontrado.")
    return admin


class FuenteIn(BaseModel):
    activa: bool


def _fuente(f: FuenteMedio) -> dict:
    return {
        "id": str(f.id), "nombre": f.nombre, "url_base": f.url_base,
        "estrategia": f.estrategia, "departamento": f.departamento,
        "activa": f.activa, "ultimo_error": f.ultimo_error,
        # B3-53: the reason in plain words; the raw text stays for whoever fixes it
        "motivo_llano": servicio.motivo_llano(f.ultimo_error),
        "error_desde": f.error_desde and f.error_desde.isoformat(),
        "fallos_seguidos": f.fallos_seguidos,
        "ultima_lectura": f.ultima_lectura and f.ultima_lectura.isoformat(),
        "notas_ultima_lectura": f.notas_ultima_lectura,
    }  # fmt: skip


@router.get("/fuentes")
async def listar_fuentes(
    session: AsyncSession = Depends(get_session), _: Usuario = Depends(solo_admin)
):
    filas = await session.scalars(select(FuenteMedio).order_by(FuenteMedio.nombre))
    return [_fuente(f) for f in filas]


@router.patch("/fuentes/{fuente_id}")
async def cambiar_fuente(
    fuente_id: uuid.UUID,
    data: FuenteIn,
    session: AsyncSession = Depends(get_session),
    _: Usuario = Depends(solo_admin),
):
    f = await session.get(FuenteMedio, fuente_id)
    if f is None:
        raise HTTPException(404, "Fuente no encontrada.")
    f.activa = data.activa  # the ORM flush hook audits it (rule 5)
    await session.commit()
    return _fuente(f)


def _institucion(user: Usuario):
    if user.institucion_id is None:
        raise HTTPException(404, "No encontrado.")
    return user.institucion_id


async def del_ministerio(
    session: AsyncSession = Depends(get_session), user: Usuario = Depends(_validar)
) -> Usuario:
    # B3-51 (rule 8): the notes are the ministry's monitor, read and paid from its budget;
    # `noticia` has no owner column, so the door is the owner institution, as for the sources.
    if user.institucion_id is None or user.institucion_id != await institucion_simat(session):
        raise HTTPException(404, "No encontrado.")
    return user


@router.get("/detecciones")
async def detecciones(
    estado: Literal["por_revisar", "aprobada", "rechazada", "todas"] = "por_revisar",
    competencia: Literal["ministerio", "otro", "todas"] = "todas",
    dias: int = Query(30, ge=1, le=365),
    limit: int = Query(50, ge=1, le=200),
    offset: int = Query(0, ge=0),
    session: AsyncSession = Depends(get_session),
    user: Usuario = Depends(_validar),
):
    return await servicio.listar_detecciones(
        session, _institucion(user), estado, competencia, dias, limit, offset
    )


@router.get("/noticias")
async def noticias(
    q: str | None = None,
    estado: EstadoNoticia | None = None,
    dias: int = Query(7, ge=1, le=365),
    limit: int = Query(50, ge=1, le=200),
    offset: int = Query(0, ge=0),
    session: AsyncSession = Depends(get_session),
    _: Usuario = Depends(del_ministerio),
):
    return await servicio.listar_noticias(session, q, estado, dias, limit, offset)


@router.post("/noticias/{noticia_id}/reprocesar", status_code=202)
async def reprocesar(
    noticia_id: uuid.UUID,
    session: AsyncSession = Depends(get_session),
    _: Usuario = Depends(del_ministerio),
):
    try:
        async with crear_cliente() as client:  # a note stored without text is fetched again
            if not await servicio.reprocesar_noticia(session, noticia_id, client):
                raise HTTPException(404, "Nota no encontrada.")
    except servicio.AplicarError as e:
        raise HTTPException(e.status, e.detail) from e
    medios_tasks.detectar.delay()
    return {"estado": "nueva"}


class IngestarIn(BaseModel):
    urls: list[str] = Field(min_length=1, max_length=5)


@router.post("/ingestar", status_code=202)
async def ingestar_urls(
    data: IngestarIn,
    session: AsyncSession = Depends(get_session),
    _: Usuario = Depends(del_ministerio),
):
    fallos: dict[str, str] = {}
    async with crear_cliente() as client:
        ids = await ingestar(session, client, data.urls, fallos)
    canonicas = {u: normalizar_url(u) for u in data.urls}  # B3-50: as they are stored
    guardadas = set(
        await session.scalars(select(Noticia.url).where(Noticia.url.in_(canonicas.values())))
    )
    audit_bulk(session, "noticia", {"urls": data.urls, "ids": [str(i) for i in ids]}, "ingestar")
    await session.commit()
    if ids:
        medios_tasks.detectar.delay()
    return {
        "nuevas": len(ids),
        # a link of an outlet outside the catalog, or one whose first read failed
        "omitidas": [u for u in data.urls if canonicas[u] not in guardadas],
        # every page that could not be read, with the reason in plain words (as Reprocesar's 502)
        "fallidas": [
            {"url": u, "motivo": servicio.motivo_llano(fallos[canonicas[u]])}
            for u in data.urls
            if canonicas[u] in fallos
        ],
    }
