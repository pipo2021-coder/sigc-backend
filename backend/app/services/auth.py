from datetime import UTC, datetime, timedelta

from fastapi import status
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.context import user_id_var
from app.core.security import hash_password, needs_rehash, verify_password
from app.models import Auditoria, Usuario


class LoginError(Exception):
    def __init__(self, status_code: int, detail: str):
        self.status_code = status_code
        self.detail = detail


# One answer for unknown e-mail, wrong password, inactive and locked account: nothing to
# enumerate accounts with (B6-06).
_INVALID = LoginError(status.HTTP_401_UNAUTHORIZED, "Correo o contraseña incorrectos.")


def acceso(accion: str, ip: str | None, usuario_id=None, objeto_id=None, **extra) -> Auditoria:
    """An access row (B6-09). `usuario_id` is only the user acting; the account an attempt was
    aimed at goes in `objeto_id`. Never the address typed or the password."""
    return Auditoria(
        usuario_id=usuario_id,
        accion=accion,
        objeto_tipo="usuario",
        objeto_id=str(objeto_id) if objeto_id else None,
        despues={"ip": ip, **extra},
    )


async def authenticate(
    session: AsyncSession, email: str, password: str, ip: str | None = None
) -> Usuario:
    # Row lock: concurrent attempts on one account are counted one by one, so parallel
    # requests cannot bypass the lockout.
    user = await session.scalar(
        select(Usuario).where(func.lower(Usuario.email) == email.lower()).with_for_update()
    )
    now = datetime.now(UTC)  # real clock: lockout is real-time security, not case time

    async def fallar(motivo: str) -> None:
        session.add(acceso("login_fallido", ip, objeto_id=user and user.id, motivo=motivo))
        await session.commit()
        raise _INVALID

    if user is None:
        verify_password(None, password)
        await fallar("desconocido")
    correcta = verify_password(user.password_hash, password)  # always: same cost when locked
    if user.bloqueado_hasta and user.bloqueado_hasta > now:
        await fallar("bloqueada")
    if not correcta:
        user.intentos_fallidos += 1
        if user.intentos_fallidos >= settings.max_login_attempts:
            user.intentos_fallidos = 0
            user.bloqueado_hasta = now + timedelta(minutes=settings.lockout_minutes)
            session.add(acceso("bloqueo", ip, objeto_id=user.id, minutos=settings.lockout_minutes))
        await fallar("clave")
    if not user.activo:
        await fallar("inactiva")

    user_id_var.set(user.id)  # only now: the one who gets in is the one acting
    user.intentos_fallidos = 0
    user.bloqueado_hasta = None
    if needs_rehash(user.password_hash):
        user.password_hash = hash_password(password)
    session.add(acceso("login", ip, usuario_id=user.id, objeto_id=user.id))
    await session.commit()
    return user
