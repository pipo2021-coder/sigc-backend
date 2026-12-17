"""Lessons agent: reads similar cases with their outcome and writes lessons that cite them.

It writes only `analisis_parecidos` (a cache, not a business table), so the project rules rule 1 holds.
"""

import logging
from pathlib import Path
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from app.agents import llm
from app.agents.parecidos.schema import Lecciones
from app.models import AnalisisParecidos, Caso
from app.services import parecidos_desenlace as pd

log = logging.getLogger("sigc.agents.parecidos")
PROMPT_VERSION = "prompt_v1"
PROMPT = (Path(__file__).parent / f"{PROMPT_VERSION}.md").read_text(encoding="utf-8")
MIN_CON_DESENLACE = 2


def serializable(items: list[dict]) -> list[dict]:
    return [{**i, "id": str(i["id"])} for i in items]


def _armar_usuario(items: list[dict]) -> str:
    return "\n".join(
        f"- {i['codigo']} ({i['anio']}) {i['titulo']} | {i['desenlace']} | {i['resumen']}"
        for i in items
    )


def cita_solo_dadas(leccion, dadas: set[str]) -> bool:
    """A lesson citing an unknown case is dropped (shared with the eval)."""
    return set(leccion.casos) <= dadas


async def generar(session: AsyncSession, caso_id: UUID) -> AnalisisParecidos | None:
    caso = await session.get(Caso, caso_id)
    if caso is None or caso.estado == "cerrado":  # a closed case is read-only: no model
        return None
    items = await pd.buscar(session, caso)
    if sum(i["desenlace"] != "abierto" for i in items) < MIN_CON_DESENLACE:
        return None
    try:
        res = await llm.completar_json(PROMPT, _armar_usuario(items), Lecciones)
    except Exception as e:  # provider down: nothing is stored, the next request retries
        log.warning("parecidos: error del modelo (%s)", type(e).__name__)
        return None
    if res.datos is None:
        return None
    dadas = {i["codigo"] for i in items}
    lecciones = {
        k: [x.model_dump() for x in getattr(res.datos, k) if cita_solo_dadas(x, dadas)]
        for k in ("funciono", "no_funciono")
    }
    fila = await session.get(AnalisisParecidos, caso_id) or AnalisisParecidos(caso_id=caso_id)
    fila.huella, fila.casos = pd.huella(items, PROMPT_VERSION), serializable(items)
    fila.lecciones, fila.version_prompt = lecciones, PROMPT_VERSION
    session.add(fila)
    await session.commit()
    return fila
