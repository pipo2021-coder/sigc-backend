"""Manual edits of an approved case and its actors (organizations only, (project rule)."""

from fastapi import HTTPException
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import filtrar_casos
from app.models import (
    Acuerdo,
    Caso,
    CasoDocumento,
    Compromiso,
    Demanda,
    Fase,
    Municipio,
    Sector,
    Tendencia,
    Usuario,
)
from app.models.base import Alcance, Calidad, Origen
from app.services import riesgo_cola
from app.services.consultas import validar_catalogo
from app.services.estados import acuerdo_registrado
from app.services.riesgo import recalcular_riesgo

CATALOGOS = {
    "sector_id": ("sector", Sector.codigo),
    "fase": ("fase", Fase.codigo),
    "tendencia": ("tendencia", Tendencia.codigo),
}


async def editar_caso(session: AsyncSession, user: Usuario, caso: Caso, cambios: dict) -> Caso:
    await _bloquear(session, caso)  # so the risk recalculation can't overwrite a concurrent one
    _no_cerrado(caso)
    for campo, (nombre, col) in CATALOGOS.items():
        if cambios.get(campo) is not None:
            await validar_catalogo(session, nombre, col, cambios[campo])
    municipio = cambios.get("municipio_ine", caso.municipio_ine)
    if municipio is not None and await session.get(Municipio, municipio) is None:
        raise HTTPException(422, "Valor de municipio desconocido.")
    if cambios.get("alcance", caso.alcance) == Alcance.municipal and not municipio:
        raise HTTPException(422, "Un caso de alcance municipal necesita su municipio del INE.")

    reales = {k: v for k, v in cambios.items() if getattr(caso, k) != v}
    for k, v in reales.items():
        setattr(caso, k, v)
    if reales:
        caso.calidad = Calidad.validado
        with session.no_autoflush:  # one audit row for the edit and the risk it moves
            await recalcular_riesgo(session, caso)
            riesgo_cola.marcar(session, caso.id)
        await session.commit()
    return caso


_MANUAL = {"origen": Origen.manual, "calidad": Calidad.validado}


async def _bloquear(session: AsyncSession, caso: Caso) -> None:
    # Same lock as asignacion._cargar: case first, then item.
    await session.refresh(caso, with_for_update={"key_share": True})


MSJ_CUMPLIMIENTO = "El compromiso de cumplimiento se gestiona desde la evaluación de la demanda."


def _no_vigilancia(caso: Caso) -> None:
    if caso.estado == "vigilancia":
        raise HTTPException(409, "El caso está en vigilancia: regístrelo como reactivación.")


def _no_cerrado(caso: Caso) -> None:
    if caso.estado == "cerrado":
        raise HTTPException(409, "El caso está cerrado.")


async def siguiente_numero(session: AsyncSession, caso: Caso) -> int:
    """Next demanda number of the case; the caller must hold the case row lock."""
    ultimo = await session.scalar(
        select(func.max(Demanda.numero)).where(Demanda.caso_id == caso.id)
    )
    return (ultimo or 0) + 1


async def _validar_demanda_del_caso(session: AsyncSession, caso_id, demanda_id) -> None:
    if demanda_id is not None and not await session.scalar(
        select(Demanda.id).where(Demanda.id == demanda_id, Demanda.caso_id == caso_id)
    ):
        raise HTTPException(422, "La demanda no pertenece al caso.")


async def agregar_demanda(session: AsyncSession, caso: Caso, datos: dict) -> Demanda:
    if datos.get("sector_id") is not None:
        await validar_catalogo(session, "sector", Sector.codigo, datos["sector_id"])
    await _bloquear(session, caso)
    _no_cerrado(caso)
    _no_vigilancia(caso)
    demanda = Demanda(
        caso_id=caso.id, numero=await siguiente_numero(session, caso), **datos, **_MANUAL
    )
    session.add(demanda)
    await recalcular_riesgo(session, caso)  # caso already locked by _bloquear
    riesgo_cola.marcar(session, caso.id)
    from app.services.asignacion import asignar_demandas_nuevas  # noqa: PLC0415 (cycle)

    await asignar_demandas_nuevas(session, caso)
    await session.commit()
    return demanda


async def editar_demanda(
    session: AsyncSession, user: Usuario, demanda_id, cambios: dict
) -> Demanda:
    demanda = await session.scalar(
        filtrar_casos(select(Demanda).join(Caso, Caso.id == Demanda.caso_id), user).where(
            Demanda.id == demanda_id
        )
    )
    if demanda is None:
        raise HTTPException(404, "Demanda no encontrada.")
    if cambios.get("sector_id") is not None:
        await validar_catalogo(session, "sector", Sector.codigo, cambios["sector_id"])
    # Case lock before touching the item (order caso -> item, as everywhere else).
    caso = await session.get(Caso, demanda.caso_id)
    await _bloquear(session, caso)
    _no_cerrado(caso)
    for k, v in cambios.items():
        setattr(demanda, k, v)
    demanda.calidad = Calidad.validado
    await recalcular_riesgo(session, caso)
    riesgo_cola.marcar(session, caso.id)
    await session.commit()
    return demanda


async def agregar_acuerdo(session: AsyncSession, caso: Caso, datos: dict) -> Acuerdo:
    doc = datos.get("documento_id")
    if doc is not None and not await session.scalar(
        select(CasoDocumento.id).where(
            CasoDocumento.caso_id == caso.id, CasoDocumento.documento_id == doc
        )
    ):
        raise HTTPException(422, "El documento no pertenece al caso.")
    await _bloquear(session, caso)
    _no_cerrado(caso)
    acuerdo = Acuerdo(caso_id=caso.id, **datos, **_MANUAL)
    session.add(acuerdo)
    acuerdo_registrado(caso)
    await session.commit()
    return acuerdo


async def _compromiso_acuerdo(session: AsyncSession, user: Usuario, compromiso_id):
    fila = (
        await session.execute(
            filtrar_casos(
                select(Compromiso, Caso)
                .join(Acuerdo, Acuerdo.id == Compromiso.acuerdo_id)
                .join(Caso, Caso.id == Acuerdo.caso_id),
                user,
            ).where(Compromiso.id == compromiso_id)
        )
    ).first()
    if fila is None:
        raise HTTPException(404, "Compromiso no encontrado.")
    return fila


async def agregar_compromiso(
    session: AsyncSession, user: Usuario, acuerdo_id, datos: dict
) -> Compromiso:
    acuerdo = await session.scalar(
        filtrar_casos(select(Acuerdo).join(Caso, Caso.id == Acuerdo.caso_id), user).where(
            Acuerdo.id == acuerdo_id
        )
    )
    if acuerdo is None:
        raise HTTPException(404, "Acuerdo no encontrado.")
    if acuerdo.es_cumplimiento:
        raise HTTPException(409, MSJ_CUMPLIMIENTO)
    caso = await session.get(Caso, acuerdo.caso_id)
    await _validar_demanda_del_caso(session, caso.id, datos.get("demanda_id"))
    await _bloquear(session, caso)
    _no_cerrado(caso)
    _no_vigilancia(caso)
    compromiso = Compromiso(acuerdo_id=acuerdo.id, **datos, **_MANUAL)
    session.add(compromiso)
    await recalcular_riesgo(session, caso)
    riesgo_cola.marcar(session, caso.id)
    await session.commit()
    return compromiso


async def editar_compromiso(
    session: AsyncSession, user: Usuario, compromiso_id, cambios: dict
) -> Compromiso:
    compromiso, caso = await _compromiso_acuerdo(session, user, compromiso_id)
    if "demanda_id" in cambios and await session.scalar(
        select(Acuerdo.es_cumplimiento).where(Acuerdo.id == compromiso.acuerdo_id)
    ):
        raise HTTPException(409, MSJ_CUMPLIMIENTO)
    await _validar_demanda_del_caso(session, caso.id, cambios.get("demanda_id"))
    await _bloquear(session, caso)
    _no_cerrado(caso)
    for k, v in cambios.items():
        setattr(compromiso, k, v)
    compromiso.calidad = Calidad.validado
    await recalcular_riesgo(session, caso)
    riesgo_cola.marcar(session, caso.id)
    await session.commit()
    return compromiso


async def editar_acuerdo(
    session: AsyncSession, user: Usuario, acuerdo_id, cambios: dict
) -> Acuerdo:
    acuerdo = await session.scalar(
        filtrar_casos(select(Acuerdo).join(Caso, Caso.id == Acuerdo.caso_id), user).where(
            Acuerdo.id == acuerdo_id
        )
    )
    if acuerdo is None:
        raise HTTPException(404, "Acuerdo no encontrado.")
    if acuerdo.es_cumplimiento:
        raise HTTPException(409, MSJ_CUMPLIMIENTO)
    _no_cerrado(await session.get(Caso, acuerdo.caso_id))
    if "fecha_firma" in cambios and cambios["fecha_firma"] is None:
        raise HTTPException(422, "La fecha de firma no puede quedar vacía.")
    doc = cambios.get("documento_id")
    if doc is not None and not await session.scalar(
        select(CasoDocumento.id).where(
            CasoDocumento.caso_id == acuerdo.caso_id, CasoDocumento.documento_id == doc
        )
    ):
        raise HTTPException(422, "El documento no pertenece al caso.")
    for k, v in cambios.items():
        setattr(acuerdo, k, v)
    acuerdo.calidad = Calidad.validado
    await session.commit()
    return acuerdo
