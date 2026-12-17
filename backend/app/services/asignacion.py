"""Assignment helpers: suggested unit (from the CÓDICE route) and suggested internal deadline."""

import logging
import uuid
from datetime import date, timedelta

from fastapi.concurrency import run_in_threadpool
from sqlalchemy import String, and_, cast, delete, event, false, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Session

from app.api.deps import filtrar_casos, unidades_bajo
from app.core.audit import audit_bulk
from app.core.config import settings
from app.core.dates import ahora, hoy_la_paz, plazo_efectivo
from app.integrations.codice import connect_codice
from app.integrations.codice.documentos import leer_destinos
from app.models import (
    Acuerdo,
    Alerta,
    Auditoria,
    Cargo,
    Caso,
    CasoHdr,
    Compromiso,
    Demanda,
    Entidad,
    MotivoDevolucion,
    Propuesta,
    Usuario,
)
from app.models.alerta import NivelAlerta, TipoAlerta
from app.models.base import Rol
from app.models.propuesta import EstadoPropuesta
from app.services import calendario
from app.services.cargo_oficina import _norm
from app.services.codice_unidades import columna_oficina, filtro_fuente, oficina_de
from app.services.edicion import _no_cerrado
from app.services.estados import (
    COMPROMISO_CERRADO,
    DEMANDA_SIN_RESPUESTA_PENDIENTE,
    cambiar_estado,
)
from app.services.respuestas import recalcular_estado
from app.services.riesgo import nivel_agente, nivel_de, riesgo_vigente

log = logging.getLogger(__name__)


@event.listens_for(Session, "after_commit")
def _encolar_competencia(session: Session) -> None:
    """Queue the competence agent only once the assignment is committed."""
    ids = session.info.pop("competencia", None)
    if ids:
        try:
            from app.agents.competencia.tasks import proponer_competencia  # noqa: PLC0415

            for i in ids:
                proponer_competencia.delay(str(i))
        except Exception:  # queue down must not fail the assignment
            log.warning("no se pudo encolar la competencia", exc_info=True)


@event.listens_for(Session, "after_soft_rollback")
def _olvidar_competencia(session: Session, previous) -> None:
    if previous.parent is None:  # a savepoint rollback keeps the outer transaction's ids
        session.info.pop("competencia", None)


def feriados() -> set[date]:
    """Holidays of the `feriado` catalog plus the legacy FERIADOS variable."""
    return calendario.feriados()


def _mover(desde: date, n: int, paso: int, feriados: set[date]) -> date:
    while n > 0:
        desde += timedelta(days=paso)
        if desde.weekday() < 5 and desde not in feriados:
            n -= 1
    return desde


def sumar_dias_habiles(desde: date, n: int, feriados: set[date]) -> date:
    return _mover(desde, n, 1, feriados)


def restar_dias_habiles(desde: date, n: int, feriados: set[date]) -> date:
    return _mover(desde, n, -1, feriados)


def plazo_sugerido(
    riesgo: float | None,
    plazo_externo: date | None,
    hoy: date,
    feriados_: set[date] | None = None,
    nivel: str | None = None,
) -> tuple[date, str]:
    """Business days ahead of the external deadline, else by risk; never before tomorrow.
    `nivel` is the case's level (riesgo.nivel_vigente); else the rubric's level of `riesgo`."""
    f = feriados() if feriados_ is None else feriados_
    manana = sumar_dias_habiles(hoy, 1, f)
    if plazo_externo is not None:
        interno = restar_dias_habiles(plazo_externo, settings.plazo_interno_antes, f)
        return max(interno, manana), "antes_del_externo"
    regla = {"alto": "riesgo_alto", "critico": "riesgo_alto", "medio": "riesgo_medio"}.get(
        nivel or nivel_de(riesgo), "riesgo_bajo"
    )
    return sumar_dias_habiles(hoy, getattr(settings, f"plazo_{regla}"), f), regla


def _destinos_codice(fuente: str, nur: str) -> list[int]:
    with connect_codice(fuente) as conn:
        return leer_destinos(conn, nur)


async def _pares_hdr(
    session: AsyncSession, caso: Caso, recientes: int | None = None
) -> list[tuple[str, str]]:
    q = select(CasoHdr.fuente, CasoHdr.nur).where(CasoHdr.caso_id == caso.id)
    if recientes:  # the most recent sheets only, newest first
        return [
            tuple(r)
            for r in (
                await session.execute(q.order_by(CasoHdr.created_at.desc()).limit(recientes))
            ).all()
        ]
    pares = [tuple(r) for r in (await session.execute(q.order_by(CasoHdr.created_at))).all()]
    principal = caso.codice_expediente
    if principal and ":" in principal:  # principal first, even if it has no caso_hdr row yet
        p = tuple(principal.split(":", 1))
        pares = [p, *(x for x in pares if x != p)]
    return pares


async def unidad_sugerida(
    session: AsyncSession, caso: Caso, user: Usuario, destinos=None
) -> Entidad | None:
    """First office of the NUR's route that is a current unit under the institution (not its root).

    `destinos(fuente, nur) -> list[int]` is injectable; any CÓDICE failure means no suggestion.
    """
    for fuente, nur in await _pares_hdr(session, caso):
        unidad = await _unidad_de(session, user.institucion_id, fuente, nur, destinos)
        if unidad:
            return unidad
    return None


async def unidades_tramitadas(
    session: AsyncSession, caso: Caso, institucion_id, destinos=None
) -> list[Entidad]:
    """Every unit of the institution that handled the case's route sheets (hint for the
    competence agent); CÓDICE failures just leave a sheet out."""
    vistas: dict = {}
    for fuente, nur in await _pares_hdr(session, caso, recientes=5):
        u = await _unidad_de(session, institucion_id, fuente, nur, destinos)
        if u:
            vistas.setdefault(u.id, u)
    return list(vistas.values())


async def _unidad_de(session, institucion_id, fuente, nur, destinos) -> Entidad | None:
    try:
        oficinas = await run_in_threadpool(destinos or _destinos_codice, fuente, nur)
    except Exception as e:
        log.warning("Sugerencia de unidad omitida: CÓDICE falló (%s)", type(e).__name__)
        return None
    if not oficinas:
        return None
    unidades = (
        await session.scalars(
            select(Entidad).where(
                filtro_fuente(fuente),
                columna_oficina(Entidad, fuente).in_(oficinas),
                Entidad.vigente.is_(True),
                Entidad.id != institucion_id,
                Entidad.id.in_(unidades_bajo(institucion_id)),
            )
        )
    ).all()
    por_oficina = {oficina_de(u, fuente): u for u in unidades}
    return next((por_oficina[o] for o in oficinas if o in por_oficina), None)


class AsignacionError(Exception):
    def __init__(self, status_code: int, detail: str):
        self.status_code, self.detail = status_code, detail


async def _cargar(session: AsyncSession, user, objeto_tipo: str, objeto_id):
    """(item, case, external deadline, is_closed) or 404 when the case is not visible.

    `user`: a Usuario (rule 8 via filtrar_casos) or an institution id (the system's path)."""

    def visible(stmt):
        if isinstance(user, Usuario):
            return filtrar_casos(stmt, user)
        return stmt.where(Caso.institucion_propietaria_id == user)

    if objeto_tipo == "demanda":
        fila = (
            await session.execute(
                visible(select(Demanda, Caso).join(Caso, Caso.id == Demanda.caso_id)).where(
                    Demanda.id == objeto_id
                )
            )
        ).first()
    else:
        fila = (
            await session.execute(
                visible(
                    select(Compromiso, Caso)
                    .join(Acuerdo, Acuerdo.id == Compromiso.acuerdo_id)
                    .join(Caso, Caso.id == Acuerdo.caso_id)
                ).where(Compromiso.id == objeto_id)
            )
        ).first()
    if fila is None:
        raise AsignacionError(404, "Elemento no encontrado.")
    objeto, caso = fila
    # Lock order caso -> item, as in evaluar and hdr.py: both callers recompute the case state.
    await session.refresh(caso, with_for_update={"key_share": True})
    await session.refresh(objeto, with_for_update={"key_share": True})
    cerrado = objeto.estado in (
        DEMANDA_SIN_RESPUESTA_PENDIENTE if objeto_tipo == "demanda" else COMPROMISO_CERRADO
    )
    externo = objeto.plazo if objeto_tipo == "demanda" else objeto.fecha_limite
    return objeto, caso, externo, cerrado


async def alertar_asignado(session: AsyncSession, caso: Caso, objeto_tipo, objeto_id, unidad_id):
    """`asignado` alert for the active liaisons of the unit (within the case's institution);
    returns those liaisons."""
    enlaces = list(
        await session.scalars(
            select(Usuario).where(
                Usuario.activo,
                Usuario.rol == Rol.entidad,
                Usuario.entidad_id == unidad_id,
                Usuario.institucion_id == caso.institucion_propietaria_id,
            )
        )
    )
    session.add(
        Alerta(
            tipo=TipoAlerta.asignado,
            nivel=NivelAlerta.info,
            objeto_tipo=objeto_tipo,
            objeto_id=objeto_id,
            destinatarios=[
                {"usuario_id": str(u.id), "email": u.email, "nombre": u.nombre} for u in enlaces
            ],
        )
    )
    return enlaces


async def asignar(
    session: AsyncSession,
    user: Usuario,
    objeto_tipo: str,
    objeto_id,
    entidad_id,
    plazo_interno: date | None,
) -> dict:
    """The screen's assignment (or correction): an analyst's choice, final for the system."""
    # Lock order propuesta -> caso -> item, as a proposal's review takes them (respuestas.evaluar):
    # the system's competence behind the demand is found unlocked, locked, then checked again.
    candidata = None
    if objeto_tipo == "demanda" and (d := await session.get(Demanda, objeto_id)) is not None:
        candidata = (await origen_asignacion(session, d, d.fuera_de_competencia))[1]
        candidata = candidata if await sin_validar(session, candidata) else None
        if candidata is not None:
            await session.get(Propuesta, candidata.id, with_for_update=True, populate_existing=True)
    cargado = await _cargar(session, user, objeto_tipo, objeto_id)
    _no_cerrado(cargado[1])
    objeto = cargado[0]
    del_sistema = None
    if candidata is not None:
        _, vigente = await origen_asignacion(session, objeto, objeto.fuera_de_competencia)
        # changed meanwhile (another unit, a confirmation): leave it
        if vigente is candidata and await sin_validar(session, vigente):
            del_sistema = vigente
    antes = objeto.entidad_responsable_id, objeto.asignado_at
    fuera_antes = objeto_tipo == "demanda" and objeto.fuera_de_competencia
    res = await _asignar(
        session, user.institucion_id, objeto_tipo, cargado, entidad_id, plazo_interno, "analista"
    )
    cambio = fuera_antes or antes != (objeto.entidad_responsable_id, objeto.asignado_at)
    if del_sistema is not None and cambio:
        # A person replaced the system's unit or its «fuera de competencia»: it turns `corregida`.
        from app.services import aprobacion_automatica as aa  # noqa: PLC0415 (import cycle)

        unidad = await session.get(Entidad, objeto.entidad_responsable_id)
        await aa.corregir_aplicado(
            session, del_sistema, user,
            f"Corregida desde la ficha del caso: lo atiende {unidad.nombre}.",
        )  # fmt: skip
    await session.commit()
    return res


def _cambio(campo: str):
    return Auditoria.despues[campo].astext.is_distinct_from(Auditoria.antes[campo].astext)


async def origen_asignacion(
    session: AsyncSession, d: Demanda, fuera: bool = False
) -> tuple[Auditoria | None, Propuesta | None]:
    """The audit row that put the demand's unit in force (`fuera`: its «fuera de competencia»
    mark) and the competence proposal whose system application wrote it (None: a person's row,
    or not a competence). A discrepant or «fuera» proposal never put the unit."""
    from app.services.reversion import MARCA  # noqa: PLC0415 (import cycle)

    cambio = (
        and_(
            Auditoria.despues["fuera_de_competencia"].astext == "true",
            _cambio("fuera_de_competencia"),
        )
        if fuera
        # A person overriding a «fuera» mark chose the unit, even the one it kept.
        else or_(
            _cambio("entidad_responsable_id"),
            _cambio("asignado_at"),
            and_(
                Auditoria.antes["fuera_de_competencia"].astext == "true",
                Auditoria.despues["fuera_de_competencia"].astext == "false",
            ),
        )
    )
    fila = await session.scalar(
        select(Auditoria)
        .where(
            Auditoria.objeto_tipo == "demanda",
            Auditoria.objeto_id == str(d.id),
            Auditoria.accion.in_(("crear", "actualizar")),
            cambio,
        )
        .order_by(Auditoria.fecha.desc(), Auditoria.id.desc())
        .limit(1)
    )
    if fila is None:
        return None, None
    p = await session.scalar(
        select(Propuesta)
        .join(
            Auditoria,
            and_(
                Auditoria.objeto_tipo == "propuesta",
                Auditoria.objeto_id == cast(Propuesta.id, String),
                Auditoria.accion == MARCA,
                Auditoria.despues["auditoria"].contains([str(fila.id)]),
            ),
        )
        .where(
            Propuesta.objeto_tipo == "competencia_demanda",
            Propuesta.objeto_id == d.id,
            Propuesta.historica.is_(False),
        )
    )
    return fila, p


def aplicada_por_sistema(p: Propuesta | None) -> bool:
    """Still the system's decision: applied by it and neither reverted nor corrected."""
    return bool(p and p.estado == EstadoPropuesta.aprobada and p.aprobada_por_sistema)


async def sin_validar(session: AsyncSession, p: Propuesta | None) -> bool:
    """The system's competence that no person confirmed or judged right since."""
    from app.services import aprobacion_automatica as aa  # noqa: PLC0415 (import cycle)

    return aplicada_por_sistema(p) and not (await aa.validado_por(session, p))[0]


async def asignar_en(
    session: AsyncSession,
    institucion_id,
    objeto_tipo: str,
    objeto_id,
    entidad_id,
    *,
    origen: str,
    confianza: float | None = None,
) -> dict:
    """The system's assignment, inside the caller's transaction (no commit, no user): same work
    as `asignar`, with the internal deadline the screen would suggest unless one is already set.
    The caller must have flushed its pending changes (the case and item are refreshed)."""
    cargado = await _cargar(session, institucion_id, objeto_tipo, objeto_id)
    objeto, caso, externo, _ = cargado
    plazo = (
        objeto.plazo_interno
        or (
            plazo_sugerido(riesgo_vigente(caso), externo, hoy_la_paz(), nivel=nivel_agente(caso))[0]
        )
    )
    return await _asignar(
        session, institucion_id, objeto_tipo, cargado, entidad_id, plazo, origen, confianza
    )


async def _asignar(
    session: AsyncSession,
    institucion_id,
    objeto_tipo: str,
    cargado,
    entidad_id,
    plazo_interno: date | None,
    origen: str,
    confianza: float | None = None,
) -> dict:
    """Assign (or reassign) a demand/commitment to a unit under the institution; no commit."""
    objeto, caso, externo, cerrado = cargado
    if cerrado:
        raise AsignacionError(409, "El elemento ya está cerrado.")
    unidad = await session.scalar(
        select(Entidad).where(
            Entidad.id == entidad_id,
            Entidad.vigente.is_(True),
            Entidad.id.in_(unidades_bajo(institucion_id)),
        )
    )
    if unidad is None:
        raise AsignacionError(404, "Unidad no encontrada.")
    if unidad.id == institucion_id:
        raise AsignacionError(400, "Elija una unidad: no se puede asignar a toda la institución.")
    # The system keeps a deadline already set even if past; an analyst must pick a new one.
    if origen == "analista" and plazo_interno is not None and plazo_interno < hoy_la_paz():
        raise AsignacionError(422, "El plazo interno no puede ser anterior a hoy.")

    antes, unidad_antes = plazo_efectivo(objeto), objeto.entidad_responsable_id
    # A unit set without an assignment (a derivation on load) is not assigned yet.
    nueva = unidad_antes != unidad.id or objeto.asignado_at is None
    objeto.entidad_responsable_id = unidad.id
    objeto.devuelto_at = objeto.devuelto_motivo = None
    objeto.plazo_interno = plazo_interno
    if objeto_tipo == "demanda":
        objeto.asignacion_origen, objeto.asignacion_confianza = origen, confianza
        # A ministry unit attends it: no longer another ministry's, so it falls due and climbs.
        objeto.fuera_de_competencia, objeto.ministerio_competente = False, None
    if nueva:  # R5 window restarts only for a new unit, not a deadline edit
        objeto.asignado_at = ahora()
    # Unread alerts were computed for the old date/unit: drop them so the deadlines agent
    # re-emits them to the new unit's liaisons. Read ones are history and stay.
    tipos = []
    if nueva:
        tipos = [TipoAlerta.por_vencer, TipoAlerta.vencido]
    elif plazo_efectivo(objeto) != antes:
        tipos = [TipoAlerta.por_vencer]
    if tipos:
        await session.execute(
            delete(Alerta).where(
                Alerta.objeto_id == objeto.id,
                Alerta.tipo.in_(tipos),
                func.jsonb_array_length(Alerta.leida_por) == 0,
            )
        )
    # The old unit's reply alert no longer applies once the item leaves that unit.
    viejas = [TipoAlerta.asignado]
    if nueva:
        viejas += [TipoAlerta.respondido, TipoAlerta.observado]
    await session.execute(
        delete(Alerta).where(Alerta.objeto_id == objeto.id, Alerta.tipo.in_(viejas))
    )
    enlaces = await alertar_asignado(session, caso, objeto_tipo, objeto.id, unidad.id)
    if caso.estado == "recibido":
        cambiar_estado(caso, "derivado")
    # Nothing to ask when a cargo is known or the derivation (the Detector) already decided.
    if objeto_tipo == "demanda" and objeto.cargo_competente_id is None and origen != "derivacion":
        session.info.setdefault("competencia", set()).add(objeto.id)
    # The recomputation would leave an `acuerdo` case at derivado: assigning its commitments
    # is what starts the attention.
    del_acuerdo = caso.estado == "acuerdo" and objeto_tipo == "compromiso"
    await recalcular_estado(session, caso.id)
    if del_acuerdo and caso.estado == "derivado":
        cambiar_estado(caso, "en_atencion")
    avisos = []
    if plazo_interno and externo and plazo_interno > externo:
        avisos.append("El plazo interno es posterior al plazo externo.")
    if not enlaces:
        avisos.append("La unidad no tiene enlaces activos; nadie recibió la notificación.")
    return {
        "objeto_tipo": objeto_tipo,
        "objeto_id": str(objeto.id),
        "entidad": {"id": str(unidad.id), "nombre": unidad.nombre, "sigla": unidad.sigla},
        "plazo_interno": plazo_interno.isoformat() if plazo_interno else None,
        "avisos": avisos,
    }


async def unidad_de_cargo(session: AsyncSession, cargo_id) -> uuid.UUID | None:
    """The current unit of a cargo, within its institution: by CÓDICE office (cargo_oficina
    links them), else by the exact normalized name of `Cargo.unidad`. None if not unique."""
    cargo = await session.get(Cargo, cargo_id)
    if cargo is None:
        return None
    bajo = select(Entidad).where(
        Entidad.vigente.is_(True),
        Entidad.id != cargo.institucion_id,
        Entidad.id.in_(unidades_bajo(cargo.institucion_id)),
    )
    if cargo.codice_oficina_id is not None or cargo.codice_v2_oficina_id is not None:
        ids = list(
            await session.scalars(
                bajo.with_only_columns(Entidad.id).where(
                    or_(
                        (Entidad.codice_oficina_id == cargo.codice_oficina_id)
                        if cargo.codice_oficina_id
                        else false(),
                        (Entidad.codice_v2_oficina_id == cargo.codice_v2_oficina_id)
                        if cargo.codice_v2_oficina_id
                        else false(),
                    )
                )
            )
        )
        if len(ids) == 1:
            return ids[0]
    if not (cargo.unidad or "").strip():
        return None
    nombre = _norm(cargo.unidad)
    ids = [e.id for e in await session.scalars(bajo) if _norm(e.nombre) == nombre]
    return ids[0] if len(ids) == 1 else None


async def asignar_demandas_nuevas(session: AsyncSession, caso: Caso) -> dict:
    """Assigns the case's demands (and acta commitments) not yet assigned, as the system
    (objective 4): to the derivation's entity (sigla) or its cargo's unit; a demand with no
    destination queues the competence agent (its approval assigns). Out of competence, closed or
    returned ones stay."""
    if caso.estado == "cerrado":
        return {"asignadas": 0, "competencia": 0}
    await session.flush()
    demandas = list(
        await session.scalars(
            select(Demanda)
            .where(
                Demanda.caso_id == caso.id,
                Demanda.asignado_at.is_(None),
                Demanda.devuelto_at.is_(None),
                Demanda.fuera_de_competencia.is_(False),
                Demanda.estado.not_in(DEMANDA_SIN_RESPUESTA_PENDIENTE),
            )
            .order_by(Demanda.numero)
        )
    )
    asignadas = competencia = 0
    for d in demandas:
        unidad = d.entidad_responsable_id or (
            d.cargo_competente_id and await unidad_de_cargo(session, d.cargo_competente_id)
        )
        if unidad:
            try:
                await asignar_en(
                    session, caso.institucion_propietaria_id, "demanda", d.id, unidad,
                    origen="derivacion",
                )  # fmt: skip
                asignadas += 1
            except AsignacionError as e:  # e.g. an entity no longer current: left to the analyst
                log.warning("asignación automática omitida (%s)", e.detail)
        elif d.cargo_competente_id is None:
            session.info.setdefault("competencia", set()).add(d.id)
            competencia += 1
    # An acta's commitments derived to a unit are assigned the same way (no competence agent).
    compromisos = await session.scalars(
        select(Compromiso)
        .join(Acuerdo, Acuerdo.id == Compromiso.acuerdo_id)
        .where(
            Acuerdo.caso_id == caso.id,
            Compromiso.asignado_at.is_(None),
            Compromiso.devuelto_at.is_(None),
            Compromiso.estado.not_in(COMPROMISO_CERRADO),
            Compromiso.entidad_responsable_id.is_not(None)
            | Compromiso.cargo_competente_id.is_not(None),
        )
        .order_by(Compromiso.created_at)
    )
    for k in list(compromisos):
        unidad = k.entidad_responsable_id or await unidad_de_cargo(session, k.cargo_competente_id)
        if unidad:
            try:
                await asignar_en(
                    session, caso.institucion_propietaria_id, "compromiso", k.id, unidad,
                    origen="derivacion",
                )  # fmt: skip
                asignadas += 1
            except AsignacionError as e:
                log.warning("asignación automática omitida (%s)", e.detail)
    return {"asignadas": asignadas, "competencia": competencia}


async def asignar_por_competencia(
    session: AsyncSession, d: Demanda, institucion_id, unidad, p, corregida: bool
) -> None:
    """After a competence decision (objective 5): assign an unassigned demand to the unit chosen
    (a cargo's unit or an entity under tutelage); reassign once when it disagrees with the unit
    assigned; a second disagreement only marks the proposal for the daily digest. An analyst's
    assignment is never changed."""
    if unidad is None or (unidad == d.entidad_responsable_id and d.asignado_at is not None):
        return
    if d.estado in DEMANDA_SIN_RESPUESTA_PENDIENTE or d.devuelto_at is not None:
        return
    origen = "analista" if corregida else "competencia"
    if d.asignado_at is not None and not corregida:
        if d.asignacion_origen == "analista":
            return
        if d.asignacion_origen == "competencia":
            p.contenido = {**p.contenido, "discrepancia_sin_reasignar": True}
            return
    await session.flush()
    await asignar_en(
        session, institucion_id, "demanda", d.id, unidad, origen=origen,
        confianza=None if corregida else p.confianza,
    )  # fmt: skip


async def devolver(
    session: AsyncSession, user: Usuario, objeto_tipo: str, objeto_id, motivo: str
) -> None:
    """A liaison returns an item assigned to their unit (or below): it goes back to the analysts.

    Unit and motive travel in each recipient entry of the devuelto alert; the mail reads them there.
    """
    if await session.get(MotivoDevolucion, motivo) is None:
        raise AsignacionError(422, "Motivo de devolución no válido.")
    try:
        objeto, caso, _, cerrado = await _cargar(session, user, objeto_tipo, objeto_id)
    except AsignacionError:
        raise AsignacionError(404, "Ítem no encontrado.") from None
    propia = await session.scalar(
        select(Entidad.id).where(
            Entidad.id == objeto.entidad_responsable_id,
            Entidad.id.in_(unidades_bajo(user.entidad_id)),
        )
    )
    if propia is None:
        raise AsignacionError(404, "Ítem no encontrado.")
    _no_cerrado(caso)  # a closed case is read-only (B2-08)
    if cerrado:
        raise AsignacionError(409, "El ítem ya está cerrado.")
    unidad_id = objeto.entidad_responsable_id
    objeto.entidad_responsable_id = None
    objeto.devuelto_at, objeto.devuelto_motivo = ahora(), motivo
    await session.execute(
        delete(Alerta).where(
            Alerta.objeto_id == objeto.id,
            Alerta.tipo.in_(
                (
                    TipoAlerta.asignado,
                    TipoAlerta.devuelto,
                    TipoAlerta.respondido,
                    TipoAlerta.observado,
                )
            ),
        )
    )
    analistas = await session.scalars(
        select(Usuario).where(
            Usuario.activo,
            Usuario.rol == Rol.analista,
            Usuario.institucion_id == caso.institucion_propietaria_id,
        )
    )
    session.add(
        Alerta(
            tipo=TipoAlerta.devuelto,
            nivel=NivelAlerta.advertencia,
            objeto_tipo=objeto_tipo,
            objeto_id=objeto.id,
            destinatarios=[
                {
                    "usuario_id": str(u.id),
                    "email": u.email,
                    "nombre": u.nombre,
                    "motivo": motivo,
                    "unidad_id": str(unidad_id),
                }
                for u in analistas
            ],
        )
    )
    audit_bulk(
        session,
        objeto_tipo,
        {"objeto_id": str(objeto.id), "motivo": motivo, "unidad_id": str(unidad_id)},
        accion="devolver",
    )
    await recalcular_estado(session, caso.id)
    await session.commit()
