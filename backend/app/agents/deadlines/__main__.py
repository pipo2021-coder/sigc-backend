"""Run the deadlines agent once. Usage: make deadlines (Celery Beat runs it daily)."""

import asyncio

from app.agents.deadlines.agent import run
from app.core.db import SessionLocal, engine
from app.core.logging import setup_logging


async def main() -> None:
    setup_logging()
    async with SessionLocal() as session:
        await run(session)
    # Each Celery run gets a fresh event loop; pooled connections must not outlive this one.
    await engine.dispose()


if __name__ == "__main__":
    asyncio.run(main())
