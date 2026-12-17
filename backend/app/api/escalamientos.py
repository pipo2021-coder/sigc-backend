import uuid

from fastapi import APIRouter, Depends
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.agents.llm import contactos_para
from app.api.deps import filtrar_casos, require_permission
from app.core.dates import LA_PAZ
from app.core.db import get_session
from app.models import (
    Cargo,
    Caso,
    Compromiso,
    Demanda,
    Entidad,
    Escalamiento,
    Evento,
    Respuesta,
    Usuario,
)
from app.schemas.escalamiento import AtenderIn
from app.services import escalamiento as svc

router = APIRouter(tags=["escalamientos"])
atiende = require_permission("atender_escalamiento")
valida = require_permission("validar")


def _out(e: Escalamiento, cargo: str | None) -> dict:
    # No cargo contact here: the list is for every role that attends (rule 3).
    return {
        "id": str(e.id),
        "caso_id": str(e.caso_id),
        "objeto_tipo": e.objeto_tipo,
        "motivo": e.motivo.value,
        "escalon": e.escalon,
        "cargo": cargo,
        "iniciado_at": e.iniciado_at,
        "ultimo_aviso_at": e.ultimo_aviso_at,
        "atendido_at": e.atendido_at,
        "resuelto_at": e.resuelto_at,
        "tope_desde": e.tope_desde,
        "ultimo_recordatorio_at": e.ultimo_recordatorio_at,
    }


async def _puntos(session: AsyncSession, escs: list[Escalamiento]) -> dict:
    """Item each escalation is about, in two queries; case-level ones have none."""
    ids = {
        t: [e.objeto_id for e in escs if e.objeto_tipo == t]
        for t in ("demanda", "compromiso", "evento", "respuesta")
    }
    # An incomplete-reply escalation is about the reply's point.
    de_respuesta = {}
    if ids["respuesta"]:
        filas = await session.execute(
            select(Respuesta.id, Respuesta.demanda_id, Respuesta.compromiso_id).where(
                Respuesta.id.in_(ids["respuesta"])
            )
        )
        for r_id, demanda_id, compromiso_id in filas:
            de_respuesta[r_id] = demanda_id or compromiso_id
            ids["demanda" if demanda_id else "compromiso"].append(demanda_id or compromiso_id)
    puntos = {}
    if ids["demanda"]:
        for d in await session.scalars(select(Demanda).where(Demanda.id.in_(ids["demanda"]))):
            puntos[d.id] = {"tipo": "demanda", "numero": d.numero, "texto": d.texto}
    if ids["compromiso"]:
        for c in await session.scalars(
            select(Compromiso).where(Compromiso.id.in_(ids["compromiso"]))
        ):
            puntos[c.id] = {"tipo": "compromiso", "numero": None, "texto": c.texto}
    if ids["evento"]:
        for ev in await session.scalars(select(Evento).where(Evento.id.in_(ids["evento"]))):
            puntos[ev.id] = {
                "tipo": "evento",
                "numero": None,
                "texto": None,
                "evento": {
                    "tipo": ev.tipo_evento_id,
                    "inicio": (
                        ev.inicio.astimezone(LA_PAZ).date().isoformat() if ev.inicio else None
                    ),
                },
            }
    for r_id, item_id in de_respuesta.items():
        puntos[r_id] = puntos.get(item_id)
    return puntos


@router.get("/escalamientos")
async def listar(
    abiertos: bool = False,
    caso_id: uuid.UUID | None = None,
    session: AsyncSession = Depends(get_session),
    user: Usuario = Depends(atiende),
):
    stmt = (
        # At the entity rung there is no cargo yet: the entity's name stands in.
        select(Escalamiento, func.coalesce(Cargo.nombre, Entidad.nombre))
        .join(Caso, Caso.id == Escalamiento.caso_id)
        .outerjoin(Cargo, Cargo.id == Escalamiento.cargo_id)
        .outerjoin(Entidad, Entidad.id == Escalamiento.entidad_id)
        .order_by(Escalamiento.iniciado_at.desc())
    )
    stmt = filtrar_casos(stmt, user)
    if abiertos:
        stmt = stmt.where(Escalamiento.resuelto_at.is_(None))
    if caso_id:
        stmt = stmt.where(Escalamiento.caso_id == caso_id)
    filas = (await session.execute(stmt)).all()
    puntos = await _puntos(session, [e for e, _ in filas])
    # Names only (no contacts): who was told so far and, at the top, which cargo that is.
    avisados = {uuid.UUID(i) for e, _ in filas for i in e.avisados or []}
    nombres = dict(
        (await session.execute(select(Cargo.id, Cargo.nombre).where(Cargo.id.in_(avisados)))).all()
        if avisados
        else []
    )
    out = []
    for e, nombre in filas:
        sube_el, sube_a = await svc.proximo(session, e) if e.resuelto_at is None else (None, None)
        dichos = [nombres[uuid.UUID(i)] for i in e.avisados or [] if uuid.UUID(i) in nombres]
        out.append(
            _out(e, nombre)
            | {
                "sube_el": sube_el,
                "sube_a": sube_a,
                "punto": puntos.get(e.objeto_id),
                "avisados": dichos,
                "cargo_tope": dichos[-1] if e.tope_desde and dichos else None,
            }
        )
    return contactos_para(user.rol, out)  # rule 3 (B2-01): the point's text


@router.post("/escalamientos/{esc_id}/atender")
async def atender(
    esc_id: uuid.UUID,
    data: AtenderIn,
    session: AsyncSession = Depends(get_session),
    user: Usuario = Depends(atiende),
):
    esc = await svc.atender(session, esc_id, user, data.situacion)
    cargo = await session.get(Cargo, esc.cargo_id) if esc.cargo_id else None
    out = _out(esc, cargo.nombre if cargo else None)
    await session.commit()
    return out


@router.post("/escalamientos/{esc_id}/resolver")
async def resolver(
    esc_id: uuid.UUID,
    session: AsyncSession = Depends(get_session),
    user: Usuario = Depends(valida),
):
    """Close an event escalation by hand (admin/analista); the notified cargos get the closing
    aviso."""
    esc = await svc.resolver_evento(session, esc_id, user)
    cargo = await session.get(Cargo, esc.cargo_id) if esc.cargo_id else None
    out = _out(esc, cargo.nombre if cargo else None)
    await session.commit()
    return out
