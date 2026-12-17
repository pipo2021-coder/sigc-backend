from celery import Celery
from celery.schedules import crontab
from celery.signals import setup_logging as celery_setup_logging

from app.core.config import settings
from app.core.logging import setup_logging

celery_app = Celery("sigc", broker=settings.redis_url, backend=settings.redis_url)
celery_app.conf.update(
    timezone="America/La_Paz",
    include=[
        "app.agents.normalizer.tasks",
        "app.agents.deadlines.tasks",
        "app.agents.escalamiento.tasks",
        "app.agents.detector.tasks",
        "app.agents.asociador.tasks",
        "app.agents.classifier.tasks",
        "app.agents.evaluador.tasks",
        "app.agents.riesgo.tasks",
        "app.agents.parecidos.tasks",
        "app.agents.recomendador.tasks",
        "app.agents.lectura_proyectos.tasks",
        "app.agents.competencia.tasks",
        "app.agents.arbol_causas.tasks",
        "app.agents.reiteracion.tasks",
        "app.agents.investigador.tasks",
        "app.integrations.codice.tasks",
        "app.workers.sync_tasks",
        "app.workers.prisma_tasks",
        "app.workers.etiquetas_tasks",
        "app.workers.bloqueos_tasks",
        "app.workers.medios_tasks",
        "app.workers.abc_tasks",
        "app.workers.urgente_tasks",
        "app.workers.salud_tasks",
    ],
    beat_schedule={
        # SPEC §4: deadlines run daily, before the working day starts in La Paz.
        "deadlines-diario": {"task": "deadlines.run", "schedule": crontab(hour=6, minute=0)},
        # Re-evaluates risk for active cases with no evaluation in 7 days.
        # Daily reminder to upload the missing scan of parked detector proposals.
        "recordar-documentos": {
            "task": "detector.recordar_documentos",
            "schedule": crontab(hour=8, minute=30),
        },
        # One digest per analyst with what needs their decision (spec B.7).
        "resumen-diario": {
            "task": "alertas.resumen_diario",
            "schedule": crontab(hour=8, minute=0),
        },
        # Daily photo of the report's dashboard figures (day-on-day change, growth), before it.
        "urgente-cifras-diarias": {
            "task": "urgente.cifras_diarias",
            "schedule": crontab(hour=6, minute=40),
        },
        # Morning report to the authority (e-mail + WhatsApp group), after the recommendations.
        "urgente-reporte-diario": {
            "task": "urgente.reporte_diario",
            "schedule": crontab(hour=settings.reporte_urgente_hora, minute=0),
        },
        # Catch-up until noon: a beat restart at 07:00, a failed build or group post (B4-09).
        # Off the 15-minute marks of the 07:00 job so the two do not start together.
        "urgente-reporte-reintento": {
            "task": "urgente.reporte_reintento",
            "schedule": crontab(
                hour=f"{settings.reporte_urgente_hora}-{settings.reporte_reintento_hasta_hora}",
                minute="5,20,35,50",
            ),
        },
        "riesgo-diario": {"task": "riesgo.diario", "schedule": crontab(hour=6, minute=30)},
        "arbol-causas": {"task": "arbol_causas.pendientes", "schedule": crontab(minute="25,55")},
        # Municipal traffic light snapshot, after the daily risk re-evaluation is queued.
        "semaforo-diario": {"task": "semaforo.diario", "schedule": crontab(hour=6, minute=45)},
        # Plain texts and recommendations for the urgent cases, before the morning report.
        "recomendador-urgentes": {
            "task": "recomendador.urgentes",
            "schedule": crontab(hour=6, minute=50),
        },
        # Delayed projects in a risk zone with no case, after the semáforo snapshot.
        "riesgo-preventivo": {"task": "riesgo.preventivo", "schedule": crontab(hour=7, minute=15)},
        # Ground-truth labels (CÓDICE route, case outcome, analyst), after the risk sweep.
        "etiquetas-diario": {"task": "etiquetas.diario", "schedule": crontab(hour=7, minute=0)},
        # Escalation ladder: one rung per 24 h without action (spec §2).
        # Blockade notices every calendar day; the service checks the hour and the daily marker.
        "bloqueos-diario": {"task": "bloqueos.diario", "schedule": crontab(minute=10)},
        "escalamiento-horario": {"task": "escalamiento.run", "schedule": crontab(minute="*/5")},
        # Political reading of PRISMA projects: re-reads only cases whose huella changed.
        "lectura-proyectos-horaria": {
            "task": "lectura_proyectos.revisar",
            "schedule": crontab(minute=20),
        },
        # News sites, read-only, polite (Sprint 10).
        "medios-leer": {
            "task": "medios.leer",
            "schedule": crontab(minute=settings.medios_leer_minuto),
        },
        # ABC road status, read-only (confirms blockades, flags unmatched reports).
        "abc-leer": {"task": "abc.leer", "schedule": crontab(minute="*/10")},
        # Heartbeat of beat + Redis + worker for Integraciones; its period is salud.LATIDO.
        "salud-latido": {"task": "salud.latido", "schedule": crontab(minute="*/5")},
        # Daily refresh of the ABC retenes and gas-station map layers.
        "abc-capas": {"task": "abc.capas", "schedule": crontab(hour=5, minute=0)},
        # Two minutes after each read: detect, group and propose the new notes.
        "medios-detectar": {
            "task": "medios.detectar",
            "schedule": crontab(minute=settings.medios_detectar_minuto),
        },
        # Article text of notes the filter discarded is dropped after 30 days.
        "medios-limpiar": {"task": "medios.limpiar", "schedule": crontab(hour=4, minute=30)},
        # PRISMA projects, read-only, daily before the working day (spec Etapa 1).
        "prisma-diario": {"task": "prisma.importar", "schedule": crontab(hour=5, minute=0)},
        "codice-unidades": {"task": "codice.unidades", "schedule": crontab(hour=5, minute=30)},
        "codice-documentos": {"task": "codice.documentos", "schedule": crontab(minute="*/15")},
        # Proposals parked without scan look for it again in CÓDICE (spec A.3b).
        "detector-rebuscar": {
            "task": "detector.rebuscar",
            "schedule": crontab(minute=10, hour="7-20"),
        },
        "codice-respuestas": {"task": "codice.respuestas", "schedule": crontab(minute="*/15")},
        "clasificar-casos": {"task": "classifier.casos", "schedule": crontab(minute="*/15")},
        # Retries alerts whose e-mail failed (SMTP down) without waiting for tomorrow.
        "alertas-reintento": {"task": "alertas.enviar", "schedule": crontab(minute="*/15")},
        # Retries escalation avisos (WhatsApp/e-mail) that failed or waited for configuration.
        "avisos-reintento": {"task": "avisos.enviar", "schedule": crontab(minute="*/15")},
        # Whole read of the SIMAT into staging for the Histórico, before the working day.
        "simat-extraer": {"task": "simat.extraer", "schedule": crontab(hour=4, minute=0)},
        # Fills the SIMAT queue; `sync-simat-enviar` sends it 5 min later.
        "sync-simat-encolar": {"task": "sync_simat.encolar", "schedule": crontab(minute="*/15")},
        # Read-only SIGC <-> SIMAT comparison for Calidad de datos.
        "simat-conciliar": {"task": "simat.conciliar", "schedule": crontab(hour=5, minute=30)},
        # Writes queued cases to the SIMAT (no-op unless SIMAT_ENVIO_ACTIVO).
        "sync-simat-enviar": {
            "task": "sync_simat.enviar",
            "schedule": crontab(minute="5,20,35,50"),
        },
    },
)


@celery_setup_logging.connect
def _logging(**_):
    setup_logging()
