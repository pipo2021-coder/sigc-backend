"""Admin screens for the unit tree and its liaisons (sprint 4b)."""

import uuid
from collections import defaultdict

from fastapi import APIRouter, Depends, HTTPException, Response, status
from fastapi.concurrency import run_in_threadpool
from pydantic import BaseModel, Field, field_validator, model_validator
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import require_permission, unidades_bajo
from app.core.db import get_session
from app.integrations.codice import FUENTE_V2, connect_codice, es_v2, v2
from app.models import Cargo, Entidad, Usuario
from app.models.base import Rol
from app.services.enlaces import EnlaceError, crear_enlace, invitar

router = APIRouter(tags=["unidades"])
admin_only = require_permission("administrar")

FUNCIONARIOS_SQL = (
    "SELECT id, id_oficina, nombre, cargo, email, habilitado FROM users "
    "WHERE id_oficina = %s AND habilitado = 1"
)


def get_codice_reader():
    """Live CÓDICE read; tests replace this dependency so they never touch the real thing."""

    def leer(fuente: str, oficina_id: int) -> list[dict]:
        with connect_codice(fuente) as conn:
            if es_v2(conn):
                return v2.leer_funcionarios(conn, oficina_id)
            cur = conn.cursor()
            cur.execute(FUNCIONARIOS_SQL, (oficina_id,))
            return list(cur.fetchall())

    return leer


class UnidadEdit(BaseModel):
    competencias: str | None = Field(default=None, max_length=2000)
    bajo_tuicion: bool | None = None
    cargo_tutor_id: uuid.UUID | None = None

    @field_validator("bajo_tuicion")
    @classmethod
    def _no_nulo(cls, v):
        if v is None:
            raise ValueError("bajo_tuicion no admite nulo.")
        return v


class EnlaceIn(BaseModel):
    entidad_id: uuid.UUID
    # Plain str like LoginIn: EmailStr rejects internal domains such as .local.
    email: str = Field(min_length=3, max_length=254, pattern=r"^[^@\s]+@[^@\s]+$")
    nombre: str = Field(min_length=1, max_length=200)


class EnlaceEdit(BaseModel):
    activo: bool | None = None
    entidad_id: uuid.UUID | None = None

    @model_validator(mode="after")
    def _algo(self):
        if self.activo is None and self.entidad_id is None:
            raise ValueError("Indique activo o entidad_id.")
        return self


SIN_RAIZ = "Elija una unidad: el enlace no puede asignarse a toda la institución."


async def _unidad_propia(session: AsyncSession, admin: Usuario, entidad_id) -> Entidad:
    unidad = await session.scalar(
        select(Entidad).where(
            Entidad.id == entidad_id, Entidad.id.in_(unidades_bajo(admin.institucion_id))
        )
    )
    if unidad is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Unidad no encontrada.")
    return unidad


@router.get("/unidades")
async def listar(
    session: AsyncSession = Depends(get_session), admin: Usuario = Depends(admin_only)
):
    ids = unidades_bajo(admin.institucion_id)
    unidades = (await session.scalars(select(Entidad).where(Entidad.id.in_(ids)))).all()
    enlaces = defaultdict(list)
    for u in await session.scalars(
        select(Usuario).where(Usuario.rol == Rol.entidad, Usuario.entidad_id.in_(ids))
    ):
        enlaces[u.entidad_id].append(
            {"id": str(u.id), "nombre": u.nombre, "email": u.email, "activo": u.activo}
        )
    return [
        {
            "id": str(e.id),
            "nombre": e.nombre,
            "sigla": e.sigla,
            "padre_id": str(e.padre_id) if e.padre_id else None,
            "vigente": e.vigente,
            "fuente": e.codice_fuente,
            "competencias": e.competencias,
            "enlaces": enlaces[e.id],
        }
        for e in unidades
    ]


@router.get("/unidades/opciones")
async def opciones(
    session: AsyncSession = Depends(get_session),
    user: Usuario = Depends(require_permission("validar")),
):
    """Assignable units: current ones under the institution, without the root."""
    unidades = await session.scalars(
        select(Entidad)
        .where(
            Entidad.id.in_(unidades_bajo(user.institucion_id)),
            Entidad.id != user.institucion_id,
            Entidad.vigente.is_(True),
        )
        .order_by(Entidad.nombre)
    )
    return [
        {
            "id": str(e.id),
            "nombre": e.nombre,
            "sigla": e.sigla,
            "padre_id": str(e.padre_id) if e.padre_id else None,
        }
        for e in unidades
    ]


@router.patch("/unidades/{unidad_id}")
async def editar(
    unidad_id: uuid.UUID,
    data: UnidadEdit,
    session: AsyncSession = Depends(get_session),
    admin: Usuario = Depends(admin_only),
):
    unidad = await _unidad_propia(session, admin, unidad_id)
    # Only the fields sent change; null cargo_tutor_id clears the tutor.
    for campo in data.model_fields_set:
        if campo == "cargo_tutor_id" and data.cargo_tutor_id:
            tutor = await session.get(Cargo, data.cargo_tutor_id)
            if tutor is None or tutor.institucion_id != admin.institucion_id:
                raise HTTPException(status.HTTP_404_NOT_FOUND, "Cargo no encontrado.")
        setattr(unidad, campo, getattr(data, campo))
    await session.commit()
    return {
        "id": str(unidad.id),
        "competencias": unidad.competencias,
        "bajo_tuicion": unidad.bajo_tuicion,
        "cargo_tutor_id": str(unidad.cargo_tutor_id) if unidad.cargo_tutor_id else None,
    }


@router.get("/unidades/{unidad_id}/funcionarios")
async def funcionarios(
    unidad_id: uuid.UUID,
    session: AsyncSession = Depends(get_session),
    admin: Usuario = Depends(admin_only),
    leer=Depends(get_codice_reader),
):
    unidad = await _unidad_propia(session, admin, unidad_id)
    if unidad.codice_v2_oficina_id is not None:
        fuente, oficina = FUENTE_V2, unidad.codice_v2_oficina_id
    elif unidad.codice_fuente is not None and unidad.codice_oficina_id is not None:
        fuente, oficina = unidad.codice_fuente, unidad.codice_oficina_id
    else:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "La unidad no viene de CÓDICE.")
    filas = await run_in_threadpool(leer, fuente, oficina)
    return [{"nombre": f["nombre"], "cargo": f["cargo"], "email": f["email"]} for f in filas]


async def _enlace_propio(session: AsyncSession, admin: Usuario, usuario_id) -> Usuario:
    usuario = await session.scalar(
        select(Usuario).where(
            Usuario.id == usuario_id,
            Usuario.rol == Rol.entidad,
            Usuario.institucion_id == admin.institucion_id,
        )
    )
    if usuario is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Enlace no encontrado.")
    return usuario


@router.post("/enlaces", status_code=status.HTTP_201_CREATED)
async def crear(
    data: EnlaceIn,
    session: AsyncSession = Depends(get_session),
    admin: Usuario = Depends(admin_only),
):
    await _unidad_propia(session, admin, data.entidad_id)
    if data.entidad_id == admin.institucion_id:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, SIN_RAIZ)
    try:
        usuario = await crear_enlace(session, admin, data.entidad_id, data.email, data.nombre)
    except EnlaceError as e:
        raise HTTPException(e.status_code, e.detail) from None
    return {"id": str(usuario.id)}


@router.post("/enlaces/{usuario_id}/invitacion", status_code=status.HTTP_204_NO_CONTENT)
async def reenviar(
    usuario_id: uuid.UUID,
    session: AsyncSession = Depends(get_session),
    admin: Usuario = Depends(admin_only),
):
    usuario = await _enlace_propio(session, admin, usuario_id)
    try:
        await invitar(session, usuario)
    except EnlaceError as e:
        raise HTTPException(e.status_code, e.detail) from None
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.patch("/enlaces/{usuario_id}")
async def editar_enlace(
    usuario_id: uuid.UUID,
    data: EnlaceEdit,
    session: AsyncSession = Depends(get_session),
    admin: Usuario = Depends(admin_only),
):
    if usuario_id == admin.id and data.activo is False:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "No puede desactivarse a sí mismo.")
    usuario = await _enlace_propio(session, admin, usuario_id)
    if data.entidad_id is not None:
        await _unidad_propia(session, admin, data.entidad_id)
        if data.entidad_id == admin.institucion_id:
            raise HTTPException(status.HTTP_400_BAD_REQUEST, SIN_RAIZ)
        usuario.entidad_id = data.entidad_id
    if data.activo is not None:
        usuario.activo = data.activo
    if usuario.activo and usuario.entidad_id == admin.institucion_id:
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST, "Asigne una unidad antes de activar el enlace."
        )
    await session.commit()
    return {"id": str(usuario.id), "activo": usuario.activo, "entidad_id": str(usuario.entidad_id)}
