import asyncio
import logging

from app.services.fallas import vigilar
from app.workers.celery_app import celery_app


@celery_app.task(name="codice.unidades")
def sincronizar_unidades_codice() -> None:
    from app.integrations.codice.__main__ import main

    vigilar("codice", lambda: asyncio.run(main()), "unidades")


@celery_app.task(name="codice.documentos")
def cargar_documentos_codice() -> None:
    from app.integrations.codice.__main__ import main_documentos

    try:
        vigilar("codice", lambda: asyncio.run(main_documentos()), "documentos")
    finally:  # one source failing must not hold back the documents the other one loaded
        try:
            ejecutar_detector.delay()  # evaluated right away, like deadlines -> alertas
        except Exception:  # must not replace the load error; the next load chains it again
            logging.getLogger("sigc.codice").exception("no se pudo encolar detector.run")


@celery_app.task(name="detector.run")
def ejecutar_detector() -> None:
    from app.agents.detector.__main__ import main

    try:
        asyncio.run(main())
    finally:  # scans are read, and HDRs matched to manual cases, even if this run failed
        try:
            enriquecer_detector.delay()
        except Exception:  # must not replace the detector error; the next run chains it again
            logging.getLogger("sigc.codice").exception("no se pudo encolar detector.enriquecer")
        try:
            from app.agents.asociador.tasks import ejecutar_asociador

            ejecutar_asociador.delay()
        except Exception:  # same: an asociador import or queue error must not skip the rest
            logging.getLogger("sigc.codice").exception("no se pudo encolar asociador.run")


@celery_app.task(name="detector.enriquecer")
def enriquecer_detector() -> None:
    from app.agents.detector.__main__ import main

    asyncio.run(main("enriquecer"))


@celery_app.task(name="detector.rebuscar")
def rebuscar_documentos() -> None:
    from app.agents.detector.__main__ import main

    asyncio.run(main("rebuscar"))


@celery_app.task(name="codice.respuestas")
def sincronizar_respuestas_codice() -> None:
    from app.integrations.codice.__main__ import main_respuestas

    vigilar("codice", lambda: asyncio.run(main_respuestas()), "respuestas")
