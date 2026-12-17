"""New baseline for migrated SIMAT cases after the snapshot changed. Usage: make simat-rebase."""

import asyncio

from app.core.db import SessionLocal, engine
from app.core.logging import setup_logging
from app.services.sync_simat import rebase


async def main() -> None:
    setup_logging()
    try:
        async with SessionLocal() as session:
            print(f"filas base escritas: {await rebase(session)}")
    finally:
        await engine.dispose()


if __name__ == "__main__":
    asyncio.run(main())
