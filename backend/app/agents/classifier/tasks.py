import asyncio

from app.workers.celery_app import celery_app


@celery_app.task(name="classifier.casos")
def clasificar_casos(caso_ids: list[str] | None = None, motivo: str | None = None) -> None:
    """Beat sweep without arguments; with `caso_ids` it re-classifies exactly those cases."""
    from app.agents.classifier.__main__ import main
    from app.services.fallas import vigilar

    vigilar("modelo_ia", lambda: asyncio.run(main("casos", caso_ids, motivo)))
