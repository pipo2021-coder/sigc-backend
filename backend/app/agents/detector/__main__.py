"""Run the detector (make detect), its scan enrichment step (make enriquecer) or the re-check of
proposals waiting for their scan (rebuscar)."""

import asyncio
import sys

from app.agents.detector.agent import run
from app.core.db import SessionLocal, engine
from app.core.logging import setup_logging


async def main(paso: str = "run", ids=None) -> None:
    setup_logging()
    try:
        async with SessionLocal() as session:
            if paso in ("enriquecer", "rebuscar"):
                from app.agents.detector import enriquecer

                await getattr(enriquecer, paso)(session)
            else:
                await run(session, ids=ids)
    finally:
        # Each Celery run gets a fresh event loop; pooled connections must not outlive this one.
        await engine.dispose()


if __name__ == "__main__":
    asyncio.run(main(sys.argv[1] if len(sys.argv) > 1 else "run"))
