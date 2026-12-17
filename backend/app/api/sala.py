"""Crisis room: shared state of the three TV screens, edited from the control page.

Every read blanks contacts in its free texts whoever asks: TVs are seen by anyone (rule 3)."""

import uuid

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.ext.asyncio import AsyncSession

from app.agents.llm import quitar_contactos_de
from app.api.deps import get_current_user, require_permission
from app.core.dates import ahora, hoy_la_paz
from app.core.db import get_session
from app.core.permissions import puede
from app.models import Usuario
from app.models.base import Rol
from app.schemas.sala import EstadoSala
from app.services import sala, tablero_diario

router = APIRouter(prefix="/sala", tags=["sala"])


@router.get("")
async def leer(
    session: AsyncSession = Depends(get_session),
    user: Usuario = Depends(get_current_user),
):
    return await sala.leer(session, user.institucion_id)


@router.put("")
async def escribir(
    estado: EstadoSala,
    session: AsyncSession = Depends(get_session),
    user: Usuario = Depends(require_permission("controlar_sala")),
):
    return await sala.escribir(session, user, estado)


@router.patch("")
async def parchar(
    parche: dict,
    session: AsyncSession = Depends(get_session),
    user: Usuario = Depends(require_permission("controlar_sala")),
):
    """Partial write: only the keys sent change (B4-65). `PUT` stays for pages still open with
    the previous frontend."""
    return await sala.parchar(session, user, parche)


@router.get("/bloqueos")
async def bloqueos(
    session: AsyncSession = Depends(get_session),
    user: Usuario = Depends(get_current_user),
):
    return quitar_contactos_de(await sala.bloqueos_sala(session, user, hoy_la_paz(), ahora()))


@router.get("/cifras")
async def cifras(
    session: AsyncSession = Depends(get_session),
    user: Usuario = Depends(get_current_user),
):
    return await sala.cifras_sala(session, user)


@router.get("/noticias")
async def noticias(
    session: AsyncSession = Depends(get_session),
    user: Usuario = Depends(get_current_user),
):
    return quitar_contactos_de(await sala.tarjetas_medios(session, user, ahora()))


@router.get("/noticias/{noticia_id}")
async def noticia(
    noticia_id: uuid.UUID,
    session: AsyncSession = Depends(get_session),
    user: Usuario = Depends(get_current_user),
):
    if (n := await sala.nota(session, user, noticia_id)) is None:
        raise HTTPException(404, "Nota no disponible.")
    return quitar_contactos_de(n)


@router.get("/caso/{caso_id}")
async def caso(
    caso_id: uuid.UUID,
    session: AsyncSession = Depends(get_session),
    user: Usuario = Depends(get_current_user),
):
    if (c := await sala.ficha_sala(session, user, caso_id, hoy_la_paz())) is None:
        raise HTTPException(404, "Caso no encontrado.")
    return quitar_contactos_de(c)


@router.get("/plazos")
async def plazos(
    session: AsyncSession = Depends(get_session),
    user: Usuario = Depends(get_current_user),
):
    return quitar_contactos_de(await sala.plazos_sala(session, user, hoy_la_paz(), ahora()))


@router.get("/tablero")
async def tablero(
    session: AsyncSession = Depends(get_session),
    user: Usuario = Depends(get_current_user),
):
    if user.rol != Rol.pantalla and not puede(user.rol, "ver_urgente"):
        raise HTTPException(403, "No tiene permiso para esta acción.")
    return quitar_contactos_de(await tablero_diario.armar(session, user, ahora()))
