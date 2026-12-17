"""Fulfilment of a demand: a commitment under the case's `es_cumplimiento` agreement (one per
case) carries what is still to be done. The demand is `cumplida` when all of them are done.

Callers hold the case lock (FOR NO KEY UPDATE; order caso -> item -> respuesta)."""

from sqlalchemy import delete, exists, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import filtrar_casos
from app.core.dates import ahora, hoy_la_paz
from app.models import Acuerdo, Alerta, Caso, CasoDocumento, Compromiso, Demanda, Respuesta, Usuario
from app.models.base import Calidad, Origen
from app.models.demanda import EstadoCompromiso, EstadoDemanda
from app.services.asignacion import alertar_asignado
from app.services.edicion import _no_cerrado
from app.services.respuestas import EvaluacionError, exigir_propio, recalcular_estado


def _de_cumplimiento(demanda_id):
    return (
        select(Compromiso)
        .join(Acuerdo, Acuerdo.id == Compromiso.acuerdo_id)
        .where(Compromiso.demanda_id == demanda_id, Acuerdo.es_cumplimiento)
    )


async def crear(session: AsyncSession, caso: Caso, demanda: Demanda, texto: str, fecha_limite):
    acuerdo = await session.scalar(
        select(Acuerdo).where(Acuerdo.caso_id == caso.id, Acuerdo.es_cumplimiento)
    )
    if acuerdo is None:
        acuerdo = Acuerdo(
            caso_id=caso.id, es_cumplimiento=True, origen=Origen.manual, calidad=Calidad.validado
        )
        session.add(acuerdo)
        await session.flush()
    k = Compromiso(
        acuerdo_id=acuerdo.id, demanda_id=demanda.id, texto=texto, fecha_limite=fecha_limite,
        entidad_responsable_id=demanda.entidad_responsable_id, asignado_at=ahora(),
        estado=EstadoCompromiso.pendiente, origen=Origen.manual, calidad=Calidad.validado,
    )  # fmt: skip
    session.add(k)
    await session.flush()
    if k.entidad_responsable_id:
        await alertar_asignado(session, caso, "compromiso", k.id, k.entidad_responsable_id)
    return k


async def descartar(session: AsyncSession, demanda: Demanda, respuesta_id=None) -> None:
    """Drop the demand's fulfilment commitments when none has started; 409 otherwise. The
    promise commitment of any reply other than `respuesta_id` is not this reply's to drop."""
    ajenas = {
        ev["promesa_compromiso_id"]
        for ev in await session.scalars(
            select(Respuesta.evaluacion).where(
                Respuesta.demanda_id == demanda.id, Respuesta.id != respuesta_id,
                Respuesta.evaluacion["promesa_compromiso_id"].astext.is_not(None),
            )
        )
    }  # fmt: skip
    todas = await session.scalars(_de_cumplimiento(demanda.id))
    comps = [k for k in todas if str(k.id) not in ajenas]
    for k in comps:
        if await _empezado(session, k):
            await session.rollback()
            raise EvaluacionError(409, EN_CURSO)
    for k in comps:
        await session.execute(delete(Alerta).where(Alerta.objeto_id == k.id))
        await session.delete(k)
    await _desvincular_actas(session, demanda)
    await session.flush()


EN_CURSO = "La demanda ya tiene un compromiso de cumplimiento en curso."


async def _empezado(session: AsyncSession, k: Compromiso) -> bool:
    return k.estado != EstadoCompromiso.pendiente or bool(
        await session.scalar(select(exists().where(Respuesta.compromiso_id == k.id)))
    )


async def soltar_promesa(session: AsyncSession, compromiso_id) -> None:
    """The promise commitment of a reply that goes away goes with it, by `descartar`'s rule:
    409 once it started (the caller rolls back)."""
    k = await session.get(Compromiso, compromiso_id)
    if k is None:
        return
    if await _empezado(session, k):
        raise EvaluacionError(409, EN_CURSO)
    await session.execute(delete(Alerta).where(Alerta.objeto_id == k.id))
    await session.delete(k)
    await session.flush()


async def _desvincular_actas(session: AsyncSession, demanda: Demanda) -> None:
    """The acta commitments that answered the demand stay in their acta, unlinked."""
    for k in await session.scalars(
        _vinculados(demanda.id)
        .join(Acuerdo, Acuerdo.id == Compromiso.acuerdo_id)
        .where(Acuerdo.es_cumplimiento.is_(False))
    ):
        k.demanda_id = None


async def soltar_sin_empezar(session: AsyncSession, demanda: Demanda) -> None:
    """The demand closed on the spot: drop its pending fulfilment commitments with no responses
    (a promise or the remaining work); started ones stay."""
    for k in await session.scalars(_de_cumplimiento(demanda.id)):
        if not await _empezado(session, k):
            await session.execute(delete(Alerta).where(Alerta.objeto_id == k.id))
            await session.delete(k)
    await session.flush()


def _vinculados(demanda_id):
    """Every commitment that fulfils the demand: its fulfilment ones and the acta ones (E12)."""
    return select(Compromiso).where(Compromiso.demanda_id == demanda_id)


async def vincular_acta(session: AsyncSession, caso: Caso, demanda: Demanda, compromiso_id):
    """E12 (Álvaro, 05/11/2026): an acta commitment of the case answers the demand; the demand
    is atendida, or cumplida if the commitment is already done. 422 for any other commitment."""
    k = await session.scalar(
        select(Compromiso)
        .join(Acuerdo, Acuerdo.id == Compromiso.acuerdo_id)
        .where(
            Compromiso.id == compromiso_id,
            Acuerdo.caso_id == caso.id,
            Acuerdo.es_cumplimiento.is_(False),
        )
        .with_for_update(of=Compromiso, key_share=True)
    )
    if k is None:
        raise EvaluacionError(422, "El compromiso no es de un acta de este caso.")
    k.demanda_id = demanda.id
    if k.estado == EstadoCompromiso.cumplido:
        demanda.estado, demanda.fecha_atencion = EstadoDemanda.cumplida, hoy_la_paz()
    else:
        demanda.estado = EstadoDemanda.atendida
    await session.flush()


async def _demanda_de(session, k: Compromiso) -> Demanda | None:
    if k.demanda_id is None:
        return None
    return await session.get(Demanda, k.demanda_id, with_for_update={"key_share": True})


async def cerrar_demanda(session: AsyncSession, k: Compromiso) -> None:
    """After a fulfilment commitment is done: the demand is `cumplida` once none is left open."""
    d = await _demanda_de(session, k)
    # incumplida: reopened by a reactivation through this fulfilment commitment.
    if d is None or d.estado not in (EstadoDemanda.atendida, EstadoDemanda.incumplida):
        return
    abiertos = await session.scalar(
        select(
            exists().where(
                Compromiso.id.in_(_vinculados(d.id).with_only_columns(Compromiso.id)),
                Compromiso.id != k.id,
                Compromiso.estado != EstadoCompromiso.cumplido,
            )
        )
    )
    if not abiertos:
        d.estado, d.fecha_atencion = EstadoDemanda.cumplida, hoy_la_paz()


async def reabrir_demanda(session: AsyncSession, k: Compromiso) -> None:
    """A fulfilment commitment reopened: its `cumplida` demand is `atendida` again."""
    k.evidencia_documento_id = None
    d = await _demanda_de(session, k)
    if d is not None and d.estado == EstadoDemanda.cumplida:
        d.estado, d.fecha_atencion = EstadoDemanda.atendida, None


async def cumplir(session: AsyncSession, user: Usuario, compromiso_id, documento_id) -> dict:
    caso_id = await session.scalar(
        select(Acuerdo.caso_id)
        .join(Compromiso, Compromiso.acuerdo_id == Acuerdo.id)
        .where(Compromiso.id == compromiso_id)
    )
    caso = await session.scalar(
        filtrar_casos(select(Caso).where(Caso.id == caso_id), user).with_for_update(
            of=Caso, key_share=True
        )
    )
    if caso is None:
        raise EvaluacionError(404, "Compromiso no encontrado.")
    k = await session.get(Compromiso, compromiso_id, with_for_update={"key_share": True})
    await exigir_propio(session, user, k)
    _no_cerrado(caso)  # a closed case is read-only (B2-08)
    if k.estado == EstadoCompromiso.cumplido:
        raise EvaluacionError(409, "El compromiso ya está cumplido.")
    if documento_id is not None and not await session.scalar(
        select(
            exists().where(
                CasoDocumento.caso_id == caso.id, CasoDocumento.documento_id == documento_id
            )
        )
    ):
        raise EvaluacionError(422, "El documento no pertenece al caso.")
    k.estado, k.evidencia_documento_id = EstadoCompromiso.cumplido, documento_id
    await session.flush()
    await cerrar_demanda(session, k)
    await session.flush()
    await recalcular_estado(session, caso.id)
    out = {"item_estado": k.estado.value, "caso_estado": caso.estado}
    await session.commit()
    return out
