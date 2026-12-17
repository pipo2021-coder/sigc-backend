from app.services.salud import registrar
from app.workers.celery_app import celery_app


@celery_app.task(name="salud.latido")
def latido() -> None:
    """Beat scheduled it, Redis carried it and a worker ran it: the row of Integraciones that
    reads «Atrasada» when any of the three stops (B5-45)."""
    registrar("celery", True, 0)
