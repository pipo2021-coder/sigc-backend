"""Registers a conflict by hand, without a document: case, first event and demandante actor."""

import uuid

from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import Caso, CasoActor, Municipio, Organizacion, Usuario
from app.models.base import Alcance, Calidad, Origen
from app.models.caso import CASO_CODIGO_SEQ, RolActor, TipoOrigen
from app.schemas.seguimiento import EventoIn
from app.services import riesgo_cola
from app.services.consultas import validar_catalogo
from app.services.edicion import CATALOGOS
from app.services.riesgo import recalcular_riesgo
from app.services.seguimiento import registrar_evento


async def crear_conflicto(
    session: AsyncSession, user: Usuario, datos: dict, evento: EventoIn
) -> Caso:
    """Validates everything before the first write; the caller commits (one transaction)."""
    if user.institucion_id is None:
        raise HTTPException(403, "Su usuario no tiene institución asignada.")
    ine = datos["municipio_ine"]
    if await session.get(Municipio, ine) is None:
        raise HTTPException(422, "Municipio no encontrado en el catálogo INE.")
    for campo, (nombre, col) in CATALOGOS.items():
        valor = datos["sector" if campo == "sector_id" else campo]
        if valor is not None:
            await validar_catalogo(session, nombre, col, valor)
    org_id = datos["organizacion_id"]
    if org_id is not None and await session.get(Organizacion, org_id) is None:
        raise HTTPException(422, "Organización no encontrada.")

    numero = await session.scalar(select(CASO_CODIGO_SEQ.next_value()))
    caso = Caso(
        id=uuid.uuid4(),
        codigo=f"SIGC-{datos['fecha_inicio'].year}-{numero:05d}",
        tipo_origen=TipoOrigen.conflicto,
        titulo=datos["titulo"],
        descripcion=datos["descripcion"],
        estado="conflicto",
        fase=datos["fase"],
        tendencia=datos["tendencia"],
        sector_id=datos["sector"],
        municipio_ine=ine,
        alcance=Alcance.municipal,
        fecha_inicio=datos["fecha_inicio"],
        institucion_propietaria_id=user.institucion_id,
        origen=Origen.manual,
        calidad=Calidad.validado,
    )
    session.add(caso)
    await session.flush()
    if org_id is not None:
        session.add(CasoActor(caso_id=caso.id, organizacion_id=org_id, rol=RolActor.demandante))
    # Already in conflicto, so an escalating event type leaves the state alone.
    await registrar_evento(session, user, caso, evento)
    await recalcular_riesgo(session, caso)
    riesgo_cola.marcar(session, caso.id)
    return caso
