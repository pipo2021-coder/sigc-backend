"""Admin management of analysts, authorities, read-only users and liaisons' access."""

import uuid
from datetime import UTC, datetime
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Response, status
from pydantic import BaseModel, Field, field_validator, model_validator
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from app.api.unidades import admin_only
from app.core.db import get_session
from app.core.security import revoke_sessions
from app.models import Entidad, Usuario
from app.models.base import Rol
from app.schemas.escalamiento import Whatsapp
from app.services.auth import acceso
from app.services.enlaces import CORREO_DUPLICADO, EnlaceError, crear_usuario, invitar

router = APIRouter(tags=["usuarios"])

SOLO_ENLACES = "Los enlaces se crean desde Unidades y enlaces."


class UsuarioIn(BaseModel):
    # Plain str like EnlaceIn: EmailStr rejects internal domains such as .local.
    email: str = Field(min_length=3, max_length=254, pattern=r"^[^@\s]+@[^@\s]+$")
    nombre: str = Field(min_length=1, max_length=200)
    rol: str

    @field_validator("rol")
    @classmethod
    def _rol(cls, v):
        if v in (Rol.admin.value, Rol.entidad.value):
            raise ValueError(SOLO_ENLACES)
        if v not in (
            Rol.analista.value,
            Rol.autoridad.value,
            Rol.consulta.value,
            Rol.pantalla.value,
        ):
            raise ValueError("Rol no válido.")
        return v


# Roles an admin can move a user between (never to or from admin or entidad).
ROLES_EDITABLES = (Rol.analista, Rol.autoridad, Rol.consulta, Rol.pantalla)


class UsuarioEdit(BaseModel):
    activo: bool | None = None
    desbloquear: Literal[True] | None = None
    whatsapp: Whatsapp = None
    rol: Rol | None = None
    nombre: str | None = Field(default=None, min_length=1, max_length=200)
    email: str | None = Field(
        default=None, min_length=3, max_length=254, pattern=r"^[^@\s]+@[^@\s]+$"
    )

    @model_validator(mode="after")
    def _algo(self):
        if (
            self.activo is None
            and self.desbloquear is None
            and "whatsapp" not in self.model_fields_set
            and self.rol is None
            and self.nombre is None
            and self.email is None
        ):
            raise ValueError(
                "Indique qué cambiar: activo, desbloquear, whatsapp, rol, nombre o email."
            )
        if self.rol is not None and self.rol not in ROLES_EDITABLES:
            raise ValueError(SOLO_ENLACES if self.rol == Rol.entidad else "Rol no válido.")
        return self


def _bloqueado(u: Usuario) -> bool:
    # real clock: the lockout is set by auth with the real clock
    return u.bloqueado_hasta is not None and u.bloqueado_hasta > datetime.now(UTC)


async def _propio(session: AsyncSession, admin: Usuario, usuario_id) -> Usuario:
    usuario = await session.scalar(
        select(Usuario).where(
            Usuario.id == usuario_id, Usuario.institucion_id == admin.institucion_id
        )
    )
    if usuario is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Usuario no encontrado.")
    return usuario


@router.get("/usuarios")
async def listar(
    session: AsyncSession = Depends(get_session), admin: Usuario = Depends(admin_only)
):
    ent = aliased(Entidad)
    filas = await session.execute(
        select(Usuario, ent)
        .outerjoin(ent, ent.id == Usuario.entidad_id)
        .where(Usuario.institucion_id == admin.institucion_id)
        .order_by(Usuario.rol, Usuario.nombre)
    )
    return [
        {
            "id": str(u.id),
            "email": u.email,
            "nombre": u.nombre,
            "rol": u.rol.value,
            # only liaisons have a unit; older analysts were created with the institution (B6-11)
            "entidad": {"id": str(e.id), "nombre": e.nombre}
            if e and u.rol == Rol.entidad
            else None,
            "whatsapp": u.whatsapp,  # admin-only screen: contacts are visible here (rule 3)
            "activo": u.activo,
            "bloqueado": _bloqueado(u),
            "invitacion_pendiente": u.password_hash is None,
        }
        for u, e in filas
    ]


@router.post("/usuarios", status_code=status.HTTP_201_CREATED)
async def crear(
    data: UsuarioIn,
    session: AsyncSession = Depends(get_session),
    admin: Usuario = Depends(admin_only),
):
    try:
        usuario = await crear_usuario(session, admin, Rol(data.rol), data.email, data.nombre)
    except EnlaceError as e:
        raise HTTPException(e.status_code, e.detail) from None
    return {"id": str(usuario.id)}


@router.post("/usuarios/{usuario_id}/invitacion", status_code=status.HTTP_204_NO_CONTENT)
async def reenviar(
    usuario_id: uuid.UUID,
    session: AsyncSession = Depends(get_session),
    admin: Usuario = Depends(admin_only),
):
    usuario = await _propio(session, admin, usuario_id)
    try:
        await invitar(session, usuario)
    except EnlaceError as e:
        raise HTTPException(e.status_code, e.detail) from None
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.patch("/usuarios/{usuario_id}")
async def editar(
    usuario_id: uuid.UUID,
    data: UsuarioEdit,
    session: AsyncSession = Depends(get_session),
    admin: Usuario = Depends(admin_only),
):
    if usuario_id == admin.id and data.activo is False:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "No puede desactivarse a sí mismo.")
    usuario = await _propio(session, admin, usuario_id)
    if (
        usuario.rol == Rol.admin
        and usuario.id != admin.id
        and data.model_fields_set - {"desbloquear"}
    ):
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "No se edita a otro administrador.")
    revocar = False
    if data.rol is not None and data.rol != usuario.rol:
        if usuario.rol not in ROLES_EDITABLES:
            raise HTTPException(status.HTTP_400_BAD_REQUEST, "Ese usuario no cambia de rol aquí.")
        usuario.rol = data.rol
        revocar = True  # the session was opened with the old role (pantalla lasts 30 days)
    if data.nombre is not None:
        usuario.nombre = data.nombre.strip()
    if data.email is not None:
        usuario.email = data.email.strip().lower()
    if data.activo is not None:
        revocar = revocar or (usuario.activo and not data.activo)
        usuario.activo = data.activo
    if "whatsapp" in data.model_fields_set:
        usuario.whatsapp = data.whatsapp or None
    if data.desbloquear:
        usuario.intentos_fallidos = 0
        usuario.bloqueado_hasta = None
        session.add(acceso("desbloquear", None, usuario_id=admin.id, objeto_id=usuario.id))
    try:
        await session.commit()
    except IntegrityError:  # the unique index on lower(email)
        await session.rollback()
        raise HTTPException(status.HTTP_409_CONFLICT, CORREO_DUPLICADO) from None
    if revocar:
        await revoke_sessions(usuario.id)
    return {"id": str(usuario.id), "activo": usuario.activo, "bloqueado": _bloqueado(usuario)}
