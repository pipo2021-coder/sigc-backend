from datetime import UTC, datetime

from fastapi import APIRouter, Cookie, Depends, HTTPException, Request, Response, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_current_user
from app.core.config import settings
from app.core.db import get_session
from app.core.security import (
    create_session,
    delete_session,
    get_session_user_id,
    hash_password,
    revoke_sessions,
    set_session_cookie,
    verify_password,
)
from app.models import Invitacion, Usuario
from app.models.base import Rol
from app.schemas.auth import ActivarIn, CambiarPasswordIn, LoginIn, UsuarioOut
from app.services.auth import LoginError, acceso, authenticate
from app.services.invitaciones import ActivacionError, activar_cuenta

router = APIRouter(prefix="/auth", tags=["auth"])


def ip_cliente(request: Request) -> str | None:
    # Nginx sets X-Real-IP from the socket; the backend is not reachable without it.
    return request.headers.get("x-real-ip") or (request.client.host if request.client else None)


@router.post("/login", response_model=UsuarioOut)
async def login(
    data: LoginIn,
    request: Request,
    response: Response,
    session: AsyncSession = Depends(get_session),
):
    try:
        user = await authenticate(session, data.email, data.password, ip_cliente(request))
    except LoginError as e:
        raise HTTPException(e.status_code, e.detail) from None
    ttl = (
        settings.session_ttl_pantalla_minutes
        if user.rol == Rol.pantalla
        else settings.session_ttl_minutes
    )
    set_session_cookie(response, await create_session(user.id, ttl), ttl)
    return user


@router.post("/logout", status_code=status.HTTP_204_NO_CONTENT)
async def logout(
    request: Request,
    response: Response,
    token: str | None = Cookie(default=None, alias=settings.session_cookie),
    session: AsyncSession = Depends(get_session),
):
    if token:
        if dueno := await get_session_user_id(token):
            session.add(acceso("logout", ip_cliente(request), usuario_id=dueno, objeto_id=dueno))
            await session.commit()
        await delete_session(token)
    response.delete_cookie(
        settings.session_cookie, httponly=True, secure=settings.cookie_secure, samesite="lax"
    )


@router.get("/me", response_model=UsuarioOut)
async def me(user: Usuario = Depends(get_current_user)):
    return user


@router.post("/password", status_code=status.HTTP_204_NO_CONTENT)
async def cambiar_password(
    data: CambiarPasswordIn,
    request: Request,
    session: AsyncSession = Depends(get_session),
    user: Usuario = Depends(get_current_user),
    token: str | None = Cookie(default=None, alias=settings.session_cookie),
):
    # 400, not 401: the web client signs out on a 401, and the session here is fine.
    if not verify_password(user.password_hash, data.actual):
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "La contraseña actual no es correcta.")
    user.password_hash = hash_password(data.nueva)
    now = datetime.now(UTC)  # real clock: link expiry is real-time security
    # A link sent before would reset what the user just chose: void it (audited via the ORM).
    for previa in await session.scalars(
        select(Invitacion).where(Invitacion.usuario_id == user.id, Invitacion.usada_at.is_(None))
    ):
        previa.usada_at = now
    session.add(
        acceso("cambiar_password", ip_cliente(request), usuario_id=user.id, objeto_id=user.id)
    )
    await session.commit()
    await revoke_sessions(user.id, except_token=token)


@router.post("/activar", status_code=status.HTTP_204_NO_CONTENT)
async def activar(data: ActivarIn, session: AsyncSession = Depends(get_session)):
    try:
        await activar_cuenta(session, data.token, data.password)
    except ActivacionError as e:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, str(e)) from None
