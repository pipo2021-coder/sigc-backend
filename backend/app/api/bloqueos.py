"""Road blockades: list, register (with or without a case), edit, link to a case."""

import uuid

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.agents.llm import contactos_para
from app.api.casos import _visible
from app.api.deps import get_current_user, require_permission
from app.core.dates import hoy_la_paz
from app.core.db import get_session
from app.core.memo import memo
from app.core.permissions import puede
from app.models import Evento, Usuario
from app.models.base import Rol
from app.schemas.seguimiento import BloqueoEdit, BloqueoIn, SigueIn
from app.services import bloqueos
from app.services import seguimiento as svc

router = APIRouter(prefix="/bloqueos", tags=["bloqueos"])

LEVANTADOS_TTL_S = 60


async def _propio(session: AsyncSession, evento_id: uuid.UUID, user: Usuario) -> Evento:
    e = await session.scalar(
        bloqueos.alcance(select(Evento), user).where(
            Evento.id == evento_id, Evento.tipo_evento_id == bloqueos.TIPO
        )
    )
    if e is None:
        raise HTTPException(404, "Bloqueo no encontrado.")
    return e


@router.get("")
async def listar(
    levantados: bool = False,
    session: AsyncSession = Depends(get_session),
    user: Usuario = Depends(get_current_user),
):
    hoy = hoy_la_paz()
    con_fuentes = puede(user.rol, "validar")

    async def armar():
        eventos = await bloqueos.listar(session, user, levantados)
        return await bloqueos.vistas(session, eventos, hoy, con_fuentes=con_fuentes)

    if (
        not levantados
    ):  # the working list stays live; only the 30-day map layer is slow and read-mostly
        return contactos_para(user.rol, await armar())
    unidad = user.entidad_id if user.rol == Rol.entidad else None
    datos = await memo(
        ("levantados", user.institucion_id, user.rol, unidad, con_fuentes, hoy),
        LEVANTADOS_TTL_S,
        armar,
    )
    return contactos_para(user.rol, datos)  # rule 3 (B2-01): case description, press quotes


@router.get("/{evento_id}")
async def detalle(
    evento_id: uuid.UUID,
    session: AsyncSession = Depends(get_session),
    user: Usuario = Depends(get_current_user),
):
    e = await _propio(session, evento_id, user)
    vista = await bloqueos.vista(session, e, hoy_la_paz(), con_fuentes=puede(user.rol, "validar"))
    return contactos_para(user.rol, vista)


@router.get("/{evento_id}/impacto")
async def impacto(
    evento_id: uuid.UUID,
    session: AsyncSession = Depends(get_session),
    user: Usuario = Depends(get_current_user),
):
    e = await _propio(session, evento_id, user)
    return contactos_para(user.rol, await bloqueos.impacto_detalle(session, e, hoy_la_paz()))


@router.post("", status_code=201)
async def crear(
    body: BloqueoIn,
    session: AsyncSession = Depends(get_session),
    user: Usuario = Depends(require_permission("registrar")),
):
    caso = await _visible(session, body.caso_id, user) if body.caso_id else None
    e = await svc.registrar_evento(session, user, caso, body)
    await session.commit()
    return await bloqueos.vista(session, e, hoy_la_paz(), con_fuentes=puede(user.rol, "validar"))


@router.patch("/{evento_id}")
async def editar(
    evento_id: uuid.UUID,
    body: BloqueoEdit,
    session: AsyncSession = Depends(get_session),
    user: Usuario = Depends(require_permission("registrar")),
):
    e = await _propio(session, evento_id, user)
    cambios = body.model_dump(exclude_unset=True)
    vinculado = None
    if "caso_id" in cambios:
        nuevo = cambios.pop("caso_id")
        if nuevo is not None:
            caso = await _visible(session, nuevo, user)
            if e.caso_id != caso.id:  # from none or from another case
                vinculado = caso
            e.caso_id = caso.id
        else:
            e.caso_id = None
    if cambios.get("estado") in ("activo", "intermitente"):  # also when only the state moves
        svc.validar_inicio(cambios["estado"], cambios.get("inicio") or e.inicio, existente=True)
    await svc.editar_evento(session, e, cambios)
    if vinculado is not None:  # same effects as registering it from the case
        await svc.efectos_de_caso(session, vinculado, e)
    await session.commit()
    return await bloqueos.vista(session, e, hoy_la_paz(), con_fuentes=puede(user.rol, "validar"))


@router.post("/{evento_id}/sigue")
async def sigue(
    evento_id: uuid.UUID,
    body: SigueIn,
    session: AsyncSession = Depends(get_session),
    user: Usuario = Depends(require_permission("registrar")),
):
    """Answer to "is the blockade still on?": yes restarts the count of days without news, no
    lifts it now (B3-36)."""
    e = await _propio(session, evento_id, user)
    if e.estado not in bloqueos.VIVOS or e.fusionado_en_id is not None:
        raise HTTPException(409, "El bloqueo ya no está activo.")
    await bloqueos.responder_sigue(session, e, body.sigue)
    await session.commit()
    return await bloqueos.vista(session, e, hoy_la_paz(), con_fuentes=puede(user.rol, "validar"))
