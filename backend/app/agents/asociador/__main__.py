"""Run the asociador (make asociar)."""

import asyncio

from app.agents.asociador.agent import run
from app.core.db import SessionLocal, engine
from app.core.logging import setup_logging


async def main() -> None:
    setup_logging()
    try:
        async with SessionLocal() as session:
            await run(session)
    finally:
        await engine.dispose()  # each Celery run gets a fresh event loop


if __name__ == "__main__":
    asyncio.run(main())
