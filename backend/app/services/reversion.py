"""Undoes a system-approved proposal from the audit rows its approval wrote (spec decision 2)."""

import enum
import uuid
from datetime import date, datetime

from fastapi import HTTPException
from sqlalchemy import String, and_, delete, false, func, literal, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.audit import audit_bulk, punto_ewkt
from app.core.context import user_id_var
from app.core.dates import ahora
from app.models import (
    Acuerdo,
    Alerta,
    Auditoria,
    BorradorRespuesta,
    Caso,
    CasoDocumento,
    Compromiso,
    Demanda,
    MuestraRevision,
    Propuesta,
    Respuesta,
    SyncSimat,
    SyncSimatEnvio,
    Usuario,
)
from app.models.base import Base, Calidad, Origen
from app.models.propuesta import EstadoPropuesta
from app.models.sync import EstadoSync
from app.services import respuestas, riesgo_caso
from app.services.edicion import _no_cerrado
from app.services.etiquetas_codice import caso_id_de
from app.services.propuestas import RevisionError

MARCA = "aprobar_sistema"  # the auditoria row that lists what an auto-approval wrote
CONFIRMAR = "confirmar"  # an analyst's go-ahead on a system-made case (ends the SIMAT wait)
ANULADO = "El caso fue anulado"
EVALUACIONES = ("evaluacion_respuesta", "evaluacion_seguimiento")
PERSONA = (
    "Una persona editó después un registro creado por este cambio; revíselo a mano en la ficha."
)
EVALUADO = (
    "El sistema ya evaluó lo que trajo este cambio; no se puede deshacer solo. Corrija la "
    "evaluación desde la ficha del caso."
)
_MODELOS = {m.class_.__tablename__: m.class_ for m in Base.registry.mappers}


def _valor(columna, v):
    """Audit JSON back to the column's Python type."""
    if v is None:
        return None
    try:
        tipo = columna.type.python_type
    except NotImplementedError:
        return v
    if tipo is uuid.UUID:
        return uuid.UUID(v)
    if issubclass(tipo, enum.Enum):
        return tipo(v)
    if tipo in (datetime, date):
        return tipo.fromisoformat(v)
    return tipo(v) if tipo in (int, float) else v


async def _edicion_humana(
    session: AsyncSession,
    objeto_tipo: str | None,
    objeto_ids: list[str],
    excluir: list[uuid.UUID],
    sistema: uuid.UUID | None,
) -> bool:
    """A person changed one of these rows after the approval (B1-12): the system's own later
    edits, workers (no user), a go-ahead and a validation (only `calidad`, to validado) are not
    work that an undo would lose."""
    calidad = literal("calidad", String)
    validacion = and_(  # snapshots hold every column: nothing but calidad may differ
        Auditoria.accion == "actualizar",
        Auditoria.despues["calidad"].astext == Calidad.validado.value,
        Auditoria.antes.op("-")(calidad) == Auditoria.despues.op("-")(calidad),
    )
    q = select(Auditoria.id).where(
        Auditoria.objeto_id.in_(objeto_ids),
        Auditoria.usuario_id.is_not(None),  # agents and workers run without a user
        Auditoria.accion != CONFIRMAR,
        ~func.coalesce(validacion, false()),
    )
    if objeto_tipo is not None:
        q = q.where(Auditoria.objeto_tipo == objeto_tipo)
    if excluir:
        q = q.where(Auditoria.id.not_in(excluir))
    if sistema is not None:
        q = q.where(Auditoria.usuario_id != sistema)
    return await session.scalar(q.limit(1)) is not None


async def _evaluado_por_sistema(
    session: AsyncSession, propias: list[Auditoria], sistema: uuid.UUID | None
) -> bool:
    """A system-applied evaluation hangs from a row this undo deletes, or converted a reply from
    a document it brought: its alerts and escalations are in no audit row, so it cannot go too."""
    creados = [
        f.objeto_id for f in propias
        if f.accion == "crear" and f.objeto_tipo not in ("propuesta", "auditoria")
    ]  # fmt: skip
    if creados and await session.scalar(
        select(Propuesta.id)
        .where(
            Propuesta.objeto_tipo.in_(EVALUACIONES),
            Propuesta.estado == EstadoPropuesta.aprobada,
            Propuesta.aprobada_por_sistema,
            Propuesta.objeto_id.cast(String).in_(creados),
        )
        .limit(1)
    ):
        return True
    documentos = {
        uuid.UUID(f.despues["documento_id"]) for f in propias
        if f.objeto_tipo in ("caso_documento", "seguimiento")
        and (f.despues or {}).get("documento_id")
    }  # fmt: skip
    return bool(
        documentos
        and await session.scalar(
            select(Respuesta.id)
            .where(
                Respuesta.documento_id.in_(documentos),
                func.coalesce(Respuesta.evaluacion["convertida"].astext, "") == "true",
                func.coalesce(Respuesta.evaluacion["usuario_id"].astext, "") == str(sistema),
            )
            .limit(1)
        )
    )


async def _deshacer(
    session: AsyncSession, fila: Auditoria, propias: list[uuid.UUID], sistema: uuid.UUID | None
) -> None:
    modelo = _MODELOS[fila.objeto_tipo]
    if len(modelo.__mapper__.primary_key) != 1:
        raise RevisionError(409, "No se puede revertir automáticamente; corríjalo a mano.")
    pk = _valor(modelo.__mapper__.primary_key[0], fila.objeto_id)
    obj = await session.get(modelo, pk, with_for_update=True, populate_existing=True)
    if fila.accion == "eliminar":
        if obj is None:  # a unique clash with a newer row surfaces as IntegrityError (409)
            columnas = modelo.__table__.columns
            valores = {c: _valor(columnas[c], v) for c, v in fila.antes.items() if c in columnas}
            session.add(modelo(**valores))
        return
    if obj is None:
        return  # already gone
    if fila.accion == "crear":
        # A row a person touched after the approval is theirs now: never deleted behind them.
        if await _edicion_humana(session, fila.objeto_tipo, [fila.objeto_id], propias, sistema) or (
            modelo is Demanda and await _borrador(session, [pk])
        ):
            raise RevisionError(409, PERSONA)
        await session.delete(obj)
        return
    if fila.accion != "actualizar":
        raise RevisionError(409, "No se puede revertir automáticamente; corríjalo a mano.")
    columnas = modelo.__table__.columns
    for campo, antes in fila.antes.items():
        despues = fila.despues.get(campo)
        if campo not in columnas or antes == despues:
            continue
        # A field someone changed after the approval keeps its newer value.
        actual = getattr(obj, campo)
        if campo == "geom":  # audited as EWKT text (B3-41); the column loads as EWKB
            actual = punto_ewkt(actual)
        if actual == _valor(columnas[campo], despues):
            setattr(obj, campo, _valor(columnas[campo], antes))
    # Rule 7: a validation of what is undone goes with it (the values restored were not seen).
    if "calidad" in columnas and "calidad" in fila.antes and obj.calidad == Calidad.validado:
        obj.calidad = _valor(columnas["calidad"], fila.antes["calidad"])


async def _borrador(session: AsyncSession, demandas) -> bool:
    """A unit's draft reply on these demands: a person's work, and ON DELETE CASCADE."""
    return bool(
        await session.scalar(
            select(BorradorRespuesta.id).where(BorradorRespuesta.demanda_id.in_(demandas)).limit(1)
        )
    )


async def filas_de(session: AsyncSession, p: Propuesta) -> list[Auditoria] | None:
    """The audit rows the system's approval of `p` wrote, oldest first; None if not recorded."""
    marca = await session.scalar(
        select(Auditoria).where(
            Auditoria.objeto_tipo == "propuesta",
            Auditoria.objeto_id == str(p.id),
            Auditoria.accion == MARCA,
        )
    )
    if marca is None:
        return None
    ids = [uuid.UUID(i) for i in marca.despues["auditoria"]]
    filas = {f.id: f for f in await session.scalars(select(Auditoria).where(Auditoria.id.in_(ids)))}
    return [filas[i] for i in ids]


def caso_creado(filas: list[Auditoria]) -> uuid.UUID | None:
    """The case a system-approved `caso_codice` opened."""
    return next(
        (uuid.UUID(f.objeto_id) for f in filas if (f.objeto_tipo, f.accion) == ("caso", "crear")),
        None,
    )


async def caso_de_propuesta(session: AsyncSession, p: Propuesta) -> Caso | None:
    """The case a decision on `p` touches: the one it is about, else the one its system approval
    created or wrote to (a CÓDICE case, a press or ABC fact). Locked, after the proposal (lock
    order propuesta -> caso), FOR UPDATE as the appliers lock it: no upgrade, no deadlock between
    two decisions on one case. None: ministry-wide (SIMAT, organizations...)."""
    caso_id = await caso_id_de(session, p)
    if caso_id is None and p.aprobada_por_sistema:
        filas = await filas_de(session, p) or []
        caso_id = caso_creado(filas) or next(
            (f.despues["caso_id"] for f in filas if (f.despues or {}).get("caso_id")), None
        )
    if caso_id is None:
        return None
    return await session.get(
        Caso, uuid.UUID(str(caso_id)), with_for_update=True, populate_existing=True
    )


async def no_cerrado(session: AsyncSession, p: Propuesta) -> None:
    """B2-08: a person's decision on `p` never touches a closed case (409, as a RevisionError so
    the batch reports it per proposal)."""
    if (caso := await caso_de_propuesta(session, p)) is not None:
        try:
            _no_cerrado(caso)
        except HTTPException as e:
            raise RevisionError(e.status_code, e.detail) from None


async def _hijos(session: AsyncSession, caso_id: uuid.UUID) -> list[str]:
    """Ids of the case and of every row hanging from it (any table with `caso_id`)."""
    ids = [str(caso_id)]
    for tabla in Base.metadata.sorted_tables:
        if "caso_id" in tabla.c and "id" in tabla.c:
            filas = await session.scalars(select(tabla.c.id).where(tabla.c.caso_id == caso_id))
            ids += [str(i) for i in filas]
    compromisos = select(Compromiso.id).join(Acuerdo).where(Acuerdo.caso_id == caso_id)
    ids += [str(i) for i in await session.scalars(compromisos)]
    return ids


async def _anular_caso(
    session: AsyncSession, caso_id: uuid.UUID, propias: list[Auditoria], usuario: Usuario
) -> None:
    """Spec decision 1-2: deletes a case the system opened if nobody acted on it; every check
    runs before any change (409 otherwise)."""
    caso = await session.get(Caso, caso_id, with_for_update=True, populate_existing=True)
    if caso is None:
        return  # already gone
    filas_sync = list(
        await session.scalars(select(SyncSimat).where(SyncSimat.objeto_id == caso_id))
    )
    intentado = filas_sync and await session.scalar(
        select(SyncSimatEnvio.id)
        .where(SyncSimatEnvio.sync_id.in_([f.id for f in filas_sync]))
        .limit(1)
    )
    # Any try may have reached the SIMAT: never undone behind it.
    if (
        caso.simat_id is not None
        or intentado
        or any(f.estado == EstadoSync.enviado or f.intentos for f in filas_sync)
    ):
        raise RevisionError(409, "El caso ya se envió al SIMAT; anúlelo a mano.")
    sistema = propias[0].usuario_id
    humano = await _edicion_humana(
        session, None, await _hijos(session, caso_id), [], sistema
    ) or await _borrador(session, select(Demanda.id).where(Demanda.caso_id == caso_id))
    del_caso_r = or_(
        Respuesta.demanda_id.in_(select(Demanda.id).where(Demanda.caso_id == caso_id)),
        Respuesta.compromiso_id.in_(
            select(Compromiso.id).join(Acuerdo).where(Acuerdo.caso_id == caso_id)
        ),
    )
    # a reply the system itself converted and evaluated is not a person's work
    del_sistema_r = and_(  # coalesce: a reply without evaluation still counts
        func.coalesce(Respuesta.evaluacion["convertida"].astext, "") == "true",
        func.coalesce(Respuesta.evaluacion["usuario_id"].astext, "") == str(sistema),
    )
    respuesta = await session.scalar(
        select(Respuesta.id).where(del_caso_r, ~del_sistema_r).limit(1)
    )
    creados = [uuid.UUID(f.objeto_id) for f in propias if f.objeto_tipo == "caso_documento"]
    documento = await session.scalar(
        select(CasoDocumento.id)
        .where(CasoDocumento.caso_id == caso_id, CasoDocumento.id.not_in(creados))
        .limit(1)
    )
    if humano or respuesta or documento:
        raise RevisionError(409, "El caso ya tuvo actividad; anúlelo a mano.")
    for f in filas_sync:  # pendiente or error: never tried
        await session.delete(f)
    demandas = select(Demanda.id).where(Demanda.caso_id == caso_id)
    del_caso = or_(
        Propuesta.objeto_id == caso_id,
        Propuesta.objeto_id.in_(demandas),
        Propuesta.contenido["caso_id"].astext == str(caso_id),
    )
    abiertas = Propuesta.estado.in_((EstadoPropuesta.pendiente, EstadoPropuesta.requiere_revision))
    del_sistema = and_(Propuesta.estado == EstadoPropuesta.aprobada, Propuesta.aprobada_por_sistema)
    otras = list(
        await session.scalars(
            select(Propuesta).where(del_caso, or_(abiertas, del_sistema)).with_for_update()
        )
    )
    for otra in otras:  # no label: an annulled case says nothing about these agents
        otra.estado, otra.motivo = EstadoPropuesta.rechazada, ANULADO
        otra.revisor_id, otra.revisado_at = usuario.id, ahora()
    # Unreviewed samples are deleted, not closed: evaluar_apagado sums verdicts; given ones stay.
    await session.execute(
        delete(MuestraRevision).where(
            MuestraRevision.propuesta_id.in_([o.id for o in otras]), ~MuestraRevision.revisada
        )
    )
    alertas = list(
        await session.scalars(
            delete(Alerta).where(Alerta.objeto_id == caso_id).returning(Alerta.id)
        )
    )
    detalle = {
        "caso_anulado": str(caso_id),
        "alertas": [str(i) for i in alertas],
        "sync_simat": [{"id": str(f.id), "estado": f.estado.value} for f in filas_sync],
    }
    audit_bulk(session, "caso", detalle, accion="anular")
    for r in await session.scalars(select(Respuesta).where(del_caso_r, del_sistema_r)):
        await session.delete(r)  # no cascade from its demand; ORM delete, audited
    await session.flush()
    await session.delete(caso)  # ON DELETE CASCADE takes its demands, agreements, links


def _evaluadas(caso_id: uuid.UUID, hdr: dict, sistema):
    """Replies of this HDR on the case that an analyst already evaluated (the system's own
    evaluations are not a person's work)."""
    return select(Respuesta.id).where(
        or_(
            Respuesta.demanda_id.in_(select(Demanda.id).where(Demanda.caso_id == caso_id)),
            Respuesta.compromiso_id.in_(
                select(Compromiso.id).join(Acuerdo).where(Acuerdo.caso_id == caso_id)
            ),
        ),
        Respuesta.origen == Origen.codice,
        Respuesta.codice_fuente == hdr["fuente"],
        Respuesta.codice_nur == hdr["nur"],
        Respuesta.evaluacion.is_not(None),
        func.coalesce(Respuesta.evaluacion["usuario_id"].astext, "") != str(sistema),
    )


async def revertir(session: AsyncSession, p: Propuesta, usuario: Usuario, motivo: str) -> None:
    """Restores what the approval changed (newest first), rejects the proposal; no commit."""
    p = await session.get(Propuesta, p.id, with_for_update=True, populate_existing=True)
    if not (p and p.aprobada_por_sistema and p.estado == EstadoPropuesta.aprobada):
        raise RevisionError(409, "Solo se revierte una propuesta aprobada por el sistema.")
    await no_cerrado(session, p)  # before any undo: a CÓDICE case closed since is never deleted
    if p.objeto_tipo in EVALUACIONES:
        # Alerts and escalations it opened are not in its audit rows: re-evaluate instead.
        raise RevisionError(409, "Corrija la evaluación desde la ficha del caso.")
    propias = await filas_de(session, p)
    if propias is None:
        raise RevisionError(409, "No se puede revertir automáticamente; corríjalo a mano.")
    if p.objeto_tipo == "caso_codice":
        await _revertir_caso(session, p, propias, usuario, motivo)
        return
    ids = [f.id for f in propias]
    filas = {f.id: f for f in propias}
    creados = {(f.objeto_tipo, f.objeto_id) for f in propias if f.accion == "crear"}
    hdr = p.contenido if p.objeto_tipo == "asociacion_hdr" else None
    sistema = propias[0].usuario_id if propias else None  # its rows are the system user's
    if hdr and await session.scalar(_evaluadas(p.objeto_id, hdr, sistema).limit(1)):
        # Checked before any change: no partial undo.
        raise RevisionError(409, "Esta hoja de ruta ya tiene respuestas evaluadas; quítela a mano.")
    if await _evaluado_por_sistema(session, propias, sistema):
        raise RevisionError(409, EVALUADO)  # before any change, as above
    token = user_id_var.set(usuario.id)  # the undo is audited under the analyst
    try:
        async with session.begin_nested():
            for i in reversed(ids):
                f = filas[i]
                # an update of a row this approval created goes with its delete (e.g. _sin_validar)
                if f.objeto_tipo not in ("propuesta", "auditoria") and not (
                    f.accion == "actualizar" and (f.objeto_tipo, f.objeto_id) in creados
                ):
                    await _deshacer(session, f, ids, sistema)
            p.estado, p.motivo = EstadoPropuesta.rechazada, motivo.strip()
            p.revisor_id, p.revisado_at = usuario.id, ahora()
            if p.objeto_tipo == "riesgo_caso":
                # Back to "proposed by p" above; from there the rejection path applies.
                await riesgo_caso.revertir(session, p)
            if hdr:
                await respuestas.quitar_de_hdr(session, p.objeto_id, hdr["fuente"], hdr["nur"])
            await session.flush()
    except respuestas.EvaluacionError as e:  # a point it closed cannot reopen on its own
        raise RevisionError(e.status_code, e.detail) from None
    except IntegrityError:
        raise RevisionError(
            409, "Hay datos nuevos que dependen de este cambio; corríjalo a mano."
        ) from None
    finally:
        user_id_var.reset(token)


async def _revertir_caso(
    session: AsyncSession, p: Propuesta, propias: list[Auditoria], usuario: Usuario, motivo: str
) -> None:
    token = user_id_var.set(usuario.id)  # the undo is audited under the analyst
    try:
        async with session.begin_nested():
            caso_id = caso_creado(propias)
            if caso_id is not None:
                await _anular_caso(session, caso_id, propias, usuario)
            p.estado, p.motivo = EstadoPropuesta.rechazada, motivo.strip()
            p.revisor_id, p.revisado_at = usuario.id, ahora()
            await session.flush()
    except IntegrityError:  # e.g. an event filed under the case (no cascade)
        raise RevisionError(409, "El caso ya tuvo actividad; anúlelo a mano.") from None
    finally:
        user_id_var.reset(token)
