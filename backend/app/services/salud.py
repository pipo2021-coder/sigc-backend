"""Health of the external integrations: every call is recorded in `consulta_integracion` by the
integration that makes it (`medir`), and the screen reads one summary row per system.

Telemetry, not business data: Core inserts (no `auditoria`, like `sala`), real clock (the
simulated one is for cases), and `registrar` never raises so an outage of our own Postgres cannot
break a call to an external system."""

import asyncio
import logging
import re
import time
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path

from sqlalchemy import create_engine, delete, func, insert, make_url, null, select, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.pool import NullPool

from app.core.audit import audit_bulk
from app.core.config import settings
from app.core.dates import LA_PAZ
from app.models import ConsultaIntegracion, StagingCodiceDocumento, SyncSimat
from app.models.sync import EstadoSync
from app.services.fallas import _resumen

log = logging.getLogger("sigc.salud")
RETENCION = timedelta(days=7)
VENTANA = timedelta(hours=24)
_CLAVE_API = re.compile(r"sk-[A-Za-z0-9_-]{6,}")  # provider errors echo the key they rejected


def _v1(nombre: str) -> bool:
    return bool(settings.codice_db_host) and nombre in settings.codice_db_names.split(",")


def _escaneos() -> bool:
    # The host has a default, so the private key is what tells an environment that reads scans.
    return bool(settings.escaneos_ssh_host) and Path(settings.escaneos_ssh_key).is_file()


def _whatsapp() -> bool:  # the three values integrations/whatsapp needs to send
    return bool(
        settings.evolution_api_url
        and settings.evolution_instance_name
        and settings.evolution_api_key
    )


# (key, label, configured?) in screen order. Keys are what the integrations pass to `medir`.
# "Configured" is only the connection data; the on/off switches are in `INTERRUPTORES`.
SISTEMAS: list[tuple[str, str, Callable[[], bool]]] = [
    ("codice2", "CÓDICE v1 · codice2", lambda: _v1("codice2")),
    ("codice_emapa", "CÓDICE v1 · codice_emapa", lambda: _v1("codice_emapa")),
    ("codice_v2", "CÓDICE v2 (Postgres)", lambda: bool(settings.codice_v2_db_host)),
    ("minio", "CÓDICE v2 · archivos (MinIO)", lambda: bool(settings.minio_access_key)),
    ("escaneos", "CÓDICE v1 · escaneos (SFTP)", _escaneos),
    ("simat_lectura", "SIMAT · lectura (MySQL)", lambda: bool(settings.simat_db_host)),
    ("simat_envio", "SIMAT · envío (MySQL)", lambda: bool(settings.simat_escritura_host)),
    # not a call: what waits in `sync_simat` (B5-45), read from our own database
    ("simat_cola", "SIMAT · cola de envío", lambda: bool(settings.simat_escritura_host)),
    ("prisma", "PRISMA (datos_poa)", lambda: bool(settings.prisma_db_host)),
    ("core_rrhh", "CORE · funcionarios", lambda: bool(settings.core_db_host)),
    # one row per model called (`modelo_ia:<modelo>`); this one stands in while none was
    ("modelo_ia", "Modelo de IA", lambda: True),
    ("embeddings", "Embeddings", lambda: bool(settings.openai_api_key)),
    ("medios", "Medios (sitios de prensa)", lambda: True),
    ("abc", "ABC transitabilidad", lambda: bool(settings.abc_api_url)),
    # the daily download of the map layers: apart, so it does not pass for a reading
    ("abc_capas", "ABC · capas del mapa", lambda: bool(settings.abc_api_url)),
    ("smtp", "Correo (SMTP)", lambda: bool(settings.smtp_host)),
    ("whatsapp", "WhatsApp (Evolution)", _whatsapp),
    # written by the report itself (B4-09): red when an authority has no report today
    ("reporte_diario", "Reporte diario a la autoridad", lambda: True),
    # written by the `salud.latido` task: beat, Redis and a worker are alive (B5-45)
    ("celery", "Tareas programadas (worker y beat)", lambda: True),
]  # fmt: skip

# Switched off reads «Apagada» at once, whatever its last row says (B5-33): key -> (on?, why).
INTERRUPTORES: dict[str, tuple[Callable[[], bool], str]] = {
    "embeddings": (lambda: settings.embeddings_enabled, "Los embeddings están apagados."),
    "medios": (lambda: settings.medios_activo, "El monitor de medios está apagado."),
    "abc": (lambda: settings.abc_activo, "La lectura de la ABC está apagada."),
    "abc_capas": (lambda: settings.abc_activo, "La lectura de la ABC está apagada."),
    "simat_envio": (
        lambda: settings.simat_envio_activo,
        "El envío al SIMAT está apagado; la conciliación diaria sí lo lee.",
    ),
    "simat_cola": (lambda: settings.simat_envio_activo, "El envío al SIMAT está apagado."),
}
# What `latencia_ms` is: one call ("llamada", the default), a whole run ("corrida") or nothing.
MIDE: dict[str, str | None] = {
    "medios": "corrida",
    "prisma": "corrida",
    "reporte_diario": None,
    "simat_cola": None,
    "celery": None,
}
# Switched off and still called by a task: the daily conciliation reads the SIMAT with sending off.
_SIGUE_LEYENDO = {"simat_envio"}
LATIDO = timedelta(minutes=5)  # beat entry `salud-latido`
ENVIO_SIMAT = timedelta(minutes=15)  # beat entry `sync-simat-enviar`
MODELO = "modelo_ia"
# Agents with a switch: said on the model rows, since an agent that is off calls nothing.
AGENTES = {
    "recomendador": lambda: settings.recomendador_activo,
    "consultor": lambda: settings.consultor_activo,
    "riesgo": lambda: settings.riesgo_activo,
}


def _cada(minuto: str) -> timedelta:
    """Period of a crontab minute field: `*/15`, `5,35`, `7` or `*`."""
    minuto = minuto.strip()
    if minuto == "*":
        return timedelta(minutes=1)
    if minuto.startswith("*/"):
        return timedelta(minutes=int(minuto[2:]))
    return timedelta(minutes=60 // len(minuto.split(",")))


def periodo(sistema: str) -> timedelta | None:
    """How often a scheduled task calls this system (Celery beat); None = only when needed.
    Past two periods without a call it reads «Atrasada» (B5-36)."""
    if sistema in ("codice2", "codice_emapa"):
        # only the bases a task reads; one that is listed and has no entity is read on demand
        leidas = {p.split(":")[0].strip() for p in settings.codice_entidades.split(",")}
        return timedelta(minutes=15) if sistema in leidas else None
    if sistema == "medios":
        return _cada(settings.medios_leer_minuto)
    return {
        "codice_v2": timedelta(minutes=15),
        "abc": timedelta(minutes=10),
        "abc_capas": timedelta(days=1),
        "prisma": timedelta(days=1),
        # the daily conciliation connects even with nothing to send
        "simat_envio": timedelta(days=1),
        # the nightly extraction (`simat.extraer`, B5-23)
        "simat_lectura": timedelta(days=1),
        "reporte_diario": timedelta(days=1),
        "celery": LATIDO,
    }.get(sistema)


# A failed call leaves three things. The log gets the driver's text (it can carry the server's
# address, the database user or an e-mail). The row keeps only the error class and a code
# (`sin_detalle`). The screen shows a sentence (`frase_error`).
_EXCEPCION = re.compile(r"([A-Za-z_][A-Za-z0-9_.]*)(?:: (.*))?", re.DOTALL)
_HTTP = re.compile(r"respondió (\d{3})")
_ERRNO = re.compile(r"\((\d{3,4})[,)]")
_SQLSTATE = re.compile(r"sqlstate \w+")
# Exceptions the SIGC raises with a text of its own (no address, no user): kept whole.
_PROPIAS = {"AbcError", "WhatsAppError", "WhatsAppIncierto"}
# (what the driver's text or the stored code looks like, the code kept in the row, the sentence)
_CAUSAS: list[tuple[re.Pattern, str, str]] = [
    (re.compile(p, re.IGNORECASE), codigo, frase)
    for p, codigo, frase in [
        (
            r"recipientsrefused|destinatario rechazado",
            "destinatario rechazado",
            "El servidor de correo rechazó al destinatario.",
        ),
        (
            r"nosuchbucket|depósito inexistente",
            "depósito inexistente",
            "El depósito de archivos configurado no existe.",
        ),
        (
            r"no está configurad|no es una línea|no configurado|configuración",
            "configuración",
            "Falta o es inválida la configuración.",
        ),
        # (2013): MariaDB dropped the connection during the query, which is how its read
        # timeout shows; 57014: Postgres cancelled the statement
        (
            r"timeout|timed out|querycanceled|tiempo|\(2013\)|sqlstate 57014",
            "tiempo agotado",
            "Tiempo agotado: no respondió a tiempo.",
        ),
        (
            r"authentication|access ?denied|incorrect api key|unauthorized|permission"
            r"|insufficientprivilege|\b40[13]\b|\(1045|\(1044\)|\(1142\)|\(1143\)|sqlstate 42501"
            r"|invalidpassword|credencial rechazada",
            "credencial rechazada",
            "Credencial rechazada o sin permiso.",
        ),
        (
            r"ratelimit|\b429\b|too many requests|límite de uso",
            "límite de uso",
            "Límite de uso alcanzado.",
        ),
        # sqlstate 08…, (2006) and a driver error without a code: the connection was lost
        (
            r"refused|can't connect|could not connect|connection failed|connecterror|unreachable"
            r"|name or service|getaddrinfo|no route|connection reset|\(2003|no disponible"
            r"|\(2006\)|sqlstate 08|sin conexión",
            "sin conexión",
            "No responde: no se pudo conectar.",
        ),
        (
            r"undefined|does not exist|unknown column|syntax|\(1054|\(1146|sqlstate 42"
            r"|consulta rechazada",
            "consulta rechazada",
            "La consulta falló: el sistema respondió, pero no con lo esperado.",
        ),
    ]
]
_YA_ES_CODIGO = re.compile(r"\(\d{3,4}\)|sqlstate \w+")


def sin_detalle(error: str) -> str:
    """What `consulta_integracion.error` keeps of a failed call: the error class and a code,
    never the driver's text (host, database user, e-mail). A sentence the SIGC itself wrote (no
    `Clase: …` shape), an exception of its own and a text that is already a code stay as they
    are."""
    m = _EXCEPCION.fullmatch(error)
    if not m or m.group(1) in _PROPIAS:
        return error
    clase, resto = m.group(1), m.group(2) or ""
    if _YA_ES_CODIGO.fullmatch(resto):
        return error
    for patron, codigo, _ in _CAUSAS:
        if patron.search(error):
            return f"{clase}: {codigo}"
    for patron in (_ERRNO, _SQLSTATE, _HTTP):
        if n := patron.search(resto):
            texto = n.group(0)
            return f"{clase}: {f'({n.group(1)})' if patron is _ERRNO else texto}"
    return clase


def frase_error(error: str | None) -> str | None:
    """A failed call as a Spanish sentence (B5-39), from the stored code or from a row written
    before the codes. What the SIGC itself wrote stays as it is."""
    if not error or not _EXCEPCION.fullmatch(error):
        return error
    for patron, _, frase in _CAUSAS:
        if patron.search(error):
            return frase
    if m := _HTTP.search(error):
        return f"El servicio respondió con un error ({m.group(1)})."
    return "Falló la consulta. En el registro del servidor queda el tipo de error."


_engine = None


def _motor():
    """Sync engine (psycopg, already a dependency): most call sites are blocking drivers inside
    async code, and a forked Celery worker must not inherit pooled connections (NullPool)."""
    global _engine
    if _engine is None:
        url = make_url(settings.database_url.replace("+asyncpg", "+psycopg"))
        # A stuck own Postgres must not hold the measured call (or the event loop) for minutes.
        _engine = create_engine(url.update_query_dict({"connect_timeout": "3"}), poolclass=NullPool)
    return _engine


def registrar(sistema: str, ok: bool, latencia_ms: int, error: str | None = None) -> None:
    if error:
        # the driver's text goes to the log only (without URL credentials or API keys);
        # the row keeps the class and a code, and the screen shows a sentence
        crudo = _CLAVE_API.sub("sk-***", _resumen(error))
        log.warning("integracion %s: %s", sistema, crudo)
        error = sin_detalle(crudo)
    try:
        with _motor().begin() as conn:
            conn.execute(
                insert(ConsultaIntegracion).values(
                    sistema=sistema,
                    at=datetime.now(UTC),
                    ok=ok,
                    latencia_ms=latencia_ms,
                    error=error,
                )
            )
    except Exception as e:  # noqa: BLE001 — metering never breaks the call it measures
        log.warning("salud: no se pudo registrar %s: %s", sistema, e)


class _Medicion:
    def __init__(self, sistema: str, ok_si: tuple[type[BaseException], ...]):
        self.sistema, self.ok_si = sistema, ok_si

    def __enter__(self):
        self.t0 = time.perf_counter()
        return self

    def _resultado(self, exc) -> tuple[bool, int, str | None]:
        ok = exc is None or isinstance(exc, self.ok_si)
        latencia = int((time.perf_counter() - self.t0) * 1000)
        return ok, latencia, None if ok else f"{type(exc).__name__}: {exc}"

    def __exit__(self, exc_type, exc, tb):
        registrar(self.sistema, *self._resultado(exc))
        return False

    async def __aenter__(self):
        return self.__enter__()

    async def __aexit__(self, exc_type, exc, tb):
        await asyncio.to_thread(registrar, self.sistema, *self._resultado(exc))  # off the loop
        return False


def medir(sistema: str, ok_si: tuple[type[BaseException], ...] = ()) -> _Medicion:
    """`with medir("prisma"):` or `async with medir("abc"):` around the call. The exception is
    re-raised; one in `ok_si` (e.g. a missing file) counts as "the server answered"."""
    return _Medicion(sistema, ok_si)


def encendido(sistema: str) -> bool:
    """False when its switch is off. The one meaning of «apagada», for Calidad de datos too."""
    return INTERRUPTORES.get(sistema, (lambda: True, None))[0]()


SIN_FUENTES = "No hay fuentes de medios encendidas."  # written by the reader of Medios


def _estado(sistema: str, configurado: bool, u, ahora: datetime) -> tuple[str, str | None]:
    """State of one row and the note under it. Off and not configured win over any old row."""
    encendido, motivo = INTERRUPTORES.get(sistema, (lambda: True, None))
    if not encendido():
        return "apagada", motivo
    if not configurado:
        return "sin_configurar", None
    if u is None:
        return "sin_consultar", None
    if u.ok and u.error == SIN_FUENTES:  # nothing to read is not a failure: off, with its reason
        return "apagada", SIN_FUENTES
    cada = periodo(sistema)
    if cada and ahora - u.at > 2 * cada:  # its task stopped: the last answer says nothing of now
        return "atrasada", None
    if not u.ok:
        return "con_error", None
    # B3-52: it answered, with part of it down (medios: N sources)
    return ("parcial" if u.error else "arriba"), None


def _fila(sistema: str, etiqueta: str, configurado: bool, u, cuentas, ahora: datetime) -> dict:
    estado, detalle = _estado(sistema, configurado, u, ahora)
    cada = periodo(sistema)
    mide = MIDE.get(sistema.split(":")[0], "llamada")
    total, fallos, parciales = cuentas.get(sistema, (0, 0, 0))
    vigente = estado not in ("apagada", "sin_configurar")
    al_dia = vigente or sistema in _SIGUE_LEYENDO  # its last row still says something of now
    return {
        "sistema": sistema,
        "etiqueta": etiqueta,
        "configurado": vigente,
        "estado": estado,
        "detalle": detalle,
        "periodo_s": int(cada.total_seconds()) if cada else None,
        # off or not configured: neither when it was last called nor how long it took (it would
        # read «hace 20 días») nor its old error, unless a task still calls it
        "ultima_consulta_at": u.at.isoformat() if u and al_dia else None,
        "mide": mide,
        # 0 is what the rows that are not a call carry (the report, a discarded ABC answer)
        "latencia_ms": (u.latencia_ms or None) if u and mide and al_dia else None,
        "ultimo_error": frase_error(u.error) if u and al_dia else None,
        "consultas_24h": total,
        "fallos_24h": fallos,
        "parciales_24h": parciales,
    }


async def _reporte_diario(session: AsyncSession, fila: dict, ahora: datetime) -> dict:
    """What today's report did: «Enviado a N de M a las HH:MM», read from the alerts themselves
    (B6-04). Nothing to say before the report is armed."""
    from app.services import reporte_urgente  # noqa: PLC0415  (cycle)

    r = await reporte_urgente.resumen_envio(session, ahora.astimezone(LA_PAZ).date())
    if not (r["enviadas"] or r["fallidas"]):
        return fila
    detalle = f"Enviado a {r['enviadas']} de {r['total']}"
    if r["ultima"]:
        detalle += f" a las {r['ultima'].astimezone(LA_PAZ):%H:%M}"
    if r["fallidas"]:
        detalle += f" · {r['fallidas']} sin enviar"
    return fila | {"detalle": detalle}


async def _cola_simat(session: AsyncSession, fila: dict, ahora: datetime) -> dict:
    """What waits in `sync_simat`: it tells whether a SIMAT that is down is holding sends back."""
    s = SyncSimat
    pendientes, con_error, mas_antigua = (
        await session.execute(
            select(
                func.count().filter(s.estado == EstadoSync.pendiente),
                func.count().filter(s.estado == EstadoSync.error),
                func.min(s.created_at).filter(s.estado == EstadoSync.pendiente),
            )
        )
    ).one()
    partes = []
    if pendientes:
        partes.append(f"{pendientes} pendiente{'s' if pendientes != 1 else ''}")
    if con_error:
        partes.append(f"{con_error} con error")
    detalle = " · ".join(partes) or "Nada en espera."
    if fila["estado"] == "apagada":
        detalle = f"{fila['detalle']} {pendientes} en cola sin enviar." if pendientes else None
        detalle = detalle or fila["detalle"]
    elif fila["estado"] != "sin_configurar":
        if mas_antigua and ahora - mas_antigua > 2 * ENVIO_SIMAT:
            fila["estado"] = "atrasada"
        elif con_error:
            fila["estado"] = "parcial"
        else:
            fila["estado"] = "arriba"
    return fila | {
        "detalle": detalle,
        "periodo_s": int(ENVIO_SIMAT.total_seconds()),
        "consultas_24h": None,
        "fallos_24h": None,
        "parciales_24h": None,
        "cola": {
            "pendientes": pendientes,
            "con_error": con_error,
            "mas_antigua_at": mas_antigua.isoformat() if mas_antigua else None,
        },
    }


# A document is parked after three failures in a row, of the read in CÓDICE or of its evaluation:
# the text fits both. The last sentence depends on whether the reader may retry.
APARCADOS = (
    "El detector dejó de reintentar {n} tras tres fallos seguidos, al leerlo en CÓDICE o al "
    "evaluarlo. Si es un pliego o un acuerdo, cárguelo desde «Cargar pliego o acuerdo». {que}"
)
PUEDE_REINTENTAR = "Puede devolverlo al detector con «Reintentar la lectura»."
NO_PUEDE_REINTENTAR = "Avise a un administrador del ministerio para que lo devuelva al detector."


def _aparcado():
    return StagingCodiceDocumento.evaluacion["tipo"].astext == "fallido"


async def _aparcados(session: AsyncSession, con_documentos: bool) -> dict[str, dict]:
    """Documents the detector parked after MAX_FALLOS failures (`evaluacion.tipo == "fallido"`),
    per CÓDICE source. No other screen shows them. Which documents they are is told only to the
    institution that owns them (rule 8); the count is for everyone, like the row."""
    s = StagingCodiceDocumento
    filas = await session.execute(
        select(s.archivo, s.payload).where(_aparcado()).order_by(s.created_at.desc())
    )
    out: dict[str, dict] = {}
    for fuente, payload in filas:
        d = out.setdefault(fuente, {"total": 0, "documentos": []})
        d["total"] += 1
        if con_documentos and len(d["documentos"]) < 10:
            d["documentos"].append({"codigo": payload.get("codigo"), "nur": payload.get("nur")})
    return out


async def reintentar_aparcados(session: AsyncSession, fuente: str) -> int:
    """Hands the parked documents of one source back to the detector: its next run reads them
    again, with the failure count at zero."""
    s = StagingCodiceDocumento
    filas = (
        await session.execute(select(s.id, s.payload).where(_aparcado(), s.archivo == fuente))
    ).all()
    if filas:
        ids = [fila_id for fila_id, _ in filas]
        await session.execute(update(s).where(s.id.in_(ids)).values(evaluacion=null()))
        codigos = [payload.get("codigo") or str(payload.get("id")) for _, payload in filas]
        audit_bulk(
            session,
            s.__tablename__,
            {"reintentar_detector": len(ids), "fuente": fuente, "codigos": codigos},
        )
        await session.commit()
    return len(filas)


async def resumen(
    session: AsyncSession, propia: bool = False, reintenta: bool = False
) -> list[dict]:
    """One entry per system in `SISTEMAS` order (one per model called); also prunes rows older
    than `RETENCION`. `propia`: the user is of the institution that owns the SIMAT and CÓDICE
    cases, so the parked documents are named. `reintenta`: and may hand them back to the detector
    (an administrator of that institution)."""
    ahora = datetime.now(UTC)
    c = ConsultaIntegracion
    # The newest row of each system outlives the retention: it is what says since when a
    # scheduled reader is late (with none left it would read «Sin consultar»).
    ultimas_ids = select(func.max(c.id)).group_by(c.sistema)
    await session.execute(delete(c).where(c.at < ahora - RETENCION, c.id.not_in(ultimas_ids)))
    ultimas = {
        f.sistema: f
        for f in await session.scalars(
            select(c).distinct(c.sistema).order_by(c.sistema, c.at.desc())
        )
    }
    cuentas = {
        sistema: (total, fallos, parciales)
        for sistema, total, fallos, parciales in await session.execute(
            select(
                c.sistema,
                func.count(),
                func.count().filter(c.ok.is_(False)),
                # a run that worked but left a warning (medios: some sources failed): B5-37
                func.count().filter(c.ok.is_(True), c.error.is_not(None), c.error != SIN_FUENTES),
            )
            .where(c.at >= ahora - VENTANA)
            .group_by(c.sistema)
        )
    }
    filas = []
    for sistema, etiqueta, configurado in SISTEMAS:
        if sistema == MODELO:
            filas += _modelos(ultimas, cuentas, ahora)
            continue
        fila = _fila(sistema, etiqueta, bool(configurado()), ultimas.get(sistema), cuentas, ahora)
        if sistema == "simat_cola":
            fila = await _cola_simat(session, fila, ahora)
        elif sistema == "reporte_diario":
            fila = await _reporte_diario(session, fila, ahora)
        filas.append(fila)
    for fuente, aparcados in (await _aparcados(session, propia)).items():
        if fila := next((f for f in filas if f["sistema"] == fuente), None):
            n = aparcados["total"]
            fila["aparcados"] = aparcados | {"puede_reintentar": reintenta}
            fila["detalle"] = APARCADOS.format(
                n="1 documento" if n == 1 else f"{n} documentos",
                que=PUEDE_REINTENTAR if reintenta else NO_PUEDE_REINTENTAR,
            )
            if fila["estado"] == "arriba":
                fila["estado"] = "parcial"
    await _prisma_incompleta(session, next(f for f in filas if f["sistema"] == "prisma"))
    await _extraccion_fallida(session, next(f for f in filas if f["sistema"] == "simat_lectura"))
    envio, cola = (
        next(f for f in filas if f["sistema"] == k) for k in ("simat_envio", "simat_cola")
    )
    if envio["estado"] == "arriba" and cola["cola"]["con_error"]:
        # the connection works and rows are refused one by one (B5-34)
        envio["estado"] = "parcial"
        envio["detalle"] = f"{cola['cola']['con_error']} envíos con error en la cola."
    await session.commit()
    return filas


async def _prisma_incompleta(session: AsyncSession, fila: dict) -> None:
    """PRISMA answered and the load came short (B5-04): not «Arriba», the same words Proyectos
    uses. `services.prisma.ultima_carga` is the one reading of it."""
    from app.services.prisma import ultima_carga  # lazy: prisma's integration imports this module

    if fila["estado"] != "arriba":
        return
    carga = await ultima_carga(session)
    if carga and carga["incompleta"]:
        fila["estado"] = "parcial"
        # a load from before B5-04 has the warning and no counts
        cuanto = (
            f": {carga['leidos']} de {carga['vigentes']} proyectos"
            if carga["leidos"] is not None and carga["vigentes"] is not None
            else ""
        )
        fila["detalle"] = f"La última carga de PRISMA llegó incompleta{cuanto}."


async def _extraccion_fallida(session: AsyncSession, fila: dict) -> None:
    """The SIMAT accepted the connection and the nightly reading failed afterwards (B5-23, B5-35):
    the Histórico keeps the previous copy and dates the failure; this row says it too."""
    from app.api.simat_historico import _extraccion  # the one reading of it; lazy: api layer

    if fila["estado"] != "arriba":
        return
    if fallo := (await _extraccion(session))["fallo"]:
        cuando = datetime.fromisoformat(fallo).astimezone(LA_PAZ).strftime("%d/%m/%Y %H:%M")
        fila["estado"] = "parcial"
        fila["detalle"] = (
            f"La última lectura del SIMAT falló ({cuando}); se conserva la copia anterior."
        )


def _modelos(ultimas: dict, cuentas: dict, ahora: datetime) -> list[dict]:
    """One row per model called (B5-44), the main one first. A model that is no longer in the
    settings (an evaluation, a change of model) is shown for the retention window as not
    configured, so its last error does not count in the summary, and then leaves the screen."""
    apagados = sorted(nombre for nombre, activo in AGENTES.items() if not activo())
    nota = f"Agentes apagados: {', '.join(apagados)}." if apagados else None
    configurados = {f"{MODELO}:{m}" for m in (settings.llm_model, settings.medios_modelo_triaje)}
    claves = sorted(
        (
            k
            for k, u in ultimas.items()
            if k.startswith(f"{MODELO}:") and (k in configurados or ahora - u.at <= RETENCION)
        ),
        key=lambda k: (k != f"{MODELO}:{settings.llm_model}", k),
    )
    if not claves:  # rows written before the key carried the model, or no call yet
        return [
            _fila(MODELO, "Modelo de IA", True, ultimas.get(MODELO), cuentas, ahora)
            | {"detalle": nota}
        ]
    filas = []
    for k in claves:
        etiqueta = f"Modelo de IA · {k.split(':', 1)[1].split('/')[-1]}"
        fila = _fila(k, etiqueta, k in configurados, ultimas[k], cuentas, ahora)
        if k not in configurados:
            fila["detalle"] = "Este modelo ya no está configurado."
        filas.append(fila)
    if claves[0] in configurados:
        filas[0]["detalle"] = nota
    return filas


async def estado_de(session: AsyncSession, sistema: str) -> dict:
    """The row of one system plus when it last answered well, for the screens that show a single
    integration (the cards of Calidad de datos): the same states as Integraciones, and no call
    to the external system for opening a screen (B5-55)."""
    c = ConsultaIntegracion
    ahora = datetime.now(UTC)
    etiqueta, configurado = next((e, f) for k, e, f in SISTEMAS if k == sistema)
    ultimas = select(c).where(c.sistema == sistema).order_by(c.at.desc()).limit(1)
    u = await session.scalar(ultimas)
    buena = await session.scalar(ultimas.where(c.ok.is_(True), c.error.is_(None)))
    fila = _fila(sistema, etiqueta, bool(configurado()), u, {}, ahora)
    return fila | {"ultima_buena_at": buena.at if buena else None}
