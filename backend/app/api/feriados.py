"""Holiday catalog (B3-08): everyone reads it, the admin keeps it. A holiday is not a working
day for deadlines, the escalation ladder and its avisos."""

from datetime import date

from fastapi import APIRouter, Depends, HTTPException, Response, status
from pydantic import BaseModel, Field
from sqlalchemy import extract, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_current_user, require_permission
from app.core.db import get_session
from app.models import Feriado, Usuario
from app.services import calendario

router = APIRouter(tags=["feriados"])
admin_only = require_permission("administrar")


class FeriadoIn(BaseModel):
    fecha: date
    nombre: str = Field(min_length=2, max_length=120)


def _out(f: Feriado) -> dict:
    return {"fecha": f.fecha.isoformat(), "nombre": f.nombre}


@router.get("/feriados")
async def listar(
    anio: int | None = None,
    session: AsyncSession = Depends(get_session),
    _: Usuario = Depends(get_current_user),
):
    stmt = select(Feriado).order_by(Feriado.fecha)
    if anio is not None:
        stmt = stmt.where(extract("year", Feriado.fecha) == anio)
    return [_out(f) for f in await session.scalars(stmt)]


@router.post("/feriados", status_code=status.HTTP_201_CREATED)
async def crear(
    data: FeriadoIn,
    session: AsyncSession = Depends(get_session),
    _: Usuario = Depends(admin_only),
):
    if await session.scalar(select(Feriado.id).where(Feriado.fecha == data.fecha)):
        raise HTTPException(409, "Esa fecha ya está en el catálogo de feriados.")
    f = Feriado(fecha=data.fecha, nombre=data.nombre.strip())
    session.add(f)  # audited by the ORM hook (rule 5)
    await session.commit()
    calendario.olvidar()
    return _out(f)


@router.delete("/feriados/{fecha}", status_code=status.HTTP_204_NO_CONTENT)
async def quitar(
    fecha: date,
    session: AsyncSession = Depends(get_session),
    _: Usuario = Depends(admin_only),
):
    f = await session.scalar(select(Feriado).where(Feriado.fecha == fecha))
    if f is None:
        raise HTTPException(404, "Esa fecha no está en el catálogo de feriados.")
    await session.delete(f)
    await session.commit()
    calendario.olvidar()
    return Response(status_code=status.HTTP_204_NO_CONTENT)
