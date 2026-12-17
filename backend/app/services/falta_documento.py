"""Asks for the scan of detector proposals parked as `falta_documento` (spec A.3).

One `Alerta` per waiting proposal (key: objeto_id + tipo). Each business day it is re-armed
(`enviada_at` and the per-recipient `enviado` flags reset) so the mail goes out again; from the
3rd business day after the first request it is `critica` and also reaches the institution's admins.
"""

import uuid

from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.dates import LA_PAZ, hoy_la_paz
from app.models import Alerta, Propuesta, Usuario
from app.models.alerta import NivelAlerta, TipoAlerta
from app.models.base import Rol
from app.models.propuesta import EstadoPropuesta
from app.services.asignacion import feriados, sumar_dias_habiles
from app.services.carga_simat import institucion_simat

DIAS_CRITICA = 3


async def _destinatarios(session: AsyncSession, institucion, critica: bool) -> list[dict]:
    roles = [Rol.analista, *([Rol.admin] if critica else [])]
    usuarios = await session.scalars(
        select(Usuario).where(
            Usuario.activo, Usuario.rol.in_(roles), Usuario.institucion_id == institucion
        )
    )
    return [{"usuario_id": str(u.id), "email": u.email, "nombre": u.nombre} for u in usuarios]


async def pedir(session: AsyncSession, propuesta: Propuesta) -> bool:
    """The proposal was just parked: ask for its scan today, so the days to `critica` count from
    the parking day (the caller commits). False when already asked or no SIMAT owner is set."""
    institucion = await institucion_simat(session)
    ya = await session.scalar(
        select(Alerta.id).where(
            Alerta.objeto_id == propuesta.id, Alerta.tipo == TipoAlerta.falta_documento
        )
    )
    if institucion is None or ya is not None:
        return False
    session.add(
        Alerta(
            tipo=TipoAlerta.falta_documento,
            objeto_tipo="propuesta",
            objeto_id=propuesta.id,
            nivel=NivelAlerta.advertencia,
            destinatarios=await _destinatarios(session, institucion, False),
        )
    )
    return True


async def recordar(session: AsyncSession) -> dict:
    hoy = hoy_la_paz()
    institucion = await institucion_simat(session)
    if institucion is None or hoy.weekday() >= 5 or hoy in feriados():
        return {"creadas": 0, "recordadas": 0, "criticas": 0}
    esperando = await session.scalars(
        select(Propuesta).where(
            Propuesta.estado == EstadoPropuesta.requiere_revision,
            Propuesta.contenido["falta_documento"].astext == "true",
        )
    )
    n = {"creadas": 0, "recordadas": 0, "criticas": 0}
    for p in esperando:
        alerta = await session.scalar(
            select(Alerta).where(
                Alerta.objeto_id == p.id, Alerta.tipo == TipoAlerta.falta_documento
            )
        )
        if alerta is None:  # parked before the request was made on parking
            n["creadas"] += await pedir(session, p)
            continue
        if alerta.enviada_at is None or alerta.enviada_at.astimezone(LA_PAZ).date() >= hoy:
            continue  # still waiting to go out, or already reminded today
        n["recordadas"] += 1
        desde = alerta.created_at.astimezone(LA_PAZ).date()
        critica = hoy >= sumar_dias_habiles(desde, DIAS_CRITICA, feriados())
        alerta.nivel = NivelAlerta.critica if critica else NivelAlerta.advertencia
        alerta.destinatarios = await _destinatarios(session, institucion, critica)
        alerta.enviada_at = None  # re-armed: the mailer sends it again
        n["criticas"] += critica
    await session.commit()
    return n


async def cerrar(session: AsyncSession, propuesta_id: uuid.UUID) -> None:
    """The document arrived: drop the request (the caller commits)."""
    await session.execute(
        delete(Alerta).where(
            Alerta.objeto_id == propuesta_id, Alerta.tipo == TipoAlerta.falta_documento
        )
    )
