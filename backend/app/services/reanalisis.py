"""Catch-up for cases that entered SIGC before an agent existed (e.g. the SIMAT migration).

New cases trigger competence and evaluation by events (an assignment, a new response); cases
approved in bulk never fire those, so `pendientes` lists what is still unanalysed. Every agent
keeps proposing only: nothing here writes business data (project rule).
"""

import uuid
from datetime import date

from sqlalchemy import exists, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.agents.deadlines.agent import _COMPROMISO_ABIERTO, _DEMANDA_ABIERTA
from app.models import Acuerdo, Caso, Compromiso, Demanda, Propuesta, Respuesta, Seguimiento

_CASO_ACTIVO = Caso.estado.not_in(("cerrado", "vigilancia"))


def _sin_propuesta(agente: str, objeto_id):
    # Any earlier proposal, even a rejected one, means a human already answered; a historical
    # one was only measured.
    return ~exists().where(
        Propuesta.agente == agente,
        Propuesta.objeto_id == objeto_id,
        Propuesta.historica.is_(False),
    )


async def pendientes(session: AsyncSession) -> dict[str, list[uuid.UUID]]:
    competencia = await session.scalars(
        select(Demanda.id)
        .join(Caso, Caso.id == Demanda.caso_id)
        .where(
            _CASO_ACTIVO,
            Demanda.estado.in_(_DEMANDA_ABIERTA),
            Demanda.cargo_competente_id.is_(None),
            ~Demanda.fuera_de_competencia,
            _sin_propuesta("competencia", Demanda.id),
        )
    )
    caso_de_la_respuesta = func.coalesce(
        select(Demanda.caso_id).where(Demanda.id == Respuesta.demanda_id).scalar_subquery(),
        select(Acuerdo.caso_id)
        .join(Compromiso, Compromiso.acuerdo_id == Acuerdo.id)
        .where(Compromiso.id == Respuesta.compromiso_id)
        .scalar_subquery(),
    )
    evaluador = await session.scalars(
        select(Respuesta.id)
        .join(Caso, Caso.id == caso_de_la_respuesta)
        .where(
            _CASO_ACTIVO,
            Respuesta.evaluacion.is_(None),
            # Without a document the agent has nothing to read and proposes nothing.
            or_(Respuesta.documento_id.is_not(None), Respuesta.codice_documento_id.is_not(None)),
            _sin_propuesta("evaluador", Respuesta.id),
        )
    )
    return {"competencia": list(competencia), "evaluador": list(evaluador)}


async def casos_viejos(session: AsyncSession, hoy: date) -> list[dict]:
    """Every open demand and commitment of an active case: deadline, last response and last
    follow-up, unanswered first and oldest deadline first. For a one-off human review."""
    seguimiento = dict(
        (
            await session.execute(
                select(Seguimiento.caso_id, func.max(Seguimiento.fecha)).group_by(
                    Seguimiento.caso_id
                )
            )
        ).all()
    )

    def ultima(col):
        return select(func.max(Respuesta.fecha)).where(col).correlate_except(Respuesta)

    demandas = select(
        Caso.id, Caso.codigo, Caso.titulo, Demanda.id, Demanda.texto, Demanda.plazo,
        ultima(Respuesta.demanda_id == Demanda.id).scalar_subquery(),
        exists().where(Respuesta.demanda_id == Demanda.id),
    ).join(Caso, Caso.id == Demanda.caso_id).where(
        _CASO_ACTIVO, Demanda.estado.in_(_DEMANDA_ABIERTA)
    )  # fmt: skip
    compromisos = (
        select(
            Caso.id, Caso.codigo, Caso.titulo, Compromiso.id, Compromiso.texto,
            Compromiso.fecha_limite,
            ultima(Respuesta.compromiso_id == Compromiso.id).scalar_subquery(),
            exists().where(Respuesta.compromiso_id == Compromiso.id),
        )
        .join(Acuerdo, Acuerdo.id == Compromiso.acuerdo_id)
        .join(Caso, Caso.id == Acuerdo.caso_id)
        .where(_CASO_ACTIVO, Compromiso.estado.in_(_COMPROMISO_ABIERTO))
    )  # fmt: skip
    filas = []
    for tipo, q in (("demanda", demandas), ("compromiso", compromisos)):
        for caso_id, codigo, titulo, oid, texto, plazo, resp, tiene in await session.execute(q):
            ult_seg = seguimiento.get(caso_id)
            filas.append(
                {
                    "caso": codigo,
                    "titulo": titulo,
                    "tipo": tipo,
                    "objeto_id": str(oid),
                    "texto": (texto or "")[:200],
                    "plazo": plazo.isoformat() if plazo else None,
                    "dias_vencido": (hoy - plazo).days if plazo else None,  # < 0: days left
                    "tiene_respuesta": bool(tiene),
                    "ultima_respuesta": resp.isoformat() if resp else None,
                    "ultimo_seguimiento": ult_seg.isoformat() if ult_seg else None,
                }
            )
    filas.sort(key=lambda f: (f["tiene_respuesta"], f["plazo"] is None, f["plazo"] or ""))
    return filas
