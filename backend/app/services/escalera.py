import uuid

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import Cargo, Compromiso, Demanda, Entidad
from app.models.cargo import TOPE, NivelCargo


async def _propio(session: AsyncSession, cargo_id, institucion_id) -> bool:
    """A start cargo set on a demand or entity counts only inside the case's institution."""
    return cargo_id is not None and institucion_id == await session.scalar(
        select(Cargo.institucion_id).where(Cargo.id == cargo_id)
    )


async def _inicio(session: AsyncSession, objeto: Demanda | Compromiso, institucion_id: uuid.UUID):
    """Start cargo id of the ladder, or None. First match wins."""
    demanda = objeto
    if isinstance(objeto, Compromiso):
        # an acta's commitment carries the unit the acta names (its own cargo)
        if await _propio(session, objeto.cargo_competente_id, institucion_id):
            return objeto.cargo_competente_id
        demanda = await session.get(Demanda, objeto.demanda_id) if objeto.demanda_id else None
    if demanda is not None:
        if demanda.fuera_de_competencia:
            return None
        if await _propio(session, demanda.cargo_competente_id, institucion_id):
            return demanda.cargo_competente_id
    if objeto.entidad_responsable_id:
        entidad = await session.get(Entidad, objeto.entidad_responsable_id)
        if (
            entidad
            and entidad.bajo_tuicion
            and await _propio(session, entidad.cargo_tutor_id, institucion_id)
        ):
            return entidad.cargo_tutor_id
    return await session.scalar(
        select(Cargo.id).where(Cargo.institucion_id == institucion_id, Cargo.por_defecto)
    )


async def encargados(
    session: AsyncSession,
    objeto: Demanda | Compromiso,
    institucion_id: uuid.UUID,
    memo: dict | None = None,
) -> list[Cargo]:
    """Who is in charge of a point: its ladder from the first aviso up to the viceministerio
    (Jefatura de Gabinete only when the ladder starts there)."""
    cadena: list[Cargo] = []
    for cargo in await escalera(session, objeto, institucion_id, memo):
        if cadena and cargo.nivel in TOPE:
            break
        cadena.append(cargo)
        if cargo.nivel in (NivelCargo.viceministerio, *TOPE):
            break
    return cadena


async def escalera(
    session: AsyncSession,
    objeto: Demanda | Compromiso,
    institucion_id: uuid.UUID,
    memo: dict | None = None,
) -> list[Cargo]:
    """Active cargos to notify, rung by rung, up to the top (Jefatura de Gabinete). Raises
    ValueError on a cycle. `memo` (optional, caller-owned) shares ladders by start cargo across
    a batch read."""
    actual = inicio = await _inicio(session, objeto, institucion_id)
    if memo is not None and actual in memo:
        return memo[actual]
    vistos: set[uuid.UUID] = set()
    cargos: list[Cargo] = []
    while actual is not None:
        if actual in vistos:
            raise ValueError("Ciclo en la jerarquía de cargos")
        vistos.add(actual)
        cargo = await session.get(Cargo, actual)
        if cargo is None:
            break
        if cargo.activo:
            cargos.append(cargo)
            if cargo.nivel in TOPE:
                break
        actual = cargo.superior_id
    if memo is not None:
        memo[inicio] = cargos
    return cargos
