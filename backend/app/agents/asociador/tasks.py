import asyncio

from app.workers.celery_app import celery_app


@celery_app.task(name="asociador.run")
def ejecutar_asociador() -> None:
    from app.agents.asociador.__main__ import main

    asyncio.run(main())
