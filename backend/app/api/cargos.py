"""Escalation ladder posts (not people). Contacts are returned only to admin and analista."""

import uuid

from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import require_permission
from app.core.db import get_session
from app.models import Cargo, Usuario
from app.schemas.escalamiento import CargoEdit, CargoIn

router = APIRouter(tags=["cargos"])
admin_only = require_permission("administrar")
# GET /cargos: same roles as registrar (admin, analista).
lectores = require_permission("registrar")


def _out(c: Cargo) -> dict:
    return {
        "id": str(c.id),
        "nombre": c.nombre,
        "unidad": c.unidad,
        "nivel": c.nivel.value,
        "superior_id": str(c.superior_id) if c.superior_id else None,
        "whatsapp": c.whatsapp,
        "email": c.email,
        "titular_nombre": c.titular_nombre,
        "celular": c.celular,
        "interno": c.interno,
        "enlace_nombre": c.enlace_nombre,
        "enlace_whatsapp": c.enlace_whatsapp,
        "enlace_email": c.enlace_email,
        "codice_oficina_id": c.codice_oficina_id,
        "codice_v2_oficina_id": c.codice_v2_oficina_id,
        "por_defecto": c.por_defecto,
        "activo": c.activo,
    }


async def _propio(session: AsyncSession, user: Usuario, cargo_id) -> Cargo:
    cargo = await session.scalar(
        select(Cargo).where(Cargo.id == cargo_id, Cargo.institucion_id == user.institucion_id)
    )
    if cargo is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Cargo no encontrado.")
    return cargo


async def _validar_superior(session, user: Usuario, superior_id, cargo: Cargo | None) -> None:
    sup = await _propio(session, user, superior_id)
    vistos = set()
    while sup is not None and sup.id not in vistos:
        if cargo is not None and sup.id == cargo.id:
            raise HTTPException(
                status.HTTP_422_UNPROCESSABLE_ENTITY, "El superior crearía un ciclo."
            )
        vistos.add(sup.id)
        sup = await session.get(Cargo, sup.superior_id) if sup.superior_id else None


@router.get("/cargos")
async def listar(session: AsyncSession = Depends(get_session), user: Usuario = Depends(lectores)):
    filas = await session.scalars(
        select(Cargo).where(Cargo.institucion_id == user.institucion_id).order_by(Cargo.nombre)
    )
    return [_out(c) for c in filas]


@router.post("/cargos", status_code=status.HTTP_201_CREATED)
async def crear(
    data: CargoIn,
    session: AsyncSession = Depends(get_session),
    admin: Usuario = Depends(admin_only),
):
    if data.superior_id:
        await _validar_superior(session, admin, data.superior_id, None)
    cargo = Cargo(
        **data.model_dump(exclude={"superior_id"}),
        superior_id=data.superior_id,
        institucion_id=admin.institucion_id,
    )
    session.add(cargo)
    await _commit(session)
    return _out(cargo)


@router.patch("/cargos/{cargo_id}")
async def editar(
    cargo_id: uuid.UUID,
    data: CargoEdit,
    session: AsyncSession = Depends(get_session),
    admin: Usuario = Depends(admin_only),
):
    cargo = await _propio(session, admin, cargo_id)
    for campo in data.model_fields_set:
        valor = getattr(data, campo)
        if campo == "superior_id":
            if valor:
                await _validar_superior(session, admin, valor, cargo)
        elif valor is None and campo in ("nombre", "nivel", "por_defecto", "activo"):
            continue
        setattr(cargo, campo, valor)
    await _commit(session)
    return _out(cargo)


async def _commit(session: AsyncSession) -> None:
    try:
        await session.commit()
    except IntegrityError:  # uq_cargo_por_defecto
        await session.rollback()
        raise HTTPException(
            status.HTTP_409_CONFLICT, "Ya existe un cargo por defecto en la institución."
        ) from None
