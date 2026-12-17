"""Cause tree of a case: in-flight check and the apply step (applied by the system)."""

import uuid
from datetime import timedelta

from sqlalchemy import exists, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.dates import ahora
from app.models import Caso, Propuesta, Usuario
from app.models.propuesta import EstadoPropuesta
from app.services import carga_simat

OBJETO = "arbol_causas_caso"
# Only one being generated blocks another: a failed one (requiere_revision) must not.
PENDIENTES = (EstadoPropuesta.pendiente,)


async def pendiente(session: AsyncSession, caso_id: uuid.UUID) -> bool:
    return bool(
        await session.scalar(
            select(
                exists().where(
                    Propuesta.objeto_tipo == OBJETO,
                    Propuesta.objeto_id == caso_id,
                    Propuesta.estado.in_(PENDIENTES),
                    Propuesta.historica.is_(False),
                )
            )
        )
    )


REINTENTO = timedelta(days=7)  # a case whose tree failed is tried again a week later, not every run
# The provider never answered (intentos 0, e.g. InternalServerError): not the case's fault, so
# it is tried again an hour later instead of a week (pruebas 05/11/2026: six cases at once).
REINTENTO_CAIDA = timedelta(hours=1)
INACTIVOS = ("cerrado", "vigilancia")


def por_generar() -> tuple:
    """The sweep's `where`: an active case with no tree and no recent attempt."""
    caida = func.coalesce(Propuesta.contenido["intentos"].as_integer(), 1) == 0
    reciente = exists().where(
        Propuesta.objeto_tipo == OBJETO,
        Propuesta.objeto_id == Caso.id,
        Propuesta.created_at > ahora() - REINTENTO,
        or_(~caida, Propuesta.created_at > ahora() - REINTENTO_CAIDA),
    )
    return Caso.arbol_causas.is_(None), Caso.estado.notin_(INACTIVOS), ~reciente


async def se_genera_solo(session: AsyncSession, caso_id: uuid.UUID) -> bool:
    """Whether the sweep will make this case's tree on its own (what the ficha may promise)."""
    return bool(await session.scalar(select(Caso.id).where(Caso.id == caso_id, *por_generar())))


async def aplicar(
    session: AsyncSession, p: Propuesta, usuario: Usuario, correccion: dict | None
) -> None:
    """Stores the (possibly corrected) tree on the case. A correction can edit the problem and each
    cause's text/type and drop causes (the ones it omits); it cannot add one: every cause keeps the
    quote the agent found in the file."""
    caso = await session.get(Caso, p.objeto_id, with_for_update=True, populate_existing=True)
    if caso is None:
        raise carga_simat.CargaError("El caso ya no existe; rechace la propuesta.")
    c, corr = p.contenido, correccion or {}
    if "causas" not in c:
        raise carga_simat.CargaError("La propuesta no tiene un árbol válido: rechácela.")
    causas = c["causas"]
    if "causas" in corr:
        indices = [x["indice"] for x in corr["causas"]]
        if any(i >= len(causas) for i in indices):
            raise carga_simat.CargaError("Corrección no válida en: causas.", 422)
        causas = [
            {
                **causas[x["indice"]],
                **{k: v for k, v in x.items() if k != "indice" and v is not None},
            }
            for x in corr["causas"]
        ]
    caso.arbol_causas = {
        "problema": c["problema"] if corr.get("problema") is None else corr["problema"],
        "causas": causas,
        "propuesta_id": str(p.id),
        "aprobado_por": str(usuario.id),
        "fecha": ahora().isoformat(),
    }
