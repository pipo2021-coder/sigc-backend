"""CÓDICE jobs: `make codice-unidades` (default, daily), `make codice-documentos` (15 min)."""

import asyncio
import logging
import sys

from sqlalchemy import select

from app.core.config import settings
from app.core.db import SessionLocal, engine
from app.core.logging import setup_logging
from app.integrations.codice import (
    FUENTE_V2,
    connect_codice,
    entidades_configuradas,
    fuentes_activas,
)
from app.integrations.codice.documentos import cargar_documentos
from app.models.entidad import Entidad
from app.services.codice_unidades import (
    leer_oficinas,
    sincronizar_unidades,
    sincronizar_unidades_v2,
)

log = logging.getLogger("sigc.codice")


async def main() -> None:
    setup_logging()
    configuradas = entidades_configuradas()
    async with SessionLocal() as session:
        institucion_id = await session.scalar(
            select(Entidad.id).where(Entidad.nombre == settings.admin_institucion)
        )
        if institucion_id is None:
            raise RuntimeError(f"Institución no encontrada: {settings.admin_institucion}")
        for fuente, id_entidad in configuradas:
            # pymysql is blocking; the run is a short batch job, so no thread offload.
            with connect_codice(fuente) as conn:
                entidad, oficinas = leer_oficinas(conn, id_entidad)
            await sincronizar_unidades(
                session, fuente, entidad, oficinas, institucion_id,
                es_ministerio=(fuente, id_entidad) == configuradas[0],
            )  # fmt: skip
        await session.commit()  # a v2 failure below must not roll back the v1 sync
        if FUENTE_V2 in fuentes_activas():
            with connect_codice(FUENTE_V2) as conn:
                _, oficinas = leer_oficinas(conn, 1)
            await sincronizar_unidades_v2(session, oficinas, institucion_id)
        await session.commit()
    # Each Celery run gets a fresh event loop; pooled connections must not outlive this one.
    await engine.dispose()


async def main_documentos() -> None:
    setup_logging()
    async with SessionLocal() as session:
        fallas = []
        fuentes = entidades_configuradas()
        if FUENTE_V2 in fuentes_activas():
            fuentes = [*fuentes, (FUENTE_V2, 1)]
        for fuente, id_entidad in fuentes:
            try:
                with connect_codice(fuente) as conn:
                    await cargar_documentos(session, fuente, id_entidad, conn)
            except Exception as e:  # one source down must not block the other
                await session.rollback()
                log.error("CÓDICE %s: carga de documentos falló (%s)", fuente, type(e).__name__)
                fallas.append(fuente)
    await engine.dispose()
    if fallas:
        raise RuntimeError(f"Carga de documentos falló en: {", ".join(fallas)}")


async def main_respuestas() -> None:
    from app.services.respuestas import sincronizar

    setup_logging()
    try:
        async with SessionLocal() as session:
            resultado = await sincronizar(session)
        log.info("respuestas: %s", resultado)
    finally:
        await engine.dispose()
    if resultado.get("errores"):
        raise RuntimeError(f"Respuestas falló en: {", ".join(resultado['errores'])}")


if __name__ == "__main__":
    modo = sys.argv[1:]
    asyncio.run(
        main_documentos() if modo == ["documentos"]
        else main_respuestas() if modo == ["respuestas"]
        else main()
    )  # fmt: skip
