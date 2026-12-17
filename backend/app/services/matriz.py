"""Matriz de conflictividad: which phase / trend in force the AI put and nobody reviewed
(B4-52, rule 7). Read from the audit trail, as the ficha does for the unit of a point.

The matrix loads every case, so everything here runs in batch: a fixed number of queries
whatever the number of cases (review round of block 4)."""

import uuid

from sqlalchemy import Text, cast, func, select
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import Auditoria, Caso, Propuesta, Seguimiento, Usuario
from app.models.aprendizaje import MuestraRevision
from app.models.base import Origen
from app.models.propuesta import EstadoPropuesta
from app.services.aprobacion_automatica import CONFIRMAR_APLICADO, SISTEMA_EMAIL
from app.services.reversion import MARCA

CAMPOS = ("fase", "tendencia")


async def puesto_por_ia(session: AsyncSession, casos: list[Caso]) -> dict[uuid.UUID, dict]:
    """Per case and field: True when the value in force was written by the system user and no
    person has reviewed it since (changed it, confirmed the proposal that applied it, or
    reported the same value in a follow-up of their own)."""
    out = {c.id: dict.fromkeys(CAMPOS, False) for c in casos}
    sistema = await session.scalar(
        select(Usuario.id).where(func.lower(Usuario.email) == SISTEMA_EMAIL)
    )
    if sistema is None or not casos:
        return out
    por_id = {str(c.id): c for c in casos}
    # (case, field) -> (audit row id, its date): the latest row that put the field, when it is
    # the system's. One query per field.
    del_sistema: dict[tuple[uuid.UUID, str], tuple[uuid.UUID, object]] = {}
    for campo in CAMPOS:
        ids = [i for i, c in por_id.items() if getattr(c, campo) is not None]
        if not ids:
            continue
        filas = await session.execute(
            select(Auditoria.objeto_id, Auditoria.id, Auditoria.usuario_id, Auditoria.fecha)
            .distinct(Auditoria.objeto_id)
            .where(
                Auditoria.objeto_tipo == "caso",
                Auditoria.objeto_id.in_(ids),
                Auditoria.accion.in_(("crear", "actualizar")),
                Auditoria.despues[campo].astext.is_distinct_from(Auditoria.antes[campo].astext),
            )
            .order_by(Auditoria.objeto_id, Auditoria.fecha.desc(), Auditoria.id.desc())
        )
        for objeto_id, fila_id, usuario_id, fecha in filas:
            if usuario_id == sistema:
                del_sistema[(por_id[objeto_id].id, campo)] = (fila_id, fecha)
    if not del_sistema:
        return out
    confirmadas = await _filas_confirmadas(
        session, {fila for fila, _ in del_sistema.values()}, sistema
    )
    repetidos = await _repetidos_por_persona(session, {c for c, _ in del_sistema}, sistema)
    for (caso_id, campo), (fila_id, fecha) in del_sistema.items():
        valor = getattr(por_id[str(caso_id)], campo)
        revisado = fila_id in confirmadas or any(
            v == valor and creado > fecha for v, creado in repetidos.get((caso_id, campo), ())
        )
        out[caso_id][campo] = not revisado
    return out


async def _filas_confirmadas(session: AsyncSession, filas: set, sistema) -> set:
    """Of those audit rows, the ones written by a proposal a person validated afterwards: their
    confirmation, a sample they judged right, or their own decision on it (the rules of
    `aprobacion_automatica.validado_por`, here for many proposals at once)."""
    textos = [str(f) for f in filas]
    # the system-approval marks that list any of the rows (the system writes them: its index)
    marcas = await session.execute(
        select(Auditoria.objeto_id, Auditoria.despues["auditoria"]).where(
            Auditoria.usuario_id == sistema,
            Auditoria.accion == MARCA,
            Auditoria.objeto_tipo == "propuesta",
            Auditoria.despues["auditoria"].has_any(cast(textos, ARRAY(Text))),
        )
    )
    de_propuesta: dict[uuid.UUID, set[str]] = {}
    for propuesta_id, lista in marcas:
        de_propuesta.setdefault(uuid.UUID(propuesta_id), set()).update(lista)
    if not de_propuesta:
        return set()
    ids = list(de_propuesta)
    validadas = set(
        await session.scalars(
            select(Propuesta.id).where(
                Propuesta.id.in_(ids),
                Propuesta.estado.in_((EstadoPropuesta.aprobada, EstadoPropuesta.corregida)),
                Propuesta.revisor_id.is_not(None),
                Propuesta.revisor_id != sistema,
            )
        )
    )
    validadas |= {
        uuid.UUID(i)
        for i in await session.scalars(
            select(Auditoria.objeto_id).where(
                Auditoria.accion == CONFIRMAR_APLICADO,
                Auditoria.objeto_tipo == "propuesta",
                Auditoria.objeto_id.in_([str(i) for i in ids]),
                Auditoria.usuario_id.is_not(None),
            )
        )
    }
    validadas |= set(
        await session.scalars(
            select(MuestraRevision.propuesta_id)
            .join(Propuesta, Propuesta.id == MuestraRevision.propuesta_id)
            .where(
                MuestraRevision.propuesta_id.in_(ids),
                Propuesta.estado == EstadoPropuesta.aprobada,
                MuestraRevision.revisada,
                MuestraRevision.acierto.is_(True),
                MuestraRevision.revisor_id.is_not(None),
                MuestraRevision.revisor_id != sistema,
            )
        )
    )
    return {uuid.UUID(f) for p in validadas for f in de_propuesta[p]} & filas


async def _repetidos_por_persona(session: AsyncSession, casos: set, sistema) -> dict:
    """(case, field) -> [(value, when)] reported by a person in a follow-up of their own."""
    filas = await session.execute(
        select(
            Seguimiento.caso_id, Seguimiento.fase, Seguimiento.tendencia, Seguimiento.created_at
        ).where(
            Seguimiento.caso_id.in_(casos),
            Seguimiento.origen == Origen.manual,
            Seguimiento.autor_id.is_not(None),
            Seguimiento.autor_id != sistema,
        )
    )
    out: dict = {}
    for caso_id, fase, tendencia, creado in filas:
        for campo, valor in (("fase", fase), ("tendencia", tendencia)):
            if valor is not None:
                out.setdefault((caso_id, campo), []).append((valor, creado))
    return out
