import asyncio

from app.workers.celery_app import celery_app


@celery_app.task(name="normalizer.run")
def run_normalizer() -> None:
    from app.agents.normalizer.__main__ import main

    asyncio.run(main())
