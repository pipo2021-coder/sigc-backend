"""AI spend metered against the monthly budget (USD). Every LLM call records itself here."""

import logging
import uuid
from datetime import date

from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.audit import audit_bulk
from app.core.config import settings
from app.core.dates import hoy_la_paz
from app.core.db import SessionLocal
from app.models import Alerta, GastoIA, Usuario
from app.models.alerta import NivelAlerta, TipoAlerta
from app.models.base import Rol

log = logging.getLogger("sigc.gasto_ia")
UMBRALES = (80, 100)  # percent of the monthly budget


# USD per million tokens: input, output, cache read, cache write (5 min).
# shortcut: Haiku 5.5 doubles its price above 100k-token prompts; medios prompts are ~6k,
# add a tier if an agent grows past it
PRECIOS: dict[str, tuple[float, float, float, float]] = {
    "anthropic/claude-sonnet-5-5": (2.0, 10.0, 0.10, 2.50),
    "anthropic/claude-haiku-5-5": (0.10, 0.50, 0.01, 0.125),
}


def costo(
    modelo: str,
    entrada: int,
    salida: int,
    busquedas: int,
    cache_escritura: int = 0,
    cache_lectura: int = 0,
) -> float:
    """`entrada` is LiteLLM's prompt_tokens, which already includes the cache tokens."""
    precio = PRECIOS.get(modelo)
    if precio is None:  # never cheaper than reality
        log.warning("no price for model %s; charging the dearest one", modelo)
        precio = max(PRECIOS.values())
    p_in, p_out, p_read, p_write = precio
    return (
        (entrada - cache_lectura - cache_escritura) / 1e6 * p_in
        + cache_lectura / 1e6 * p_read
        + cache_escritura / 1e6 * p_write
        + salida / 1e6 * p_out
        + busquedas * settings.ia_precio_busqueda
    )


async def registrar(
    agente: str,
    modelo: str,
    entrada: int,
    salida: int,
    busquedas: int,
    cache_escritura: int = 0,
    cache_lectura: int = 0,
) -> None:
    """Own short session; the caller decides what to do if it raises (completar_json warns)."""
    async with SessionLocal() as session:
        session.add(
            GastoIA(
                agente=agente,
                modelo=modelo,
                entrada=entrada,
                salida=salida,
                busquedas=busquedas,
                cache_escritura=cache_escritura,
                cache_lectura=cache_lectura,
                costo_usd=costo(modelo, entrada, salida, busquedas, cache_escritura, cache_lectura),
            )
        )
        await session.flush()
        await avisar(session)
        await session.commit()


async def del_mes(session: AsyncSession, fecha: date | None = None) -> float:
    """Spend of the La Paz calendar month of `fecha` (default: today)."""
    d = fecha or hoy_la_paz()
    inicio = d.replace(day=1)
    fin = date(inicio.year + inicio.month // 12, inicio.month % 12 + 1, 1)
    total = await session.scalar(
        select(func.coalesce(func.sum(GastoIA.costo_usd), 0.0)).where(
            GastoIA.fecha >= inicio, GastoIA.fecha < fin
        )
    )
    return float(total)


# The cap is not a central cut (ruling 12/11/2026: a detector that stops leaves documents
# unread). Only the code that asks `presupuesto_disponible` stops: module -> agent package.
# tests/test_gasto_ia.py fails if a module asks the cap, or an agent calls the model, unlisted.
CONSULTAN_TOPE = {
    "agents/riesgo/agent.py": "riesgo",
    "agents/medios/agent.py": "medios",
    "services/medios.py": "medios",
    "agents/recomendador/agent.py": "recomendador",
    "api/casos.py": "recomendador",
    "agents/evaluador/borrador.py": "evaluador",
    "agents/lectura_proyectos/agent.py": "lectura_proyectos",
    "api/consultor.py": "consultor",
    "agents/investigador/agent.py": "investigador",
    "agents/investigador/tasks.py": "investigador",
    "api/conocimiento.py": "investigador",
}
# What Aprendizaje and the guide say stops at the cap, and what keeps calling the model.
SE_DETIENEN = {
    "riesgo": "el nivel de riesgo",
    "medios": "la lectura de prensa",
    "recomendador": "las recomendaciones de Hoy",
    "evaluador": "la revisión previa de borradores de respuesta",
    "lectura_proyectos": "la lectura de proyectos",
    "consultor": "el consultor",
    "investigador": "la investigación de actores",
}
# (the normalizer is in neither list: it only asks for embeddings, which are not metered here)
SIGUEN = {
    "detector": "la detección de casos nuevos",
    "classifier": "la clasificación de casos",
    "asociador": "la asociación de hojas de ruta",
    "competencia": "la competencia de cada punto",
    "evaluador": "la evaluación de respuestas",
    "arbol_causas": "el árbol de causas",
    "parecidos": "las lecciones de casos parecidos",
    "reiteracion": "la detección de reiteraciones",
    "transcriptor": "la lectura de manuscritos",
}


def porcentaje(gasto: float) -> float | None:
    """Percent of the monthly budget; None with no budget (0 stops only `SE_DETIENEN`)."""
    tope = settings.ia_presupuesto_mensual_usd
    return gasto / tope * 100 if tope > 0 else None


async def presupuesto_disponible(session: AsyncSession) -> bool:
    return await del_mes(session) < settings.ia_presupuesto_mensual_usd


async def investigador_habilitado(session: AsyncSession) -> bool:
    return await presupuesto_disponible(session)


async def avisar(session: AsyncSession) -> None:
    """One alert per threshold and month, for the admins. The object id is derived from
    (month, threshold), so the (objeto_id, tipo) unique index makes it idempotent."""
    hoy = hoy_la_paz()
    pct = porcentaje(await del_mes(session))  # B5-63: None (no budget) crosses every threshold
    cruzados = [u for u in UMBRALES if pct is None or pct >= u]
    if not cruzados:
        return
    admins = list(
        await session.scalars(select(Usuario).where(Usuario.activo, Usuario.rol == Rol.admin))
    )
    if not admins:
        return
    for u in cruzados:
        nueva = await session.scalar(
            pg_insert(Alerta)
            .values(
                tipo=TipoAlerta.presupuesto_ia,
                nivel=NivelAlerta.critica if u >= 100 else NivelAlerta.advertencia,
                objeto_tipo="presupuesto_ia",
                objeto_id=uuid.uuid5(uuid.NAMESPACE_URL, f"sigc:presupuesto_ia:{hoy:%Y-%m}:{u}"),
                destinatarios=[
                    {
                        "usuario_id": str(a.id),
                        "email": a.email,
                        "nombre": a.nombre,
                        "umbral": u,
                        "mes": f"{hoy:%Y-%m}",
                    }
                    for a in admins
                ],
            )
            .on_conflict_do_nothing(index_elements=["objeto_id", "tipo"])
            .returning(Alerta.id)
        )
        if nueva is not None:  # a Core INSERT skips the ORM audit hook (rule 5)
            audit_bulk(session, "alerta", {"agente": "gasto_ia", "umbral": u})
