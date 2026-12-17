"""Embeddings of projects (nombre + objeto) and demands (texto). Never raises on embedder trouble:
the vector stays null and a later run fills it. The caller commits."""

import asyncio
import hashlib
import logging

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import Demanda, Proyecto

log = logging.getLogger(__name__)
LOTE = 100


def _texto_proyecto(p: Proyecto) -> str:
    return f"{p.nombre}\n{p.objeto or ''}"


def _hash(texto: str) -> str:
    return hashlib.sha256(texto.encode()).hexdigest()


def _codificar(embedder, textos: list[str]) -> list[list[float]] | None:
    if embedder is None:
        log.warning("embeddings apagados o sin clave: se deja el embedding nulo")
        return None
    try:
        return embedder.encode(textos)
    except Exception:
        log.warning("falló el embedder: se deja el embedding nulo", exc_info=True)
        return None


async def embeber_cambiados(session: AsyncSession, embedder) -> dict:
    """Embed projects with no embedding or whose nombre/objeto changed since the last one."""
    # Without the vectors: only whether each one is null.
    filas = await session.execute(
        select(
            Proyecto.id, Proyecto.nombre, Proyecto.objeto, Proyecto.flags_calidad,
            Proyecto.embedding.is_(None),
        )
    )  # fmt: skip
    ids = [
        i
        for i, nombre, objeto, fl, sin_vector in filas
        if sin_vector or (fl or {}).get("texto_embebido_hash") != _hash(f"{nombre}\n{objeto or ''}")
    ]
    pendientes = (
        (await session.scalars(select(Proyecto).where(Proyecto.id.in_(ids)))).all() if ids else []
    )
    hechos = 0
    for i in range(0, len(pendientes), LOTE):
        lote = pendientes[i : i + LOTE]
        vectores = _codificar(embedder, [_texto_proyecto(p) for p in lote])
        if vectores is None:
            return {"embebidos": hechos, "pendientes": len(pendientes) - hechos}
        for p, v in zip(lote, vectores, strict=True):
            p.embedding = v
            p.flags_calidad = {
                **(p.flags_calidad or {}),
                "texto_embebido_hash": _hash(_texto_proyecto(p)),
            }
        await session.flush()
        hechos += len(lote)
    return {"embebidos": hechos, "pendientes": 0}


async def embeber_demandas(session: AsyncSession, embedder, ids: list | None = None) -> dict:
    """With ids: recompute those demands. Without: fill every demand lacking an embedding."""
    q = select(Demanda)
    q = q.where(Demanda.id.in_(ids)) if ids is not None else q.where(Demanda.embedding.is_(None))
    demandas = (await session.scalars(q)).all()
    hechos = 0
    for i in range(0, len(demandas), LOTE):
        lote = demandas[i : i + LOTE]
        vectores = _codificar(embedder, [d.texto for d in lote])
        if vectores is None:
            return {"embebidos": hechos, "pendientes": len(demandas) - hechos}
        for d, v in zip(lote, vectores, strict=True):
            d.embedding = v
        await session.flush()
        hechos += len(lote)
    return {"embebidos": hechos, "pendientes": 0}


async def main() -> None:
    from app.agents.normalizer.__main__ import build_embedder
    from app.core.db import SessionLocal, engine
    from app.core.logging import setup_logging

    setup_logging()
    embedder = build_embedder()
    async with SessionLocal() as session:
        print(await embeber_cambiados(session, embedder))
        print(await embeber_demandas(session, embedder))
        await session.commit()
    await engine.dispose()


if __name__ == "__main__":
    asyncio.run(main())
