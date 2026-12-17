"""Creating and inviting liaisons (users with rol=entidad)."""

import smtplib

from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import Usuario
from app.models.base import Rol
from app.services.invitaciones import crear_invitacion

# Says nothing about who has the address: it may belong to another institution (B6-10).
CORREO_DUPLICADO = "Ese correo no está disponible."
ENVIO_FALLIDO = "No se pudo enviar el correo de invitación; intente reenviarla."


class EnlaceError(Exception):
    def __init__(self, status_code: int, detail: str):
        self.status_code, self.detail = status_code, detail


async def invitar(session: AsyncSession, usuario: Usuario) -> None:
    """The invitation row is committed before sending, so a failed send leaves it resendable.

    Refuses admins and inactive accounts. An active account may get a new link (B6-05): its
    old password stays valid until the link is used.
    """
    if usuario.rol == Rol.admin:
        raise EnlaceError(400, "No se invita a un administrador.")
    if not usuario.activo:
        raise EnlaceError(409, "Active la cuenta antes de reenviar la invitación.")
    try:
        await crear_invitacion(session, usuario, smtp=smtplib.SMTP)
    except (smtplib.SMTPException, OSError):
        raise EnlaceError(502, ENVIO_FALLIDO) from None


async def crear_usuario(
    session: AsyncSession, admin: Usuario, rol: Rol, email: str, nombre: str, entidad_id=None
) -> Usuario:
    """Creates a passwordless user and invites them; entidad_id is the liaison's unit."""
    email = email.strip().lower()
    if await session.scalar(select(func.count()).where(func.lower(Usuario.email) == email)):
        raise EnlaceError(409, CORREO_DUPLICADO)
    usuario = Usuario(
        email=email,
        nombre=nombre.strip(),
        rol=rol,
        institucion_id=admin.institucion_id,
        entidad_id=entidad_id,  # only liaisons have a unit (B6-11)
        password_hash=None,
        activo=True,
    )
    session.add(usuario)
    try:
        await session.commit()
    except IntegrityError:  # lost a race against the unique index on lower(email)
        await session.rollback()
        raise EnlaceError(409, CORREO_DUPLICADO) from None
    await invitar(session, usuario)
    return usuario


async def crear_enlace(
    session: AsyncSession, admin: Usuario, entidad_id, email: str, nombre: str
) -> Usuario:
    return await crear_usuario(session, admin, Rol.entidad, email, nombre, entidad_id)
