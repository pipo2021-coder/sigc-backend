"""Organizations (the only kind of actor, (project rule): search and manual creation."""

import uuid

from fastapi import APIRouter, Depends, HTTPException, Query, Response
from pydantic import BaseModel, Field
from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.agents.normalizer.orgs import looks_like_person
from app.agents.normalizer.rules import canon
from app.api.deps import require_permission
from app.core.db import get_session
from app.models import Organizacion, Usuario
from app.models.base import Calidad, Origen
from app.services.carga_simat import buscar_organizacion
from app.services.consultas import literal_like, sin_tildes

router = APIRouter(prefix="/organizaciones", tags=["organizaciones"])


class OrganizacionIn(BaseModel):
    nombre: str = Field(min_length=1, max_length=300)
    sigla: str | None = Field(default=None, max_length=50)
    confirmar_organizacion: bool = False


@router.get("")
async def buscar(
    q: str = Query(default="", max_length=100),
    session: AsyncSession = Depends(get_session),
    _: Usuario = Depends(require_permission("registrar")),
):
    patron = func.unaccent(func.lower(literal_like(q.strip())))
    rows = await session.scalars(
        select(Organizacion)
        .where(
            or_(
                sin_tildes(Organizacion.nombre_normalizado).like(patron, escape="\\"),
                sin_tildes(func.coalesce(Organizacion.sigla, "")).like(patron, escape="\\"),
            )
        )
        .order_by(Organizacion.nombre_normalizado)
        .limit(20)
    )
    return [{"id": str(o.id), "nombre": o.nombre_normalizado, "sigla": o.sigla} for o in rows]


@router.post("", status_code=201)
async def crear(
    body: OrganizacionIn,
    response: Response,
    session: AsyncSession = Depends(get_session),
    _: Usuario = Depends(require_permission("registrar")),
):
    nombre = canon(body.nombre)
    if not nombre:
        raise HTTPException(422, "El nombre no es válido.")
    if looks_like_person(body.nombre) and not body.confirmar_organizacion:
        raise HTTPException(
            422, "Parece el nombre de una persona. Confirme que es una organización."
        )
    existente = await buscar_organizacion(session, nombre)
    if existente:
        response.status_code = 200
        return {"id": str(existente.id)}
    org = Organizacion(
        id=uuid.uuid4(),
        nombre_normalizado=nombre,
        sigla=body.sigla,
        origen=Origen.manual,
        calidad=Calidad.validado,
    )
    session.add(org)
    await session.commit()
    return {"id": str(org.id)}
