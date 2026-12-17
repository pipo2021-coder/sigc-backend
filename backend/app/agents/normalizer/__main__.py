"""Run the normalizer over staging. Usage: make normalize."""

import asyncio
import logging

from app.agents.normalizer.agent import run
from app.agents.normalizer.orgs import LiteLLMEmbedder
from app.core.config import settings
from app.core.db import SessionLocal, engine
from app.core.logging import setup_logging

log = logging.getLogger("sigc.agents.normalizer")


def build_embedder():
    if not settings.embeddings_enabled:
        return None
    if not settings.openai_api_key:
        log.warning("OPENAI_API_KEY no definida: se unen organizaciones solo con reglas")
        return None
    return LiteLLMEmbedder(
        settings.embedding_model, settings.embedding_dimensions, settings.openai_api_key
    )


async def main() -> None:
    setup_logging()
    async with SessionLocal() as session:
        await run(session, build_embedder())
    # Each Celery run gets a fresh event loop; pooled connections must not outlive this one.
    await engine.dispose()


if __name__ == "__main__":
    asyncio.run(main())
