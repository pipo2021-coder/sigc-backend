"""Escalation engine (spec §2): opens, climbs one rung every ESCALAMIENTO_DIAS_HABILES working
days, attends and resolves. The top is the Jefatura de Gabinete: the ministro is never notified.

One ladder per point (Álvaro, 11/11/2026): a reply that does not satisfy never cuts it, the point
stays on its rung and «Resuelto» goes out only when a reply satisfies. Deadline-driven steps
(open, climb, remind) happen on business days in office hours (`calendario`); a pressure event
moves the ladder whenever it happens.

Deterministic rules, no LLM. Avisos are only written here (pending); a separate task sends them.
Lock order is always caso -> escalamiento, as in the rest of the services."""

import logging
import uuid
from datetime import date, datetime, timedelta
from types import SimpleNamespace

from fastapi import HTTPException
from sqlalchemy import and_, exists, func, or_, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.agents.deadlines.agent import _DEMANDA_ABIERTA, _destinatarios
from app.api.deps import filtrar_casos
from app.core import dates
from app.core.audit import _jsonable
from app.core.config import settings
from app.core.context import user_id_var
from app.core.dates import LA_PAZ, plazo_efectivo
from app.models import (
    Acuerdo,
    Alerta,
    Auditoria,
    Aviso,
    Cargo,
    Caso,
    Compromiso,
    Demanda,
    Entidad,
    Escalamiento,
    Evento,
    Propuesta,
    Respuesta,
    Usuario,
)
from app.models.alerta import NivelAlerta, TipoAlerta
from app.models.base import Rol
from app.models.cargo import TOPE, NivelCargo
from app.models.demanda import EstadoCompromiso, EstadoDemanda
from app.models.escalamiento import EstadoAviso, MotivoEscalamiento
from app.models.propuesta import EstadoPropuesta
from app.schemas.seguimiento import SeguimientoIn
from app.services import avisos, calendario, riesgo_cola
from app.services.asignacion import feriados, restar_dias_habiles, sumar_dias_habiles
from app.services.escalera import escalera
from app.services.estados import ESCALABLE_DESDE
from app.services.respuestas import _validas, recalcular_estado
from app.services.seguimiento import registrar_seguimiento

log = logging.getLogger("sigc.services.escalamiento")
CONFIRMACION = timedelta(hours=24)  # the entity's window to confirm a commitment
# Reaching one of these by climbing is a conflict (Álvaro 2026-10-29: "al llegar a viceministerio").
CONFLICTO = (NivelCargo.viceministerio, *TOPE)


def _vence(ultimo_aviso: datetime) -> datetime:
    """When a rung's interval ends: N working days (weekends and holidays skipped) after its
    aviso, same time of day. An aviso composed outside office hours could not leave before the
    office opened, so the interval starts there: the end always falls in office hours and is
    the day the file shows as «sube el»."""
    desde = ultimo_aviso.astimezone(LA_PAZ)
    desde = calendario.proxima_apertura(desde) or desde
    dia = sumar_dias_habiles(desde.date(), settings.escalamiento_dias_habiles, feriados())
    return desde.replace(year=dia.year, month=dia.month, day=dia.day)


def _vencido(ultimo_aviso: datetime, ahora: datetime) -> bool:
    return ahora >= _vence(ultimo_aviso)


# A follow-up recorded from the aviso link is an internal action of the ministry.
FUENTE_ATENCION = "unidad"
_REVISABLES = (EstadoPropuesta.pendiente, EstadoPropuesta.requiere_revision)
# An `incumplido` commitment is already a failure on record: nothing left to confirm.
_SIN_CONFIRMAR = (EstadoCompromiso.pendiente, EstadoCompromiso.en_cumplimiento)
_CASO_INACTIVO = ("cerrado", "vigilancia")
_INCOMPLETA = ("parcial", "no_satisface")


def _hoy(ahora: datetime):
    return ahora.astimezone(LA_PAZ).date()


async def _item(session: AsyncSession, objeto_tipo: str, objeto_id):
    """The demand or commitment behind an escalation (a respuesta points to one); None for an
    event."""
    return await avisos._objeto(
        session, SimpleNamespace(objeto_tipo=objeto_tipo, objeto_id=objeto_id)
    )


def _del_punto(item):
    """SQL condition: the escalations about this point, whatever their reason — its own and
    those opened for a reply to it."""
    col = Respuesta.demanda_id if isinstance(item, Demanda) else Respuesta.compromiso_id
    return or_(
        Escalamiento.objeto_id == item.id,
        Escalamiento.objeto_id.in_(select(Respuesta.id).where(col == item.id)),
    )


async def previa_del_punto(session: AsyncSession, item) -> Escalamiento | None:
    """The point's open ladder, else its last closed one: where a new reason for the same point
    goes on from (`heredar`)."""
    return await session.scalar(
        select(Escalamiento)
        .where(_del_punto(item))
        .order_by(
            Escalamiento.resuelto_at.is_(None).desc(),
            Escalamiento.resuelto_at.desc(),
            Escalamiento.iniciado_at.desc(),
        )
        .limit(1)
    )


def _anterior_al_arranque(item) -> bool:
    """A point due (or, with no deadline, created) before ESCALAMIENTO_DESDE never escalates,
    not even for a new incomplete reply (Álvaro, 11/11/2026)."""
    base = plazo_efectivo(item) or item.created_at.astimezone(LA_PAZ).date()
    return base < settings.escalamiento_desde


async def _escalera(
    session: AsyncSession, objeto_tipo: str, objeto_id, caso_id, memo: dict | None = None
) -> list[Cargo]:
    inst = await session.scalar(select(Caso.institucion_propietaria_id).where(Caso.id == caso_id))
    item = await _item(session, objeto_tipo, objeto_id)
    # An event has no item: an empty transient demand makes the ladder start at the default cargo.
    return await escalera(session, item or Demanda(fuera_de_competencia=False), inst, memo)


async def _entidad_primero(
    session: AsyncSession, objeto_tipo: str, objeto_id, caso_id
) -> tuple[Entidad | None, list[Usuario]]:
    """A demand of an entity under tuición with active liaisons in the case's institution: the
    entity and those liaisons. Commitments already asked the entity to confirm: none for them."""
    item = await _item(session, objeto_tipo, objeto_id)
    if not isinstance(item, Demanda) or not item.entidad_responsable_id:
        return None, []
    entidad = await session.get(Entidad, item.entidad_responsable_id)
    if entidad is None or not entidad.bajo_tuicion:
        return None, []
    inst = await session.scalar(select(Caso.institucion_propietaria_id).where(Caso.id == caso_id))
    enlaces = await session.scalars(
        select(Usuario)
        .where(
            Usuario.activo,
            Usuario.rol == Rol.entidad,
            Usuario.entidad_id == entidad.id,
            Usuario.institucion_id == inst,  # rule 8: Entidad is global
        )
        .order_by(Usuario.id)
    )
    return entidad, list(enlaces)


async def proximo(session: AsyncSession, esc: Escalamiento) -> tuple[date | None, str | None]:
    """When the open escalation climbs and to which cargo (same ladder and interval as `subir`);
    (None, None) at the top of the ladder."""
    dia, cargo = await proximo_cargo(session, esc)
    return dia, cargo and cargo.nombre


async def proximo_cargo(
    session: AsyncSession, esc: Escalamiento, memo: dict | None = None
) -> tuple[date | None, Cargo | None]:
    cargos = await _escalera(session, esc.objeto_tipo, esc.objeto_id, esc.caso_id, memo)
    avisados = set(esc.avisados or [])
    tope = max((i for i, c in enumerate(cargos) if str(c.id) in avisados), default=-1)
    if tope + 1 >= len(cargos):
        return None, None
    return _vence(esc.ultimo_aviso_at or esc.iniciado_at).date(), cargos[tope + 1]


async def _cargos(session: AsyncSession, ids: list[str]) -> list[Cargo]:
    cargos = [await session.get(Cargo, uuid.UUID(str(i))) for i in ids if i]
    return [c for c in cargos if c is not None and c.activo]


async def abrir(
    session: AsyncSession,
    *,
    caso_id,
    objeto_tipo: str,
    objeto_id,
    motivo: MotivoEscalamiento,
    ahora: datetime,
    heredar: Escalamiento | None = None,
) -> Escalamiento | None:
    """Open at rung 0 and notify it. None when the point already has an open ladder (one per
    point, whatever the reason), there is no ladder, or escalation is still off (no
    ESCALAMIENTO_DESDE): events and evaluations call this directly.
    `heredar`: a previous escalation of the same point whose position (rung, top, avisados) the
    new one takes over instead of restarting; its current cargo is notified once. An open one
    hands over as it stands (the caller closes it); a closed one gives the rung, and the
    interval starts again now."""
    if settings.escalamiento_desde is None:
        return None
    item = await _item(session, objeto_tipo, objeto_id)
    if item is not None:
        if motivo == MotivoEscalamiento.respuesta_incompleta and _anterior_al_arranque(item):
            return None
        if await session.scalar(
            select(Escalamiento.id)
            .where(
                _del_punto(item),
                Escalamiento.resuelto_at.is_(None),
                Escalamiento.id != (heredar.id if heredar is not None else None),
            )
            .limit(1)
        ):
            return None
    cargos = await _escalera(session, objeto_tipo, objeto_id, caso_id)
    if not cargos:
        return None
    entidad, enlaces = await _entidad_primero(session, objeto_tipo, objeto_id, caso_id)
    # The entity's liaisons are rung 0; its tutor (cargos[0]) is the first climb.
    primero = None if enlaces else cargos[0]
    valores = {
        "caso_id": caso_id,
        "objeto_tipo": objeto_tipo,
        "objeto_id": objeto_id,
        "motivo": motivo,
        "escalon": 0,
        "cargo_id": primero and primero.id,
        "entidad_id": entidad.id if enlaces else None,
        "iniciado_at": ahora,
        "ultimo_aviso_at": ahora,
        "avisados": [str(primero.id)] if primero else [],
    }
    if heredar is not None:
        ultimo = (
            await session.get(Cargo, uuid.UUID(heredar.avisados[-1])) if heredar.avisados else None
        )
        vivo = heredar.resuelto_at is None
        # A closed ladder passes its rung on only while its last cargo still stands on this one
        # (the point may have been reassigned since).
        if not vivo and (
            ultimo is None or not ultimo.activo or ultimo.id not in {c.id for c in cargos}
        ):
            heredar = None
    if heredar is not None:
        valores.update(
            escalon=heredar.escalon, cargo_id=heredar.cargo_id, entidad_id=heredar.entidad_id,
            avisados=list(heredar.avisados or []),
            tope_desde=heredar.tope_desde if vivo else (heredar.tope_desde and ahora),
            ultimo_aviso_at=(heredar.ultimo_aviso_at or ahora) if vivo else ahora,
            ultimo_recordatorio_at=heredar.ultimo_recordatorio_at if vivo else None,
        )  # fmt: skip
        enlaces = [] if heredar.avisados else enlaces
        primero = ultimo
    # The partial unique index settles two overlapping runs: the loser inserts nothing.
    esc_id = await session.scalar(
        insert(Escalamiento)
        .values(**valores)
        .on_conflict_do_nothing(
            index_elements=["objeto_id", "motivo"],
            index_where=Escalamiento.resuelto_at.is_(None),
        )
        .returning(Escalamiento.id)
    )
    if esc_id is None:
        return None
    # A Core INSERT skips the ORM audit hook (rule 5).
    session.add(
        Auditoria(
            usuario_id=user_id_var.get(),
            accion="crear",
            objeto_tipo="escalamiento",
            objeto_id=str(esc_id),
            despues={k: _jsonable(v) for k, v in valores.items()},
        )
    )
    esc = await session.get(Escalamiento, esc_id)
    if primero is None:
        for u in enlaces:
            await avisos.componer_aviso_enlace(session, esc, u, _hoy(ahora))
        riesgo_cola.marcar(session, caso_id)
        log.info("escalamiento %s abierto (%s) en entidad %s", esc_id, motivo.value, entidad.id)
        return esc
    evento = await session.get(Evento, objeto_id) if objeto_tipo == "evento" else None
    await avisos.componer_aviso(
        session, esc, primero, "escalamiento", evento, hoy=_hoy(ahora), llegada=True
    )
    # The default start (Jefatura de Gabinete) routes the item: no conflict yet (see subir).
    if primero.nivel in TOPE and not primero.por_defecto:
        await marcar_conflicto(session, esc, motivo.value)
    riesgo_cola.marcar(session, caso_id)
    log.info("escalamiento %s abierto (%s) en %s", esc_id, motivo.value, primero.id)
    return esc


async def subir(
    session: AsyncSession,
    esc: Escalamiento,
    ahora: datetime,
    motivo_texto: str,
    evento: Evento | None = None,
) -> None:
    """One rung up and notify it. Reaching a TOPE cargo is pressure, not ownership: the point stays
    with the last responsible cargo and `tope_desde` marks the arrival. A default-start
    escalation only gets its conflict mark here, after one interval with nobody acting. A closed
    case never climbs."""
    if await session.scalar(select(Caso.estado).where(Caso.id == esc.caso_id)) == "cerrado":
        return
    if esc.tope_desde is not None:
        return  # already at the top: the daily reminder takes over
    cargos = await _escalera(session, esc.objeto_tipo, esc.objeto_id, esc.caso_id)
    # After the highest cargo already notified: a cargo deactivated meanwhile is skipped.
    avisados = set(esc.avisados or [])
    tope = max((i for i, c in enumerate(cargos) if str(c.id) in avisados), default=-1)
    if tope + 1 >= len(cargos):
        arriba = cargos[tope] if tope >= 0 else None
        # One interval at the default start with nobody acting: now it is a conflict, once.
        if arriba and arriba.nivel in TOPE and arriba.por_defecto:
            if not await session.scalar(
                select(
                    exists().where(
                        Alerta.objeto_id == esc.caso_id,
                        Alerta.tipo == TipoAlerta.alerta_conflicto,
                    )
                )
            ):
                await marcar_conflicto(session, esc, motivo_texto)
        return
    siguiente = cargos[tope + 1]
    # A ladder that already stands on a TOPE cargo (default start) keeps climbing as before.
    if siguiente.nivel in TOPE and not (tope >= 0 and cargos[tope].nivel in TOPE):
        esc.tope_desde = ahora
    else:
        esc.escalon += 1
        esc.cargo_id = siguiente.id
    esc.avisados = [*(esc.avisados or []), str(siguiente.id)]
    esc.ultimo_aviso_at = ahora
    riesgo_cola.marcar_reclasificacion(session, esc.caso_id)
    riesgo_cola.marcar(session, esc.caso_id)
    await avisos.componer_aviso(
        session, esc, siguiente, "escalamiento", evento, hoy=_hoy(ahora), llegada=True
    )
    if esc.tope_desde == ahora:
        log.info("escalamiento %s llega al tope (%s): %s", esc.id, siguiente.id, motivo_texto)
    else:
        log.info("escalamiento %s sube a escalon %s: %s", esc.id, esc.escalon, motivo_texto)
    if siguiente.nivel in CONFLICTO:
        await marcar_conflicto(session, esc, motivo_texto)


async def abrir_incompleta(
    session: AsyncSession, caso_id, respuesta_id, ahora: datetime
) -> Escalamiento | None:
    """A reply judged incomplete never cuts the point's ladder nor opens a second one: an open
    ladder goes on where it stands. With none open, the new one takes up the rung of the
    point's last ladder (a verdict corrected after «Resuelto»), else rung 0."""
    item = await _item(session, "respuesta", respuesta_id)
    previa = await previa_del_punto(session, item) if item is not None else None
    if previa is not None and previa.resuelto_at is None:
        return None
    return await abrir(
        session, caso_id=caso_id, objeto_tipo="respuesta", objeto_id=respuesta_id,
        motivo=MotivoEscalamiento.respuesta_incompleta, ahora=ahora, heredar=previa,
    )  # fmt: skip


async def marcar_conflicto(session: AsyncSession, esc: Escalamiento, motivo_texto: str) -> None:
    """The ladder reached a viceministerio or the top: one critical alert per case and a
    proposal to move the case to `escalado`. The analyst applies it (rule 1); nothing here touches
    the case."""
    inst = await session.scalar(
        select(Caso.institucion_propietaria_id).where(Caso.id == esc.caso_id)
    )
    await session.execute(
        insert(Alerta)
        .values(
            tipo=TipoAlerta.alerta_conflicto,
            nivel=NivelAlerta.critica,
            objeto_tipo="caso",
            objeto_id=esc.caso_id,
            destinatarios=await _destinatarios(session, None, inst),
        )
        .on_conflict_do_nothing(index_elements=["objeto_id", "tipo"])
    )
    riesgo_cola.marcar_envio(session, "alertas")  # a conflict leaves on commit, not at the tick
    pendiente = await session.scalar(
        select(
            exists().where(
                Propuesta.objeto_tipo == "escalado_caso",
                Propuesta.objeto_id == esc.caso_id,
                Propuesta.estado.in_(_REVISABLES),
            )
        )
    )
    estado = await session.scalar(select(Caso.estado).where(Caso.id == esc.caso_id))
    # The cargo reached is the last one notified (at the top it is not `cargo_id`).
    cargo = await session.scalar(
        select(Cargo.nombre).where(Cargo.id == uuid.UUID(esc.avisados[-1]))
    )
    if not pendiente and estado in ESCALABLE_DESDE:
        p = Propuesta(
            agente="escalamiento",
            objeto_tipo="escalado_caso",
            objeto_id=esc.caso_id,
            contenido={"estado": "escalado", "escalamiento_id": str(esc.id)},
            confianza=1.0,
            justificacion=(
                f"El escalamiento llegó al nivel de conflicto ({cargo}) ({motivo_texto})."
            ),
        )
        session.add(p)
        await session.flush()
        # Applied by the system (aprobacion_automatica); the analyst reverts it from Validación.
        from app.services import aprobacion_automatica  # noqa: PLC0415  (import cycle)

        await aprobacion_automatica.intentar(session, p)


async def en_conflicto(session: AsyncSession, caso_ids: list) -> dict:
    """Cases whose conflict alert is alive, with the cargo of their furthest open escalation."""
    if not caso_ids:
        return {}
    vivos = set(
        await session.scalars(
            select(Alerta.objeto_id).where(
                Alerta.objeto_id.in_(caso_ids), Alerta.tipo == TipoAlerta.alerta_conflicto
            )
        )
    )
    cargos: dict = {}
    filas = await session.execute(
        select(Escalamiento.caso_id, Cargo.nombre, Escalamiento.tope_desde, Escalamiento.avisados)
        # Outer: an entity's point at the top has no responsible cargo (B3-05).
        .outerjoin(Cargo, Cargo.id == Escalamiento.cargo_id)
        .where(Escalamiento.caso_id.in_(vivos), Escalamiento.resuelto_at.is_(None))
        # Those at the top come last: arrival does not raise `escalon`.
        .order_by(
            Escalamiento.tope_desde.isnot(None),
            Escalamiento.escalon,
            Escalamiento.iniciado_at.desc(),
        )
    )
    filas = filas.all()
    topes = {uuid.UUID(av[-1]) for _, _, desde, av in filas if desde and av}
    nombres_tope = dict(
        (await session.execute(select(Cargo.id, Cargo.nombre).where(Cargo.id.in_(topes)))).all()
        if topes
        else []
    )
    for caso_id, nombre, desde, av in filas:
        # The last one wins; at the top the cargo reached is the last notified, not `cargo_id`.
        cargos[caso_id] = nombres_tope.get(uuid.UUID(av[-1]), nombre) if desde and av else nombre
    return {i: {"cargo": cargos.get(i)} for i in vivos}


async def subir_evento(session: AsyncSession, caso_id, evento_id, ahora: datetime) -> None:
    """A pressure event raises the case's most advanced open escalation one rung, or opens one.
    Not for a case closed or under watch: there, reactivation decides (nothing stays escalated
    under watch)."""
    caso = await session.get(
        Caso, caso_id, with_for_update={"key_share": True}, populate_existing=True
    )
    if caso is None or caso.estado in _CASO_INACTIVO:
        return
    esc = await session.scalar(
        select(Escalamiento)
        .where(Escalamiento.caso_id == caso_id, Escalamiento.resuelto_at.is_(None))
        # Most advanced: at the top first (arrival does not raise `escalon`), then by rung.
        .order_by(
            Escalamiento.tope_desde.isnot(None).desc(),
            Escalamiento.escalon.desc(),
            Escalamiento.iniciado_at,
        )
        .limit(1)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    evento = await session.get(Evento, evento_id)
    if evento is None:
        log.warning("escalamiento: evento %s no existe", evento_id)
        return
    if esc is None:
        await abrir(
            session,
            caso_id=caso_id,
            objeto_tipo="evento",
            objeto_id=evento_id,
            motivo=MotivoEscalamiento.evento_medios,
            ahora=ahora,
        )
        return
    antes = (esc.escalon, esc.tope_desde)
    await subir(session, esc, ahora, f"evento {evento.tipo_evento_id}", evento)
    # No rung was notified when nothing moved (top of the ladder) or on arrival at the TOPE
    # cargo (`subir` told it): the responsible cargo must still learn of the event, and the
    # TOPE cargo too when it was already there.
    avisar = []
    if (esc.escalon, esc.tope_desde) == antes or (antes[1] is None and esc.tope_desde is not None):
        avisar.append(esc.cargo_id)
    if antes[1] is not None:
        avisar.append(uuid.UUID(esc.avisados[-1]))
    for cargo_id in filter(None, avisar):
        cargo = await session.get(Cargo, cargo_id)
        await avisos.componer_aviso(session, esc, cargo, "escalamiento", evento, hoy=_hoy(ahora))


async def _abierto_visible(session: AsyncSession, esc_id, usuario: Usuario):
    """Case (rule 8 scoping) then the escalation, both locked; 404 if unseen, 409 if resolved."""
    caso_id = await session.scalar(select(Escalamiento.caso_id).where(Escalamiento.id == esc_id))
    caso = await session.scalar(
        filtrar_casos(select(Caso).where(Caso.id == caso_id), usuario).with_for_update(
            of=Caso, key_share=True
        )
    )
    if caso is None:
        raise HTTPException(404, "Escalamiento no encontrado.")
    esc = await session.get(Escalamiento, esc_id, with_for_update=True, populate_existing=True)
    if esc.resuelto_at is not None:
        raise HTTPException(409, "El escalamiento ya está resuelto.")
    return caso, esc


async def atender(session: AsyncSession, esc_id, usuario: Usuario, situacion: str) -> Escalamiento:
    """A follow-up from the aviso link marks as attended every unattended escalation of the case
    sitting at the same cargo (the climb and the reminders go on); the other notified cargos learn
    of it once."""
    caso, esc = await _abierto_visible(session, esc_id, usuario)
    ahora = dates.ahora().astimezone(LA_PAZ)
    await registrar_seguimiento(
        session,
        usuario,
        caso,
        SeguimientoIn(fecha=_hoy(ahora), situacion=situacion, fuente_tipo=FUENTE_ATENCION),
    )
    if esc.atendido_at is None:  # only the first action notifies, later ones are follow-ups
        mismas = [esc]
        if esc.cargo_id:
            mismas += await session.scalars(
                select(Escalamiento)
                .where(
                    Escalamiento.caso_id == esc.caso_id,
                    Escalamiento.id != esc.id,
                    Escalamiento.cargo_id == esc.cargo_id,
                    Escalamiento.resuelto_at.is_(None),
                    Escalamiento.atendido_at.is_(None),
                )
                .order_by(Escalamiento.id)
                .with_for_update()
                .execution_options(populate_existing=True)
            )
        otros: list[str] = []
        for e in mismas:
            e.atendido_at, e.atendido_por = ahora, usuario.id
            otros += [i for i in e.avisados or [] if i != str(esc.cargo_id) and i not in otros]
        for cargo in await _cargos(session, otros):
            await avisos.componer_aviso(session, esc, cargo, "atendido", hoy=_hoy(ahora))
    await session.flush()
    return esc


async def resolver(
    session: AsyncSession, esc: Escalamiento, ahora: datetime, avisar: bool = True
) -> None:
    esc.resuelto_at = ahora
    if avisar:
        for cargo in await _cargos(session, esc.avisados or []):
            await avisos.componer_aviso(session, esc, cargo, "cierre", hoy=_hoy(ahora))
    # The conflict alert lives while some open escalation of the case has reached that height.
    ministros = {
        str(i) for i in await session.scalars(select(Cargo.id).where(Cargo.nivel.in_(CONFLICTO)))
    }
    otros = await session.scalars(
        select(Escalamiento.avisados).where(
            Escalamiento.caso_id == esc.caso_id,
            Escalamiento.id != esc.id,
            Escalamiento.resuelto_at.is_(None),
        )
    )
    if not any(ministros.intersection(a or []) for a in otros):
        # ORM delete (not Core): the audit row keeps the snapshot a revert restores.
        for alerta in await session.scalars(
            select(Alerta).where(
                Alerta.objeto_id == esc.caso_id, Alerta.tipo == TipoAlerta.alerta_conflicto
            )
        ):
            await session.delete(alerta)
    # The last one resolved takes an escalated case back to what its answers give.
    await session.flush()
    await recalcular_estado(session, esc.caso_id)


async def resolver_evento(session: AsyncSession, esc_id, usuario: Usuario) -> Escalamiento:
    """An analyst closes a media-event escalation (no rule ends it by itself)."""
    _, esc = await _abierto_visible(session, esc_id, usuario)
    if esc.objeto_tipo != "evento":
        raise HTTPException(422, "Solo los escalamientos por evento se resuelven a mano.")
    await resolver(session, esc, dates.ahora().astimezone(LA_PAZ))
    await session.flush()
    return esc


async def cerrar_incompleta(session: AsyncSession, respuesta_id, caso_id, ahora: datetime) -> None:
    """The proposal about a response was rejected: its open `respuesta_incompleta` closes,
    unless an analyst already judged the response incomplete."""
    await session.get(Caso, caso_id, with_for_update={"key_share": True}, populate_existing=True)
    evaluacion = await session.scalar(
        select(Respuesta.evaluacion).where(Respuesta.id == respuesta_id)
    )
    if (evaluacion or {}).get("usuario_id") and evaluacion.get("resultado") in _INCOMPLETA:
        return
    esc = await session.scalar(
        select(Escalamiento)
        .where(
            Escalamiento.objeto_id == respuesta_id,
            Escalamiento.motivo == MotivoEscalamiento.respuesta_incompleta,
            Escalamiento.resuelto_at.is_(None),
        )
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if esc is None:
        return
    r = await session.get(Respuesta, respuesta_id)
    if r is None:  # the reply itself was removed (its HDR unlinked): nothing left to keep it
        await resolver(session, esc, ahora)
        return
    # One ladder per point: another reply still judged incomplete keeps it open.
    col, iid = (
        (Respuesta.demanda_id, r.demanda_id) if r.demanda_id else
        (Respuesta.compromiso_id, r.compromiso_id)
    )  # fmt: skip
    if not await session.scalar(
        select(
            exists().where(
                col == iid,
                Respuesta.id != respuesta_id,
                Respuesta.evaluacion["resultado"].astext.in_(_INCOMPLETA),
            )
        )
    ):
        await resolver(session, esc, ahora)


async def cerrar_fuera_de_competencia(
    session: AsyncSession, demanda_id, caso_id, ahora: datetime
) -> None:
    """A demand judged another ministry's never escalates: its open escalations close silently."""
    await session.get(Caso, caso_id, with_for_update={"key_share": True}, populate_existing=True)
    respuestas = select(Respuesta.id).where(Respuesta.demanda_id == demanda_id)
    abiertas = await session.scalars(
        select(Escalamiento)
        .where(
            Escalamiento.resuelto_at.is_(None),
            Escalamiento.objeto_tipo != "evento",
            or_(Escalamiento.objeto_id == demanda_id, Escalamiento.objeto_id.in_(respuestas)),
        )
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    for esc in abiertas.all():
        # An earlier resolve may have closed it already (vigilancia resolves the rest).
        if esc.resuelto_at is None:
            await resolver(session, esc, ahora, avisar=False)


async def _respondida(session: AsyncSession, item, satisface: bool = False) -> bool:
    col = Respuesta.demanda_id if isinstance(item, Demanda) else Respuesta.compromiso_id
    cond = _validas(col, item.id, item.entidad_responsable_id, item.asignado_at)
    if satisface:
        cond.append(Respuesta.evaluacion["resultado"].astext == "satisface")
    return bool(await session.scalar(select(exists().where(*cond))))


async def _fin(session: AsyncSession, esc: Escalamiento, hoy) -> bool | None:
    """None while the condition holds; otherwise whether closing it notifies (spec §2, §7)."""
    if esc.objeto_tipo == "evento":
        return None  # an analyst closes it
    item = await _item(session, esc.objeto_tipo, esc.objeto_id)
    if item is None:
        return False  # the item is gone: closes silently
    if isinstance(item, Demanda):
        if item.estado == EstadoDemanda.rechazada or item.fuera_de_competencia:
            return False
        if item.estado in (EstadoDemanda.atendida, EstadoDemanda.cumplida):
            return True
    elif item.estado == EstadoCompromiso.cumplido:
        return True
    elif esc.motivo == MotivoEscalamiento.compromiso_sin_confirmar and (
        item.estado == EstadoCompromiso.incumplido
        or (item.fecha_limite is not None and item.fecha_limite > hoy)
    ):
        return True  # failed on record, or the deadline was moved ahead
    if esc.motivo == MotivoEscalamiento.plazo_vencido:
        plazo = plazo_efectivo(item)
        if plazo is not None and plazo >= hoy:
            return True  # the deadline was moved ahead
    # One ladder per point: of two (left by the old rule, or by two openings that overlapped)
    # the less advanced closes silently.
    if await _hay_otra_mas_avanzada(session, esc, item):
        return False
    if esc.objeto_tipo == "respuesta":
        evaluacion = await session.scalar(
            select(Respuesta.evaluacion).where(Respuesta.id == esc.objeto_id)
        )
        # Opened while its verdict still waited (before B2-04) and still without one: a pending
        # verdict is no reason to escalate. But a point already overdue keeps its ladder: it has
        # no reply that satisfies, and nothing else would open one for it (rule 1).
        plazo = plazo_efectivo(item)
        if not (evaluacion or {}).get("resultado") and (plazo is None or plazo >= hoy):
            return False
    # Only a reply that satisfies ends the ladder; one that does not, or not judged yet, leaves
    # the point on its rung (Álvaro, 11/11/2026).
    if esc.motivo == MotivoEscalamiento.respuesta_incompleta or esc.objeto_tipo == "demanda":
        return True if await _respondida(session, item, satisface=True) else None
    return None


def _avance(tope_desde, escalon, iniciado_at, esc_id) -> tuple:
    """Sort key: at the top first, then the higher rung, the older one, and the id as tiebreak."""
    return (tope_desde is not None, escalon, -iniciado_at.timestamp(), str(esc_id))


async def _hay_otra_mas_avanzada(session: AsyncSession, esc: Escalamiento, item) -> bool:
    otras = await session.execute(
        select(
            Escalamiento.tope_desde, Escalamiento.escalon, Escalamiento.iniciado_at, Escalamiento.id
        ).where(_del_punto(item), Escalamiento.resuelto_at.is_(None), Escalamiento.id != esc.id)
    )
    propio = _avance(esc.tope_desde, esc.escalon, esc.iniciado_at, esc.id)
    return any(_avance(*o) > propio for o in otras)


async def _esperar_aviso(session: AsyncSession, esc: Escalamiento) -> bool:
    """B3-03: the rung the ladder stands on has not been told yet — every channel in service
    failed at least once and the sender is still retrying. The climb waits for it, but only
    while the retries last (`avisos_max_intentos`, about 20 hours): once they are given up the
    ladder climbs, the next cargo reads that this one could not be reached, and the admin's
    alert comes back every day (`_reavisar_fallidos`). No arrival aviso at all (a cargo with no
    channel, B3-04; ladders older than the flag) or one not attempted yet does not hold it."""
    cargo_id = uuid.UUID(esc.avisados[-1]) if esc.avisados else None  # None: entity liaisons
    propios = await avisos.llegada_de(session, esc.id, cargo_id)
    return (
        bool(propios)
        and all(a.intentos for a in propios)
        and not any(a.estado == EstadoAviso.enviado for a in propios)
        and any(a.estado == EstadoAviso.pendiente for a in propios)
    )


async def _reavisar_fallidos(session: AsyncSession, hoy: date) -> None:
    """While a ladder stands on a rung whose arrival aviso failed for good, the admin's «aviso
    fallido» alert shows as unread again once a day, until the contact is fixed or the ladder
    moves on."""
    filas = await session.execute(
        select(Aviso.id, Aviso.cargo_id, Escalamiento.avisados)
        .join(Escalamiento, Escalamiento.id == Aviso.escalamiento_id)
        .where(Aviso.llegada, Aviso.estado == EstadoAviso.error, Escalamiento.resuelto_at.is_(None))
    )
    ids = [
        aviso_id
        for aviso_id, cargo_id, avisados in filas
        if (str(cargo_id) == avisados[-1] if avisados else cargo_id is None)
    ]
    if not ids:
        return
    alertas = await session.scalars(
        select(Alerta)
        .where(
            Alerta.tipo == TipoAlerta.escalamiento,
            Alerta.objeto_id.in_(ids),
            Alerta.leida_at.is_not(None),
        )
        .with_for_update(skip_locked=True)
    )
    for alerta in alertas:
        if _hoy(alerta.leida_at) < hoy:
            alerta.leida_at, alerta.leida_por = None, []


async def _bloquear(session: AsyncSession, esc_id, caso_id) -> Escalamiento | None:
    """Case first, then the open escalation; a row another run holds is skipped (SKIP LOCKED)."""
    await session.get(Caso, caso_id, with_for_update={"key_share": True}, populate_existing=True)
    return await session.scalar(
        select(Escalamiento)
        .where(Escalamiento.id == esc_id, Escalamiento.resuelto_at.is_(None))
        .with_for_update(skip_locked=True)
        .execution_options(populate_existing=True)
    )


def _sin_abrir(col, motivo: MotivoEscalamiento):
    return ~exists().where(
        Escalamiento.objeto_id == col,
        Escalamiento.motivo == motivo,
        Escalamiento.resuelto_at.is_(None),
    )


async def _aislado(session: AsyncSession, conteo: dict, que: str, oid, paso) -> None:
    """One object, one transaction: a failing object is rolled back and retried next hour,
    it never stops the rest of the run."""
    try:
        await paso
        await session.commit()
    except Exception:
        await session.rollback()
        conteo["errores"] += 1
        log.exception("escalamiento: fallo en %s %s", que, oid)


async def _abrir_nuevos(session: AsyncSession, conteo: dict, ahora: datetime, hoy, desde) -> None:
    """Steps (a), (b0), (b): open what is due. Cases closed or under watch never open, nor do
    deadlines before the go-live date (`ESCALAMIENTO_DESDE`)."""

    async def _abrir(caso_id, objeto_tipo, objeto_id, motivo):
        esc = await abrir(
            session,
            caso_id=caso_id,
            objeto_tipo=objeto_tipo,
            objeto_id=objeto_id,
            motivo=motivo,
            ahora=ahora,
        )
        conteo["abiertos"] += esc is not None

    # (a) overdue open demands with no valid response.
    vencidas = await session.scalars(
        select(Demanda.id)
        .join(Caso, Caso.id == Demanda.caso_id)
        .where(
            Caso.estado.notin_(_CASO_INACTIVO),
            Demanda.estado.in_(_DEMANDA_ABIERTA),
            Demanda.fuera_de_competencia.is_(False),
            func.coalesce(Demanda.plazo_interno, Demanda.plazo) < hoy,
            func.coalesce(Demanda.plazo_interno, Demanda.plazo) >= desde,
            _sin_abrir(Demanda.id, MotivoEscalamiento.plazo_vencido),
        )
    )

    async def _vencida(demanda_id):
        d = await session.get(Demanda, demanda_id)
        if not await _respondida(session, d):
            await _abrir(d.caso_id, "demanda", d.id, MotivoEscalamiento.plazo_vencido)

    for demanda_id in vencidas.all():
        await _aislado(session, conteo, "demanda", demanda_id, _vencida(demanda_id))

    # (b0) on the deadline day, ask the responsible entity's users to confirm (once).
    hoy_k = await session.execute(
        select(Compromiso.id)
        .join(Acuerdo, Acuerdo.id == Compromiso.acuerdo_id)
        .join(Caso, Caso.id == Acuerdo.caso_id)
        .where(
            Caso.estado.notin_(_CASO_INACTIVO),
            Compromiso.estado.in_(_SIN_CONFIRMAR),
            # The first working day on or after the deadline (one that falls on a weekend or a
            # holiday is asked for when the office opens again).
            Compromiso.fecha_limite <= hoy,
            Compromiso.fecha_limite > restar_dias_habiles(hoy, 1, feriados()),
            Compromiso.confirmacion_pedida_at.is_(None),
            Compromiso.entidad_responsable_id.is_not(None),
        )
    )

    async def _pedir(compromiso_id):
        k = await session.scalar(
            select(Compromiso)
            .where(Compromiso.id == compromiso_id, Compromiso.confirmacion_pedida_at.is_(None))
            .with_for_update(skip_locked=True)
            .execution_options(populate_existing=True)
        )
        if k is None:
            return
        inst = await session.scalar(
            select(Caso.institucion_propietaria_id)
            .join(Acuerdo, Acuerdo.caso_id == Caso.id)
            .where(Acuerdo.id == k.acuerdo_id)
        )
        usuarios = await session.scalars(
            select(Usuario).where(
                Usuario.activo,
                Usuario.rol == Rol.entidad,
                Usuario.entidad_id == k.entidad_responsable_id,
                Usuario.institucion_id == inst,  # rule 8: Entidad is global
            )
        )
        enviados = [
            a for u in usuarios for a in await avisos.componer_confirmacion(session, k, u, hoy)
        ]
        if enviados:  # no reachable user: the date-based rule in (b) still applies
            k.confirmacion_pedida_at = ahora

    for compromiso_id in hoy_k.scalars().all():
        await _aislado(session, conteo, "compromiso", compromiso_id, _pedir(compromiso_id))

    # (b) open commitments unconfirmed 24 h after the request, or (never requested) 24 h after
    # the end of their fecha_limite day (La Paz).
    sin_confirmar = await session.execute(
        select(Compromiso.id, Acuerdo.caso_id)
        .join(Acuerdo, Acuerdo.id == Compromiso.acuerdo_id)
        .join(Caso, Caso.id == Acuerdo.caso_id)
        .where(
            Caso.estado.notin_(_CASO_INACTIVO),
            Compromiso.estado.in_(_SIN_CONFIRMAR),
            func.coalesce(Compromiso.plazo_interno, Compromiso.fecha_limite) >= desde,
            or_(
                and_(
                    Compromiso.confirmacion_pedida_at.is_not(None),
                    Compromiso.confirmacion_pedida_at + CONFIRMACION <= ahora,
                    # a deadline moved ahead after the request waits for its new day
                    Compromiso.fecha_limite < hoy,
                ),
                and_(
                    Compromiso.confirmacion_pedida_at.is_(None),
                    Compromiso.fecha_limite < _hoy(ahora - CONFIRMACION),
                ),
            ),
            _sin_abrir(Compromiso.id, MotivoEscalamiento.compromiso_sin_confirmar),
        )
    )
    for compromiso_id, caso_id in sin_confirmar.all():
        await _aislado(
            session,
            conteo,
            "compromiso",
            compromiso_id,
            _abrir(
                caso_id, "compromiso", compromiso_id, MotivoEscalamiento.compromiso_sin_confirmar
            ),
        )


def _toca(esc, hoy: date) -> bool:
    """Due today: at the top (or last reminded) on a day before `hoy`."""
    ultimo = esc.ultimo_recordatorio_at or esc.tope_desde
    return _hoy(ultimo) < hoy


async def _recordar_caso(session: AsyncSession, caso_id, ahora: datetime, hoy: date) -> bool:
    """Locks the case's escalations at the top and sends one aviso to the TOPE cargo plus one per
    responsible cargo (to its liaison). A point that arrived today is listed but never triggers."""
    caso = await session.get(
        Caso, caso_id, with_for_update={"key_share": True}, populate_existing=True
    )
    if caso is None or caso.estado in _CASO_INACTIVO:
        return False
    # No SKIP LOCKED: the whole case is reminded or none of it. Waiting for a row another
    # transaction holds also shows us its fresh `ultimo_recordatorio_at` (and drops it if resolved).
    filas = await session.scalars(
        select(Escalamiento)
        .where(
            Escalamiento.caso_id == caso_id,
            Escalamiento.tope_desde.is_not(None),
            Escalamiento.resuelto_at.is_(None),
            Escalamiento.objeto_tipo != "evento",
            Escalamiento.motivo != MotivoEscalamiento.evento_medios,
        )
        .order_by(Escalamiento.id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    lista = list(filas)
    # Re-check after locking: an overlapping run may have just reminded.
    if not any(_toca(e, hoy) for e in lista):
        return False
    lista.sort(key=lambda e: (e.tope_desde, e.iniciado_at))
    if tope := await _cargos(session, [lista[0].avisados[-1]]):
        await avisos.componer_aviso(
            session, lista[0], tope[0], "recordatorio", hoy=hoy, otros=lista[1:]
        )
    por_cargo: dict = {}
    for e in lista:
        if e.cargo_id:  # an entity's point that reached the top straight from its liaisons has none
            por_cargo.setdefault(e.cargo_id, []).append(e)
    for cargo_id, propias in por_cargo.items():
        if cargo := (await _cargos(session, [str(cargo_id)])):
            await avisos.componer_aviso(
                session,
                propias[0],
                cargo[0],
                "recordatorio",
                hoy=hoy,
                otros=propias[1:],
                al_enlace=True,
            )
    for e in lista:
        e.ultimo_recordatorio_at = ahora
    return True


async def recordar_tope(
    session: AsyncSession, ahora: datetime, hoy: date, conteo: dict | None = None
) -> int:
    """Step (e): once per business day, from the configured hour, remind Gabinete and the
    responsible cargo of every case with a point still at the top. Returns the cases reminded."""
    conteo = conteo if conteo is not None else {"errores": 0}
    if ahora.astimezone(LA_PAZ).hour < settings.escalamiento_recordatorio_hora:
        return 0
    if not calendario.en_horario(ahora):
        return 0
    if sumar_dias_habiles(hoy - timedelta(days=1), 1, feriados()) != hoy:
        return 0
    filas = await session.execute(
        select(Escalamiento)
        .join(Caso, Caso.id == Escalamiento.caso_id)
        .where(
            Escalamiento.tope_desde.is_not(None),
            Escalamiento.resuelto_at.is_(None),
            Escalamiento.objeto_tipo != "evento",
            Escalamiento.motivo != MotivoEscalamiento.evento_medios,
            Caso.estado.not_in(_CASO_INACTIVO),
        )
    )
    casos = {e.caso_id for e in filas.scalars() if _toca(e, hoy)}
    recordados = 0
    for caso_id in casos:
        antes = conteo["errores"]
        hecho = []

        async def _paso(caso_id=caso_id, hecho=hecho):
            if await _recordar_caso(session, caso_id, ahora, hoy):
                hecho.append(caso_id)

        await _aislado(session, conteo, "recordatorio", caso_id, _paso())
        recordados += bool(hecho) and conteo["errores"] == antes
    return recordados


async def run(session: AsyncSession, ahora: datetime | None = None) -> dict[str, int]:
    """One hourly pass, audited as the system user (rule 5)."""
    from app.services.aprobacion_automatica import usuario_sistema  # noqa: PLC0415  (cycle)

    token = user_id_var.set((await usuario_sistema(session)).id)
    try:
        return await _run(session, ahora)
    finally:
        user_id_var.reset(token)


async def _run(session: AsyncSession, ahora: datetime | None) -> dict[str, int]:
    """One short transaction per object, so overlapping runs never hold many locks; the unique
    index and a re-check after locking keep them from duplicating work (the reminder step waits
    on the locks instead of skipping). Opening and climbing wait for office hours; resolving
    does not (its avisos wait by themselves, `Aviso.no_antes`)."""
    # Whole minutes: millisecond jitter must not push a climb to the next hourly run.
    ahora = (ahora or dates.ahora().astimezone(LA_PAZ)).replace(second=0, microsecond=0)
    hoy = _hoy(ahora)
    conteo = {"abiertos": 0, "resueltos": 0, "subidos": 0, "recordados": 0, "errores": 0}
    desde = settings.escalamiento_desde
    en_horario = calendario.en_horario(ahora)
    if desde is None:
        log.warning("escalamiento: ESCALAMIENTO_DESDE sin definir, no se abre ninguno nuevo")
    elif en_horario:
        await _abrir_nuevos(session, conteo, ahora, hoy, desde)

    # (c) resolve those whose condition ended.
    abiertos = await session.execute(
        select(Escalamiento.id, Escalamiento.caso_id).where(
            Escalamiento.resuelto_at.is_(None), Escalamiento.objeto_tipo != "evento"
        )
    )

    async def _resolver(esc_id, caso_id):
        esc = await _bloquear(session, esc_id, caso_id)
        if esc is not None and (avisar := await _fin(session, esc, hoy)) is not None:
            await resolver(session, esc, ahora, avisar)
            conteo["resueltos"] += 1

    for esc_id, caso_id in abiertos.all():
        await _aislado(session, conteo, "escalamiento", esc_id, _resolver(esc_id, caso_id))

    # (d) climb N working days after their last aviso.
    candidatos = await session.execute(
        select(Escalamiento.id, Escalamiento.caso_id)
        .join(Caso, Caso.id == Escalamiento.caso_id)
        .where(
            Caso.estado != "cerrado",
            Escalamiento.resuelto_at.is_(None),
            Escalamiento.tope_desde.is_(None),  # at the top there is nowhere to climb
            # Calendar days are a superset of working days; _vencido decides.
            Escalamiento.ultimo_aviso_at
            <= ahora - timedelta(days=settings.escalamiento_dias_habiles),
        )
    )

    async def _subir(esc_id, caso_id):
        esc = await _bloquear(session, esc_id, caso_id)
        # Re-check after locking: an overlapping run may have just climbed it.
        if (
            esc is not None
            and _vencido(esc.ultimo_aviso_at, ahora)
            and not await _esperar_aviso(session, esc)
        ):
            antes = (esc.escalon, esc.tope_desde)
            motivo = f"{settings.escalamiento_dias_habiles} días hábiles sin atender"
            await subir(session, esc, ahora, motivo)
            conteo["subidos"] += (esc.escalon, esc.tope_desde) != antes

    # No office-hours gate here: a rung's interval always ends in office hours (`_vence`).
    for esc_id, caso_id in candidatos.all():
        await _aislado(session, conteo, "escalamiento", esc_id, _subir(esc_id, caso_id))

    # (e) daily reminder of what sits at the top.
    conteo["recordados"] = await recordar_tope(session, ahora, hoy, conteo)
    if en_horario:
        await _aislado(session, conteo, "avisos fallidos", hoy, _reavisar_fallidos(session, hoy))
    log.info("escalamiento: %s", conteo)
    return conteo
