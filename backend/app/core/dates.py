from datetime import UTC, date, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from app.core.config import settings

LA_PAZ = ZoneInfo("America/La_Paz")


def plazo_efectivo(objeto) -> date | None:
    """Internal deadline when set, else the external one (plazo / fecha_limite)."""
    return (
        objeto.plazo_interno
        or getattr(objeto, "plazo", None)
        or getattr(objeto, "fecha_limite", None)
    )


def _fecha_simulada() -> date | None:
    """Date in the simulated-clock file (dev only); None when the clock is off."""
    if not settings.sigc_reloj_archivo:
        return None
    archivo = Path(settings.sigc_reloj_archivo)
    try:
        texto = archivo.read_text().strip()
    except FileNotFoundError:  # also if `make sim-apagar` deletes it between calls
        return None
    if settings.sigc_entorno == "produccion":
        raise RuntimeError("Reloj simulado prohibido en producción: borre el archivo del reloj.")
    if not texto:
        return None
    try:
        return date.fromisoformat(texto)
    except ValueError:
        raise ValueError(f"Reloj simulado inválido en {archivo}: se esperaba AAAA-MM-DD.") from None


def reloj_simulado() -> bool:
    """True while the dev simulated clock is on (never in production: _fecha_simulada raises)."""
    return _fecha_simulada() is not None


def ahora() -> datetime:
    """Timezone-aware UTC now; with the simulated clock on, the simulated date at the real
    time of day in La Paz. The one place app code reads the time (except auth/invitations)."""
    real = datetime.now(LA_PAZ)
    simulada = _fecha_simulada()
    if simulada is None:
        return real.astimezone(UTC)
    return datetime.combine(simulada, real.timetz()).astimezone(UTC)


def hoy_la_paz() -> date:
    """Deadlines are calendar days in Bolivia, not in the server's (UTC) clock."""
    return ahora().astimezone(LA_PAZ).date()
