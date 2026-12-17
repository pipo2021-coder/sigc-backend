"""Shared research memory: lookup, upsert that respects human corrections, attempt tracking."""

import uuid
from datetime import timedelta
from typing import Literal

from sqlalchemy import inspect, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.context import user_id_var
from app.core.dates import ahora
from app.core.texto import normalizar
from app.models.base import Calidad, Origen
from app.models.conocimiento import Conocimiento

TIPOS = ("organizacion", "persona", "norma", "formulario", "sistema", "convenio", "otro")
VIGENCIA_DIAS = {"organizacion": 180, "persona": 90}
DIAS_POR_DEFECTO = 365
# Top-level fields a human can correct; any other key goes inside `datos`.
_COLUMNAS = ("resumen", "confianza", "pais", "departamento", "alias")


def clave(nombre: str) -> str:
    return " ".join(normalizar(nombre).split())


async def buscar(session: AsyncSession, tipo: str, nombre: str) -> Conocimiento | None:
    k = clave(nombre)
    rows = await session.scalars(
        select(Conocimiento).where(Conocimiento.tipo == tipo, Conocimiento.clave == k)
    )
    if (c := rows.first()) is not None:
        return c
    # shortcut: aliases are compared in Python, fine while the card table is small.
    for c in await session.scalars(select(Conocimiento).where(Conocimiento.tipo == tipo)):
        if k in {clave(a) for a in c.alias or []}:
            return c
    return None


def vigente(c: Conocimiento) -> bool:
    if c.estado == "investigado" and c.vence_at is not None and c.vence_at > ahora():
        return True
    corregidos = set(c.campos_corregidos or [])
    return bool(corregidos) and set(c.datos or {}) <= corregidos


async def _obtener(session: AsyncSession, tipo: str, nombre: str) -> Conocimiento:
    if tipo not in TIPOS:
        raise ValueError(f"unknown conocimiento tipo: {tipo}")
    c = await buscar(session, tipo, nombre)
    if c is None:
        c = Conocimiento(
            tipo=tipo, nombre=nombre, clave=clave(nombre), origen=Origen.ia, intentos=0,
            alias=[], datos={}, fuentes=[], campos_corregidos=[],
        )  # fmt: skip
        session.add(c)
    return c


async def guardar_investigacion(
    session: AsyncSession,
    tipo: str,
    nombre: str,
    *,
    resumen: str | None,
    datos: dict,
    fuentes: list[dict],
    confianza: float | None,
    pais: str | None,
    departamento: str | None,
    alias: list[str],
) -> Conocimiento:
    c = await _obtener(session, tipo, nombre)
    if inspect(c).persistent:  # a correction committed during the web call must survive
        await session.refresh(c, with_for_update=True)
    corregidos = set(c.campos_corregidos or [])
    nuevos = {
        "resumen": resumen,
        "confianza": confianza,
        "pais": pais,
        "departamento": departamento,
        "alias": sorted(set(c.alias or []) | set(alias)),
    }
    for campo, valor in nuevos.items():
        if campo not in corregidos:
            setattr(c, campo, valor)
    c.datos = {**datos, **{k: v for k, v in (c.datos or {}).items() if k in corregidos}}
    c.fuentes = fuentes
    c.estado = "investigado"
    c.investigado_at = ahora()
    c.vence_at = c.investigado_at + timedelta(days=VIGENCIA_DIAS.get(tipo, DIAS_POR_DEFECTO))
    if not corregidos:
        c.calidad = Calidad.original
    await session.flush()
    return c


async def marcar(
    session: AsyncSession, tipo: str, nombre: str, estado: Literal["pendiente", "sin_resultado"]
) -> Conocimiento:
    c = await _obtener(session, tipo, nombre)
    c.estado = estado
    c.intentos = (c.intentos or 0) + 1
    await session.flush()
    return c


async def corregir(session: AsyncSession, id: uuid.UUID, cambios: dict, usuario) -> Conocimiento:
    c = await session.get(Conocimiento, id)
    if c is None:
        raise LookupError(f"conocimiento {id} not found")
    datos = dict(c.datos or {})
    for campo, valor in cambios.items():
        if campo in _COLUMNAS:
            setattr(c, campo, valor)
        else:
            datos[campo] = valor
    c.datos = datos
    c.campos_corregidos = sorted(set(c.campos_corregidos or []) | set(cambios))
    c.calidad = Calidad.validado
    token = user_id_var.set(usuario.id)  # the audit hook reads the actor from this var
    try:
        await session.flush()
    finally:
        user_id_var.reset(token)
    return c
