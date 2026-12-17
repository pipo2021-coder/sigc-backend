"""Alert for admins and analysts while an integration is down: one alert per integration, raised
on the first failure and withdrawn (if still unread) on the next success."""

import asyncio
import logging
import re
import uuid
from collections.abc import Callable

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.audit import audit_bulk
from app.models import Alerta, Usuario
from app.models.alerta import NivelAlerta, TipoAlerta
from app.models.base import Rol

log = logging.getLogger("sigc.fallas")
INTEGRACIONES = ("codice", "prisma", "escaneos", "modelo_ia")
_CREDENCIALES = re.compile(r"(\w[\w+.-]*://)[^/\s@]*@")


def _objeto_id(integracion: str) -> uuid.UUID:
    return uuid.uuid5(uuid.NAMESPACE_URL, f"sigc:integracion:{integracion}")


def _resumen(detalle: str) -> str:
    """Short, one line, without `user:pass@` in URLs; the full error goes to the log."""
    return " ".join(_CREDENCIALES.sub(r"\1", detalle).split())[:200]


async def _actual(session: AsyncSession, integracion: str) -> Alerta | None:
    # Locked: concurrent tasks of one integration must not overwrite each other's `tareas`.
    return await session.scalar(
        select(Alerta)
        .where(
            Alerta.objeto_id == _objeto_id(integracion),
            Alerta.tipo == TipoAlerta.integracion_caida,
        )
        .with_for_update()
    )


def _tareas(alerta: Alerta) -> list[str]:
    return alerta.destinatarios[0].get("tareas", []) if alerta.destinatarios else []


def _con_tareas(destinatarios: list, tareas: list[str]) -> list:
    return [{**d, "tareas": tareas} for d in destinatarios]


async def registrar_falla(
    session: AsyncSession, integracion: str, detalle: str, tarea: str | None = None
) -> None:
    """One alert per outage: while any job of the integration fails the alert stays (read or not)
    and only its `tareas` list changes. `tarea` names the job that failed."""
    if integracion not in INTEGRACIONES:
        raise ValueError(integracion)
    tarea = tarea or integracion
    previa = await _actual(session, integracion)
    if previa is None:
        usuarios = list(
            await session.scalars(
                select(Usuario).where(Usuario.activo, Usuario.rol.in_((Rol.admin, Rol.analista)))
            )
        )
        if not usuarios:
            return
        resumen = _resumen(detalle)
        # shortcut: a single alert for all institutions (unique per object+type); split per
        # institution if integrations ever become per-tenant.
        nueva = await session.scalar(
            pg_insert(Alerta)
            .values(
                tipo=TipoAlerta.integracion_caida,
                nivel=NivelAlerta.critica,
                objeto_tipo="integracion",
                objeto_id=_objeto_id(integracion),
                destinatarios=[
                    {
                        "usuario_id": str(u.id),
                        "email": u.email,
                        "nombre": u.nombre,
                        "integracion": integracion,
                        "detalle": resumen,
                        "tareas": [tarea],
                    }
                    for u in usuarios
                ],  # fmt: skip
            )
            .on_conflict_do_nothing(index_elements=["objeto_id", "tipo"])
            .returning(Alerta.id)
        )
        if nueva is not None:  # a Core INSERT skips the ORM audit hook (rule 5)
            audit_bulk(session, "alerta", {"agente": "fallas", "integracion": integracion})
        previa = await _actual(session, integracion)  # ours, or the one a concurrent task won with
        if previa is None:
            return
    previa.destinatarios = _con_tareas(previa.destinatarios, sorted({tarea, *_tareas(previa)}))


async def registrar_exito(
    session: AsyncSession, integracion: str, tarea: str | None = None
) -> None:
    """Recovery of a job prunes it from the alert; the outage ends when none remain."""
    previa = await _actual(session, integracion)
    if previa is None:
        return
    quedan = [t for t in _tareas(previa) if t != (tarea or integracion)]
    if quedan:
        previa.destinatarios = _con_tareas(previa.destinatarios, quedan)
    else:
        await session.delete(previa)


async def _anotar(integracion: str, detalle: str | None, tarea: str | None) -> None:
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
    from sqlalchemy.pool import NullPool

    from app.core.config import settings

    # Own engine without pool: the failed run may have left the shared pool bound to a dead loop.
    eng = create_async_engine(settings.database_url, poolclass=NullPool)
    try:
        async with async_sessionmaker(eng)() as session:
            if detalle is None:
                await registrar_exito(session, integracion, tarea)
            else:
                await registrar_falla(session, integracion, detalle, tarea)
            await session.commit()
    finally:
        await eng.dispose()


def vigilar[T](integracion: str, trabajo: Callable[[], T], tarea: str | None = None) -> T:
    """Run a Celery task body (sync, calls asyncio.run); record a failure and re-raise."""
    try:
        resultado = trabajo()
    except Exception as e:
        try:
            asyncio.run(_anotar(integracion, f"{type(e).__name__}: {e}", tarea))
        except Exception:  # the alert must never replace the original error
            log.warning("no se pudo registrar la falla", exc_info=True)
        raise
    try:
        asyncio.run(_anotar(integracion, None, tarea))
    except Exception:
        log.warning("no se pudo registrar el éxito", exc_info=True)
    return resultado
