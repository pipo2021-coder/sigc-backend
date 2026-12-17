"""E-mail invitation so a user sets their own password.

Only sha256(token) is stored; the token travels in the link fragment and is never logged.
"""

import hashlib
import logging
import secrets
import smtplib
import ssl
from datetime import UTC, datetime, timedelta
from email.message import EmailMessage

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.context import user_id_var
from app.core.security import hash_password, revoke_sessions
from app.models import Auditoria, Invitacion, Usuario
from app.models.base import Rol
from app.services.salud import medir

log = logging.getLogger("sigc.invitaciones")

VIGENCIA = timedelta(hours=72)
ENLACE_INVALIDO = "El enlace no es válido o ya venció."


def _hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


async def crear_invitacion(session: AsyncSession, usuario: Usuario, smtp=smtplib.SMTP) -> None:
    if usuario.rol == Rol.admin:
        raise ValueError("Los administradores no se invitan.")
    now = datetime.now(UTC)  # real clock: invitation expiry is real-time security
    token = secrets.token_urlsafe(32)
    # Via the ORM (not Core update) so the before_flush hook audits each voided invitation.
    for previa in await session.scalars(
        select(Invitacion).where(Invitacion.usuario_id == usuario.id, Invitacion.usada_at.is_(None))
    ):
        previa.usada_at = now
    session.add(
        Invitacion(usuario_id=usuario.id, token_hash=_hash(token), expira_at=now + VIGENCIA)
    )
    await session.commit()

    if not settings.smtp_host:
        log.warning("invitación para %s no enviada: SMTP sin configurar", usuario.id)
        return
    msg = EmailMessage()
    msg["Subject"] = "[SIGC] Active su cuenta"
    msg["From"] = settings.smtp_from
    msg["To"] = usuario.email
    nueva = (
        "Se creó su cuenta en el SIGC."
        if usuario.password_hash is None
        else "El administrador le envió un enlace para definir una contraseña nueva en el SIGC."
    )
    msg.set_content(
        f"Hola {usuario.nombre},\n\n"
        f"{nueva} Para definir su contraseña abra este enlace:\n\n"
        f"{settings.sigc_url}/activar#t={token}\n\n"
        "El enlace es válido por 72 horas y funciona una sola vez.\n"
        "Este aviso lo genera el SIGC automáticamente. No responda a este correo.\n"
    )
    # a refused address is the server answering, not the server down (B5-40)
    with medir("smtp", ok_si=(smtplib.SMTPRecipientsRefused,)):
        with smtp(settings.smtp_host, settings.smtp_port, timeout=30) as conexion:
            if settings.smtp_starttls:
                conexion.starttls(context=ssl.create_default_context())
            if settings.smtp_user:
                conexion.login(settings.smtp_user, settings.smtp_password)
            conexion.send_message(msg)


class ActivacionError(Exception):
    pass


async def activar_cuenta(session: AsyncSession, token: str, password: str) -> None:
    # Row lock: two concurrent POSTs with the same token cannot both succeed.
    inv = await session.scalar(
        select(Invitacion).where(Invitacion.token_hash == _hash(token)).with_for_update()
    )
    now = datetime.now(UTC)  # real clock: invitation expiry is real-time security
    if inv is None or inv.usada_at is not None or inv.expira_at <= now:
        raise ActivacionError(ENLACE_INVALIDO)
    user = await session.get(Usuario, inv.usuario_id)
    # A link to an account that already has a password is the admin's "new link" (B6-05): the
    # old password stays valid until this moment. Setting one voids the other links (below) and
    # `cambiar_password` voids pending ones, so a stale link cannot reset a chosen password.
    if user is None or not user.activo:
        raise ActivacionError(ENLACE_INVALIDO)
    user_id_var.set(user.id)
    # Via the ORM so each voided sibling invitation is audited.
    for otra in await session.scalars(
        select(Invitacion).where(
            Invitacion.usuario_id == user.id, Invitacion.usada_at.is_(None), Invitacion.id != inv.id
        )
    ):
        otra.usada_at = now
    user.password_hash = hash_password(password)
    user.intentos_fallidos = 0
    user.bloqueado_hasta = None
    inv.usada_at = now
    session.add(
        Auditoria(
            usuario_id=user.id,
            accion="activar_cuenta",
            objeto_tipo="usuario",
            objeto_id=str(user.id),
        )
    )
    await session.commit()
    await revoke_sessions(user.id)  # whoever held the old password loses their sessions
