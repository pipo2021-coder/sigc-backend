"""Reactivating a case in standby (vigilancia): an analyst decides it, never an agent (rule 1).

The items the analyst marks as not fulfilled reopen and go back to their unit with a notice; the
reactivation stays as a follow-up with `reactiva = true` (it counts as reincidence in the risk)."""

import logging
import uuid
from dataclasses import dataclass
from typing import Literal

from fastapi import HTTPException
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import filtrar_casos
from app.core import dates
from app.core.audit import audit_bulk
from app.core.dates import hoy_la_paz
from app.models import (
    Acuerdo,
    Alerta,
    Caso,
    Compromiso,
    Demanda,
    Evento,
    MotivoIncumplimiento,
    Seguimiento,
    TipoEvento,
    Usuario,
)
from app.models.alerta import NivelAlerta, TipoAlerta
from app.models.base import Calidad, Origen, Rol
from app.models.demanda import EstadoCompromiso, EstadoDemanda
from app.models.escalamiento import MotivoEscalamiento
from app.services import cumplimiento, escalamiento, riesgo_cola
from app.services.asignacion import plazo_sugerido
from app.services.estados import cambiar_estado
from app.services.riesgo import nivel_agente, recalcular_riesgo, riesgo_vigente

# Alerts of the previous cycle; the deadlines agent re-emits them for the new internal deadline.
_VIEJAS = (
    TipoAlerta.por_vencer,
    TipoAlerta.vencido,
    TipoAlerta.respondido,
    TipoAlerta.observado,
    TipoAlerta.incumplido,
)


log = logging.getLogger(__name__)


@dataclass
class Disparador:
    tipo: Literal["seguimiento", "evento", "pliego"]
    seguimiento_id: uuid.UUID | None = None
    evento_id: uuid.UUID | None = None
    documento_id: uuid.UUID | None = None
    referencia: str | None = None


async def _item(session: AsyncSession, caso: Caso, inc: dict):
    """The locked item, if it belongs to the case and is closed; 422 otherwise."""
    iid = uuid.UUID(str(inc["id"]))
    if inc["tipo"] == "demanda":
        item = await session.get(Demanda, iid, with_for_update={"key_share": True})
        del_caso, cerrado = item is not None and item.caso_id == caso.id, EstadoDemanda.cumplida
    else:
        item = await session.get(Compromiso, iid, with_for_update={"key_share": True})
        del_caso = item is not None and caso.id == await session.scalar(
            select(Acuerdo.caso_id).where(Acuerdo.id == item.acuerdo_id)
        )
        cerrado = EstadoCompromiso.cumplido
    if not del_caso:
        raise HTTPException(422, "El ítem no es de este caso.")
    if item.estado != cerrado:
        raise HTTPException(422, "Solo un ítem cumplido se puede marcar como no cumplido.")
    return item


async def _alertar_incumplido(session, caso: Caso, tipo: str, item, motivo: str) -> None:
    """`incumplido` alert for the active liaisons of the item's unit (case's institution)."""
    if item.entidad_responsable_id is None:
        return
    enlaces = await session.scalars(
        select(Usuario).where(
            Usuario.activo,
            Usuario.rol == Rol.entidad,
            Usuario.entidad_id == item.entidad_responsable_id,
            Usuario.institucion_id == caso.institucion_propietaria_id,
        )
    )
    session.add(
        Alerta(
            tipo=TipoAlerta.incumplido,
            nivel=NivelAlerta.advertencia,
            objeto_tipo=tipo,
            objeto_id=item.id,
            destinatarios=[
                {
                    "usuario_id": str(u.id), "email": u.email, "nombre": u.nombre,
                    "motivo": motivo, "unidad_id": str(item.entidad_responsable_id),
                }
                for u in enlaces
            ],
        )
    )  # fmt: skip


async def _escalar_incumplido(session, caso: Caso, k: Compromiso, ahora) -> None:
    """The failure is on record: escalate now, not after the new deadline, and from the rung
    the commitment's ladder had reached: a still-open one closes silently and passes its
    position on; the one closed when the case went under watch gives its rung (B3-14).
    A failure here must never undo the analyst's reactivation (savepoint)."""
    try:
        async with session.begin_nested():
            previa = await escalamiento.previa_del_punto(session, k)
            nueva = await escalamiento.abrir(
                session, caso_id=caso.id, objeto_tipo="compromiso", objeto_id=k.id,
                motivo=MotivoEscalamiento.compromiso_incumplido, ahora=ahora, heredar=previa,
            )  # fmt: skip
            if previa is not None and previa.resuelto_at is None and nueva is not None:
                await escalamiento.resolver(session, previa, ahora, avisar=False)
    except Exception:
        log.exception("escalamiento por compromiso incumplido falló (compromiso %s)", k.id)


async def reactivar(
    session: AsyncSession,
    user: Usuario,
    caso_id,
    disparador: Disparador,
    incumplidos: list[dict],
    demandas_nuevas: int = 0,
) -> Caso:
    """Validate everything first (all or nothing), then reopen. The caller commits."""
    # Lock order caso -> item; the visibility check is the caso query.
    caso = await session.scalar(
        filtrar_casos(select(Caso).where(Caso.id == caso_id), user)
        .with_for_update(of=Caso, key_share=True)
        .execution_options(populate_existing=True)
    )
    if caso is None:
        raise HTTPException(404, "Caso no encontrado.")
    if caso.estado != "vigilancia":
        raise HTTPException(409, "Solo un caso en vigilancia se puede reactivar.")
    seguimiento = evento = None
    if disparador.tipo == "seguimiento":
        seguimiento = await session.get(Seguimiento, disparador.seguimiento_id)
        if seguimiento is None or seguimiento.caso_id != caso.id:
            raise HTTPException(422, "El seguimiento no es de este caso.")
        if seguimiento.reactiva:
            raise HTTPException(422, "Este seguimiento ya reactivó el caso.")
        evento_id = seguimiento.evento_id
    else:
        evento_id = disparador.evento_id
    if evento_id is not None:
        evento = await session.get(Evento, evento_id)
        if evento is None or evento.caso_id != caso.id:
            raise HTTPException(422, "El evento no es de este caso.")
        if await session.scalar(
            select(Seguimiento.id).where(
                Seguimiento.caso_id == caso.id, Seguimiento.reactiva,
                Seguimiento.evento_id == evento_id,
            ).limit(1)
        ):  # fmt: skip
            raise HTTPException(422, "Este evento ya reactivó el caso.")
    if not incumplidos and not demandas_nuevas:
        raise HTTPException(422, "Marque al menos un ítem no cumplido.")
    claves = [(i["tipo"], str(i["id"])) for i in incumplidos]
    if len(set(claves)) != len(claves):
        raise HTTPException(422, "Un ítem está marcado dos veces.")
    items = []
    for inc in incumplidos:
        if await session.get(MotivoIncumplimiento, inc["motivo"]) is None:
            raise HTTPException(422, "Motivo de incumplimiento no válido.")
        items.append((inc["tipo"], await _item(session, caso, inc), inc["motivo"]))

    cascada = []  # (demand, its reopened fulfilment commitment)
    for tipo, item, motivo in items:
        if tipo == "demanda":
            item.estado, item.fecha_atencion = EstadoDemanda.incumplida, None
        else:
            item.estado = EstadoCompromiso.incumplido  # evidencia_documento_id stays: history
            demanda = await cumplimiento._demanda_de(session, item)
            if demanda is not None and demanda.estado == EstadoDemanda.cumplida:
                demanda.estado, demanda.fecha_atencion = EstadoDemanda.incumplida, None
                cascada.append((demanda, item))
        audit_bulk(
            session, tipo,
            {"objeto_id": str(item.id), "caso_id": str(caso.id), "motivo": motivo,
             "disparador": disparador.tipo,
             "documento_id": str(disparador.documento_id) if disparador.documento_id else None},
            accion="incumplir",
        )  # fmt: skip

    if seguimiento is not None:
        seguimiento.reactiva = True
    else:
        if evento is not None:
            causa = (await session.get(TipoEvento, evento.tipo_evento_id)).nombre
        else:
            causa = "pliego nuevo"
        situacion = f"Reactivado por {causa}" + (
            f": {disparador.referencia}" if disparador.referencia else "."
        )
        session.add(
            Seguimiento(
                caso_id=caso.id, fecha=hoy_la_paz(), situacion=situacion, reactiva=True,
                evento_id=evento.id if evento else None, autor_id=user.id,
                origen=Origen.manual, calidad=Calidad.validado,
            )
        )  # fmt: skip
    enfrentamiento = evento is not None and evento.tipo_evento_id == "enfrentamiento"
    cambiar_estado(caso, "conflicto" if enfrentamiento else "en_atencion")
    await session.flush()
    await recalcular_riesgo(session, caso)
    riesgo_cola.marcar(session, caso.id)

    # Reopened items: a new R5 window (only new replies count) and a deadline from today.
    ahora, hoy = dates.ahora(), hoy_la_paz()
    for tipo, item, motivo in items:
        externo = item.plazo if tipo == "demanda" else item.fecha_limite
        if externo is not None and externo < hoy:
            externo = None  # a past external deadline would leave one business day
        item.asignado_at = ahora
        item.plazo_interno = plazo_sugerido(
            riesgo_vigente(caso), externo, hoy, nivel=nivel_agente(caso)
        )[0]
        await session.execute(
            delete(Alerta).where(Alerta.objeto_id == item.id, Alerta.tipo.in_(_VIEJAS))
        )
        await _alertar_incumplido(session, caso, tipo, item, motivo)
        if tipo == "compromiso":
            await _escalar_incumplido(session, caso, item, ahora)
    # The demand follows its commitment's window and deadline; the alert is on the commitment.
    for demanda, k in cascada:
        demanda.asignado_at, demanda.plazo_interno = ahora, k.plazo_interno
        await session.execute(
            delete(Alerta).where(Alerta.objeto_id == demanda.id, Alerta.tipo.in_(_VIEJAS))
        )
    await session.flush()
    await recalcular_riesgo(session, caso)  # the reopened items no longer count as overdue
    return caso
