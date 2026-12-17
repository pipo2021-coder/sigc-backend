"""Loads the entities under tuición (data/catalogs/tuicion.csv). Usage: make tuicion.

Runs after `make cargos APLICAR=1`: each entity points at its viceministerio's cargo.
"""

import asyncio

from sqlalchemy import select

from app.core.config import settings
from app.core.db import SessionLocal, engine
from app.core.logging import setup_logging
from app.models import Entidad
from app.services.tuicion import cargar_tuicion, leer_catalogo


async def main() -> None:
    setup_logging()
    filas = leer_catalogo()
    try:
        async with SessionLocal() as session:
            institucion_id = await session.scalar(
                select(Entidad.id).where(
                    Entidad.nombre == settings.admin_institucion, Entidad.padre_id.is_(None)
                )
            )
            if institucion_id is None:
                raise SystemExit(f"No existe la entidad {settings.admin_institucion!r}: make seed")
            print(await cargar_tuicion(session, filas, institucion_id))
            await session.commit()
    finally:
        await engine.dispose()


if __name__ == "__main__":
    asyncio.run(main())
