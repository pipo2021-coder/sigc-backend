"""Working calendar: holidays (catalog `feriado` kept by the admin, plus the legacy FERIADOS
variable) and the office hours in La Paz that the escalation ladder and its avisos keep."""

import logging
import time
from datetime import date, datetime, timedelta

import psycopg

from app.core.config import settings
from app.core.dates import LA_PAZ

log = logging.getLogger("sigc.services.calendario")
_TTL = 300.0  # seconds a process keeps the catalog before reading it again
_catalogo: tuple[float, frozenset[date]] | None = None


def _leer() -> frozenset[date]:
    # shortcut: a blocking read (a few ms, once per _TTL and process) so the many sync callers of
    # feriados() stay sync; move to an async loader if the catalog ever grows or changes often.
    with psycopg.connect(settings.database_url.replace("+asyncpg", ""), connect_timeout=5) as c:
        return frozenset(f for (f,) in c.execute("SELECT fecha FROM feriado"))


def feriados() -> set[date]:
    global _catalogo  # noqa: PLW0603
    if _catalogo is None or time.monotonic() - _catalogo[0] > _TTL:
        try:
            _catalogo = (time.monotonic(), _leer())
        except Exception:  # a database hiccup must not stop deadlines: keep what we had
            log.exception("calendario: no se pudo leer el catálogo de feriados")
            _catalogo = (time.monotonic(), _catalogo[1] if _catalogo else frozenset())
    env = {date.fromisoformat(f.strip()) for f in settings.feriados.split(",") if f.strip()}
    return env | _catalogo[1]


def olvidar() -> None:
    """The catalog changed in this process: read it again on the next call."""
    global _catalogo  # noqa: PLW0603
    _catalogo = None


def es_habil(dia: date) -> bool:
    return dia.weekday() < 5 and dia not in feriados()


def proxima_apertura(ahora: datetime) -> datetime | None:
    """None inside office hours (business day, ESCALAMIENTO_HORA_INICIO to _FIN, La Paz) or with
    ESCALAMIENTO_SOLO_HABIL off; otherwise the moment the office opens next."""
    if not settings.escalamiento_solo_habil:
        return None
    local = ahora.astimezone(LA_PAZ)
    inicio, fin = settings.escalamiento_hora_inicio, settings.escalamiento_hora_fin
    if es_habil(local.date()) and inicio <= local.hour < fin:
        return None
    dia = local.date()
    if not es_habil(dia) or local.hour >= fin:
        dia += timedelta(days=1)
        while not es_habil(dia):
            dia += timedelta(days=1)
    return datetime(dia.year, dia.month, dia.day, inicio, tzinfo=LA_PAZ)


def en_horario(ahora: datetime) -> bool:
    return proxima_apertura(ahora) is None
