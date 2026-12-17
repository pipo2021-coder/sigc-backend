"""Run the classifier: `make classify` (SIMAT cases), `make classify-casos` (existing cases)."""

import asyncio
import sys
import uuid

from app.agents.classifier.agent import run
from app.agents.classifier.casos import reclasificar, run_casos
from app.core.db import SessionLocal, engine
from app.core.logging import setup_logging


async def main(modo: str = "simat", caso_ids=None, motivo=None) -> None:
    setup_logging()
    try:
        async with SessionLocal() as session:
            if caso_ids:
                await reclasificar(
                    session, [uuid.UUID(i) for i in caso_ids], motivo=motivo or "escalamiento"
                )
            else:
                await (run_casos if modo == "casos" else run)(session)
    finally:
        # Each Celery run gets a fresh event loop; pooled connections must not outlive this one.
        await engine.dispose()


if __name__ == "__main__":
    asyncio.run(main(sys.argv[1] if len(sys.argv) > 1 else "simat"))
