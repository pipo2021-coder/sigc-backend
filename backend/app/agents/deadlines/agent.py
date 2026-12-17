"""Deadlines agent (SPEC §4): daily rules, no LLM. Pending demands and commitments whose date is
near or past get a `por_vencer` or `vencido` alert, once each, for their responsible entity and
the analysts of the case's institution. It never changes the demand or commitment itself."""

import logging
import uuid
from datetime import date

from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.audit import audit_bulk
from app.core.config import settings
from app.core.dates import hoy_la_paz, plazo_efectivo
from app.models import Acuerdo, Alerta, Caso, Compromiso, Demanda, Entidad, Usuario
from app.models.alerta import NivelAlerta, TipoAlerta
from app.models.base import Rol
from app.models.demanda import EstadoCompromiso
from app.services.consultas import caso_no_cerrado_sql
from app.services.estados import DEMANDA_ABIERTA_O_INCUMPLIDA
from app.services.riesgo import guardar_historial, recalcular_riesgo

log = logging.getLogger("sigc.agents.deadlines")
NIVEL = {TipoAlerta.por_vencer: NivelAlerta.advertencia, TipoAlerta.vencido: NivelAlerta.critica}
_DEMANDA_ABIERTA = DEMANDA_ABIERTA_O_INCUMPLIDA
_COMPROMISO_ABIERTO = (
    EstadoCompromiso.pendiente,
    EstadoCompromiso.en_cumplimiento,
    EstadoCompromiso.incumplido,
)


def evaluar(plazo: date | None, hoy: date, dias_aviso: int) -> TipoAlerta | None:
    if plazo is None:
        return None
    if plazo < hoy:
        return TipoAlerta.vencido
    if (plazo - hoy).days <= dias_aviso:
        return TipoAlerta.por_vencer
    return None


async def _destinatarios(
    session: AsyncSession, entidad_id: uuid.UUID | None, institucion_id: uuid.UUID
) -> list[dict]:
    # Both branches are scoped to the case's institution (project rule): Entidad is global.
    rol = Usuario.rol == Rol.analista
    if entidad_id is not None:
        # The responsible unit's liaisons plus its parent's (one level only); a set-membership
        # filter on one query keeps recipients unique.
        padre = select(Entidad.padre_id).where(Entidad.id == entidad_id).scalar_subquery()
        rol |= (Usuario.rol == Rol.entidad) & Usuario.entidad_id.in_([entidad_id, padre])
    usuarios = await session.scalars(
        select(Usuario).where(Usuario.activo, Usuario.institucion_id == institucion_id, rol)
    )
    return [{"usuario_id": str(u.id), "email": u.email, "nombre": u.nombre} for u in usuarios]


async def run(session: AsyncSession, hoy: date | None = None) -> dict[str, int]:
    hoy = hoy or hoy_la_paz()
    demandas = await session.execute(
        select(Demanda, Caso.institucion_propietaria_id)
        .join(Caso, Caso.id == Demanda.caso_id)
        .where(
            Demanda.estado.in_(_DEMANDA_ABIERTA),
            func.coalesce(Demanda.plazo_interno, Demanda.plazo).is_not(None),
            # ruling 1 of 12/11: a closed case's pendings warn nobody; one under watch does
            caso_no_cerrado_sql(),
        )
    )
    compromisos = await session.execute(
        select(Compromiso, Caso.institucion_propietaria_id)
        .join(Acuerdo, Acuerdo.id == Compromiso.acuerdo_id)
        .join(Caso, Caso.id == Acuerdo.caso_id)
        .where(
            Compromiso.estado.in_(_COMPROMISO_ABIERTO),
            func.coalesce(Compromiso.plazo_interno, Compromiso.fecha_limite).is_not(None),
            caso_no_cerrado_sql(),
        )
    )
    pendientes = [("demanda", d, plazo_efectivo(d), i) for d, i in demandas] + [
        ("compromiso", c, plazo_efectivo(c), i) for c, i in compromisos
    ]
    vencen = [
        (objeto_tipo, objeto, tipo, institucion)
        for objeto_tipo, objeto, plazo, institucion in pendientes
        if (tipo := evaluar(plazo, hoy, settings.alertas_dias_aviso)) is not None
    ]
    existentes = set(
        (
            await session.execute(
                select(Alerta.objeto_id, Alerta.tipo).where(
                    Alerta.objeto_id.in_([o.id for _, o, _, _ in vencen])
                )
            )
        ).all()
    )

    conteo: dict[str, int] = {}
    cache: dict[tuple, list[dict]] = {}
    filas = []
    for objeto_tipo, objeto, tipo, institucion in vencen:
        if (objeto.id, tipo) in existentes:
            continue
        clave = (objeto.entidad_responsable_id, institucion)
        if clave not in cache:
            cache[clave] = await _destinatarios(session, *clave)
        filas.append(
            {
                "tipo": tipo,
                "nivel": NIVEL[tipo],
                "objeto_tipo": objeto_tipo,
                "objeto_id": objeto.id,
                "destinatarios": cache[clave],
            }
        )
    if filas:
        # The unique (objeto_id, tipo) index settles two overlapping runs: one alert, one e-mail.
        insertadas = await session.execute(
            insert(Alerta).values(filas).on_conflict_do_nothing().returning(Alerta.tipo)
        )
        for (tipo,) in insertadas:
            conteo[tipo.value] = conteo.get(tipo.value, 0) + 1
        audit_bulk(session, "alerta", {"agente": "deadlines", **conteo})
    await session.commit()
    # Overdue items raise the risk of their cases (it depends on the date, not on an edit); every
    # open case, so cases created before the risk existed get it too (backfill on the first run).
    # One short transaction per case, locked case first, so we never hold many locks at once.
    ids = (await session.scalars(select(Caso.id).where(Caso.estado != "cerrado"))).all()
    for caso_id in ids:
        caso = await session.get(
            Caso, caso_id, with_for_update={"key_share": True}, populate_existing=True
        )
        await recalcular_riesgo(session, caso)
        await session.commit()
    await guardar_historial(session, hoy)
    log.info("deadlines: %s", conteo)
    return conteo
