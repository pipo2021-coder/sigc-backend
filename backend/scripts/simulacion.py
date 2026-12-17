"""Dev-only simulation driver: replays real past CÓDICE pliegos day by day through every agent,
under the simulated clock (app.core.dates). Celery beat stays stopped: the driver runs the daily
and 15-minute jobs itself, synchronously, in beat's order. It never sends mail or WhatsApp,
never writes to CÓDICE (read-only, cut at the simulated day) and writes only to the local SIMAT.

  make sim-preparar                   # validates the 15 pliegos and saves `simulacion_documentos`
  make sim-avanzar HASTA=AAAA-MM-DD   # runs every day up to HASTA, printing a summary per day
  make sim-resumen                    # prints the whole log (`simulacion_bitacora`)
"""

import argparse
import asyncio
import contextlib
from datetime import date, datetime, time, timedelta
from pathlib import Path

from celery.app.task import Task
from sqlalchemy import func, or_, select

from app.core import dates
from app.core.config import settings
from app.core.db import SessionLocal, engine
from app.integrations.codice import connect_codice
from app.integrations.codice.respuestas import LOTE_HDR, proxima_interna
from app.integrations.simat.escritura import es_destino_local
from app.models import (
    Acuerdo,
    Alerta,
    Aviso,
    Caso,
    CasoHdr,
    Compromiso,
    Demanda,
    Escalamiento,
    Propuesta,
    Respuesta,
    StagingCodiceDocumento,
)
from app.models.alerta import TipoAlerta
from app.models.escalamiento import EstadoAviso
from app.services.estados import COMPROMISO_CERRADO, DEMANDA_CERRADA
from app.services.hdr import hdr_con_caso
from app.workers.celery_app import celery_app
from scripts.pasada_historica import _escribir, _leer

CLAVE_DOCUMENTOS = "simulacion_documentos"
CLAVE_BITACORA = "simulacion_bitacora"
ARCHIVO = "codice2"
PLIEGOS = (
    ("E-MDPRyA/2026-18681", "2026-08-04"), ("E-MDPRyA/2026-19324", "2026-08-13"),
    ("E-MDPRyA/2026-19556", "2026-08-14"), ("E-MDPRyA/2026-19817", "2026-08-18"),
    ("E-MPSMAyA/2026-20479", "2026-08-25"), ("E-MPSMAyA/2026-21692", "2026-09-02"),
    ("E-MPSMAyA/2026-22112", "2026-09-04"), ("E-MPSMAyA/2026-22098", "2026-09-04"),
    ("E-MPSMAyA/2026-22694", "2026-09-09"), ("E-MPSMAyA/2026-24708", "2026-09-24"),
    ("E-MPSMAyA/2026-24848", "2026-09-25"), ("E-MPSMAyA/2026-24886", "2026-09-25"),
    ("E-MPSMAyA/2026-24919", "2026-09-25"), ("E-MPSMAyA/2026-26183", "2026-10-06"),
    ("E-MPSMAyA/2026-26496", "2026-10-07"),
)  # fmt: skip
# Beat's daily schedule, in its order (app/workers/celery_app.py).
MANANA = (  # in Beat's order: 06:00, 06:30, 06:45, 07:00, 08:00, 08:30; escalamiento is hourly
    "deadlines.run",
    "riesgo.diario",
    "semaforo.diario",
    "etiquetas.diario",
    "alertas.resumen_diario",
    "detector.recordar_documentos",
    "escalamiento.run",
)
# The 15-minute jobs, once per day; alertas.enviar / avisos.enviar are left out (no mail).
CICLO = (
    "codice.respuestas", "classifier.casos", "asociador.run",
    "sync_simat.encolar", "sync_simat.enviar",
)  # fmt: skip
SIN_CORREO = {"alertas.enviar", "avisos.enviar"}


class FalloSimulacion(RuntimeError):
    def __init__(self, dia: date, trabajo: str, causa: Exception):
        super().__init__(f"Falló «{trabajo}» el {dia}: {type(causa).__name__}: {causa}")
        self.dia, self.trabajo = dia, trabajo


# --- jobs ------------------------------------------------------------------------------------

_encoladas: list[tuple[str, tuple, dict]] = []


@contextlib.contextmanager
def _sin_broker():
    """Tasks a job queues (.delay) are kept here and run in-process right after it; nothing
    reaches the broker, so the running worker never picks them up (nor sends their mail)."""

    def encolar(self, args=None, kwargs=None, **_):
        _encoladas.append((self.name, tuple(args or ()), dict(kwargs or {})))

    celery_app.loader.import_default_modules()  # registers every task by name
    original = Task.apply_async
    Task.apply_async = encolar
    try:
        yield
    finally:
        Task.apply_async = original
        _encoladas.clear()


def _detector(ids: list[str]) -> None:
    from app.agents.detector.__main__ import main  # noqa: PLC0415

    asyncio.run(main("run", ids))


def _enviar_simat() -> dict:
    """Sends the SIMAT queue with sending forced on for this call, only to the local copy."""
    if not es_destino_local():
        raise RuntimeError("SIMAT_ESCRITURA_HOST no es la copia local del SIMAT: no se envía.")
    previo = settings.simat_envio_activo
    settings.simat_envio_activo = True
    try:
        return celery_app.tasks["sync_simat.enviar"].run()
    finally:
        settings.simat_envio_activo = previo


def _respuestas() -> dict:
    """codice.respuestas, but a CÓDICE error goes to the day summary instead of stopping the run:
    each run reads every internal document of the HDRs up to the cut, so tomorrow catches up."""
    from app.services.respuestas import sincronizar  # noqa: PLC0415

    return _bd(sincronizar)


async def _digests(session) -> list[dict]:
    from app.models import Usuario  # noqa: PLC0415
    from app.services import resumen_diario  # noqa: PLC0415

    salida = []
    for a in await session.scalars(
        select(Alerta).where(Alerta.tipo == TipoAlerta.resumen_diario, Alerta.enviada_at.is_(None))
    ):
        u = await session.get(Usuario, a.objeto_id)
        r = u and await resumen_diario.armar(session, u)
        if r:
            salida.append({"analista": u.nombre, "texto": resumen_diario.texto(r)})
    return salida


def _resumen_diario() -> list[dict]:
    """Arms the digests and returns what each analyst would receive (the mail is not sent)."""
    celery_app.tasks["alertas.resumen_diario"].run()
    return _bd(_digests)


TRABAJOS = {
    "alertas.resumen_diario": _resumen_diario,
    "detector.llegadas": _detector,
    "codice.respuestas": _respuestas,
    "sync_simat.enviar": _enviar_simat,
}


def _ejecutar(nombre: str, *args):
    """One job, then the tasks it queued (and theirs), in order; mail tasks are skipped."""
    trabajo = TRABAJOS.get(nombre) or celery_app.tasks[nombre].run
    resultado = trabajo(*args)
    while _encoladas:
        tarea, a, kw = _encoladas.pop(0)
        if tarea not in SIN_CORREO:
            celery_app.tasks[tarea].run(*a, **kw)
    return resultado


# --- database helpers --------------------------------------------------------------------------


def _bd(fn, *args):
    """Runs `fn(session, *args)` in its own event loop and commits (jobs do asyncio.run too)."""

    async def correr():
        try:
            async with SessionLocal() as session:
                resultado = await fn(session, *args)
                await session.commit()
                return resultado
        finally:
            await engine.dispose()

    return asyncio.run(correr())


def _filas_nur(nur: str):
    S = StagingCodiceDocumento
    return select(S).where(S.archivo == ARCHIVO, S.payload["nur"].astext == nur)


async def preparar(session) -> list[dict]:
    """Checks that the 15 pliegos are in staging on their dates and saves the list."""
    problemas, docs = [], []
    for nur, fecha in PLIEGOS:
        filas = list(await session.scalars(_filas_nur(nur)))
        if not filas:
            problemas.append(f"{nur}: no está en staging_codice_documento")
            continue
        primera = min(str(f.payload.get("fecha_creacion") or "")[:10] for f in filas)
        if primera != fecha:
            problemas.append(f"{nur}: fecha {primera} en staging, se esperaba {fecha}")
            continue
        docs.append({"archivo": ARCHIVO, "nur": nur, "fecha": fecha})
    if problemas:
        raise ValueError("Pliegos inválidos:\n  " + "\n  ".join(problemas))
    await _escribir(session, CLAVE_DOCUMENTOS, docs)
    return docs


async def _ids_del_dia(session, docs: list[dict], dia: date) -> list[str]:
    """Staging rows of the pliegos arriving on `dia`: only their own documents of that day."""
    ids = []
    for d in docs:
        if d["fecha"] == dia.isoformat():
            for f in await session.scalars(_filas_nur(d["nur"])):
                if str(f.payload.get("fecha_creacion") or "")[:10] == d["fecha"]:
                    ids.append(f.id)
    return ids


MODELOS = {
    "propuestas": Propuesta, "respuestas": Respuesta,
    "alertas": Alerta, "escalamientos": Escalamiento, "avisos": Aviso,
}  # fmt: skip


async def _foto(session) -> dict[str, set]:
    return {k: set(await session.scalars(select(m.id))) for k, m in MODELOS.items()}


async def _nuevos(session, antes) -> dict[str, set]:
    return {k: set(await session.scalars(select(m.id))) - antes[k] for k, m in MODELOS.items()}


async def _dar_por_enviados(session, antes) -> int:
    """The day's pending alerts and avisos are marked sent (never mailed, even if beat restarts
    later); they stay visible in the SIGC. Neither model has a detail field for a marker.
    With a WhatsApp group configured each one is really posted there, prefixed as simulation
    (Álvaro, 01/11)."""
    from app.services import reporte_grupo  # noqa: PLC0415
    from app.services.notificaciones import _contexto  # noqa: PLC0415

    nuevos = await _nuevos(session, antes)
    marcados = 0
    prefijo = f"[SIMULACIÓN {dates.hoy_la_paz():%d/%m/%Y}]"
    for a in await session.scalars(
        select(Alerta).where(
            Alerta.enviada_at.is_(None),
            # digests and upload requests are re-armed daily, so they are not "new" after day one
            or_(
                Alerta.id.in_(nuevos["alertas"]),
                Alerta.tipo == TipoAlerta.resumen_diario,
                Alerta.tipo == TipoAlerta.falta_documento,
            ),
        )
    ):
        if a.tipo not in (TipoAlerta.resumen_diario, TipoAlerta.falta_documento):
            await reporte_grupo.enviar_alerta(session, a, await _contexto(session, a), prefijo)
        a.enviada_at = dates.ahora()
        marcados += 1
    por_caso: dict = {}
    # every pending aviso, not only the day's: an escalation run outside the step (06/10) left 28
    # notices that the next day never picked up
    pendientes = list(
        await session.scalars(select(Aviso).where(Aviso.estado == EstadoAviso.pendiente))
    )
    for v in pendientes:
        vistos = por_caso.setdefault(v.caso_id, {})
        if v.canal == "whatsapp":
            vistos[v.texto] = v  # same text to N people: once
        v.estado, v.enviado_at = EstadoAviso.enviado, dates.ahora()
        marcados += 1
    for caso_id, vistos in por_caso.items():
        if not vistos:
            continue
        caso = await session.get(Caso, caso_id)
        await reporte_grupo.enviar(
            session, reporte_grupo.texto_avisos(caso, vistos.values(), prefijo)
        )
    return marcados


async def _resumen(session, dia: date, docs, antes, resultados) -> dict:
    nuevos = await _nuevos(session, antes)
    propuestas: dict[str, int] = {}
    for p in await session.scalars(select(Propuesta).where(Propuesta.id.in_(nuevos["propuestas"]))):
        estado = "aprobada por sistema" if p.aprobada_por_sistema else str(p.estado)
        clave = f"{p.agente}/{p.objeto_tipo}/{estado}"
        propuestas[clave] = propuestas.get(clave, 0) + 1
    alertas: dict[str, int] = {}
    for tipo in await session.scalars(select(Alerta.tipo).where(Alerta.id.in_(nuevos["alertas"]))):
        alertas[str(tipo)] = alertas.get(str(tipo), 0) + 1
    pliegos = []
    for d in (d for d in docs if d["fecha"] == dia.isoformat()):
        caso_id = await hdr_con_caso(session, d["archivo"], d["nur"])
        propuesta = await session.scalar(
            select(Propuesta.estado)
            .where(
                Propuesta.agente == "detector",
                Propuesta.historica.is_(False),
                Propuesta.contenido["nur"].astext == d["nur"],
            )
            .order_by(Propuesta.created_at.desc())
            .limit(1)
        )
        pliegos.append(
            {
                "nur": d["nur"],
                "caso": str(caso_id) if caso_id else None,
                "propuesta": str(propuesta) if propuesta else None,
            }
        )
    return {
        "fecha": dia.isoformat(),
        "pliegos": pliegos,
        "propuestas": propuestas,
        "respuestas": len(nuevos["respuestas"]),
        "alertas": alertas,
        "escalamientos": len(nuevos["escalamientos"]),
        "simat": resultados.get("sync_simat.enviar") or {},
        "resumenes": resultados.get("alertas.resumen_diario") or [],
        "errores_respuestas": (resultados.get("codice.respuestas") or {}).get("errores") or {},
    }


def _proxima_interna(fuente: str, nurs: list[str], desde: date) -> str | None:
    with connect_codice(fuente) as conn:
        return proxima_interna(conn, nurs, desde)


async def _hdrs_simulados(session, dia: date, docs) -> dict[str, list[str]]:
    """HDRs of the simulation's cases: those holding a simulated pliego's NUR, or created between
    the first simulated day and the end of `dia` (created_at follows the simulated clock).
    shortcut: a real case created in that window counts too; upgrade if dev data gets there."""
    inicio = date.fromisoformat(min(d["fecha"] for d in docs))
    desde = datetime.combine(inicio, time(), dates.LA_PAZ)
    hasta = datetime.combine(dia + timedelta(days=1), time(), dates.LA_PAZ)
    con_pliego = select(CasoHdr.caso_id).where(CasoHdr.nur.in_([d["nur"] for d in docs]))
    nuevos = select(Caso.id).where(Caso.created_at >= desde, Caso.created_at < hasta)
    filas = await session.execute(
        select(CasoHdr.fuente, CasoHdr.nur)
        .where(CasoHdr.caso_id.in_(con_pliego) | CasoHdr.caso_id.in_(nuevos))
        .distinct()
    )
    por_fuente: dict[str, list[str]] = {}
    for fuente, nur in filas.all():
        por_fuente.setdefault(fuente, []).append(nur)
    return por_fuente


async def _proximo_evento(session, dia: date, docs) -> dict | None:
    manana = dia + timedelta(days=1)
    eventos = [(d["fecha"], f"llega {d['nur']}") for d in docs if d["fecha"] >= manana.isoformat()]
    for fuente, nurs in (await _hdrs_simulados(session, dia, docs)).items():
        for i in range(0, len(nurs), LOTE_HDR):
            if fecha := _proxima_interna(fuente, nurs[i : i + LOTE_HDR], manana):
                eventos.append((fecha[:10], f"documento interno en CÓDICE ({fuente})"))
    plazos = (
        select(func.min(func.coalesce(Demanda.plazo_interno, Demanda.plazo))).where(
            func.coalesce(Demanda.plazo_interno, Demanda.plazo) >= manana,
            Demanda.estado.not_in(DEMANDA_CERRADA),
        ),
        select(func.min(func.coalesce(Compromiso.plazo_interno, Compromiso.fecha_limite)))
        .join(Acuerdo, Acuerdo.id == Compromiso.acuerdo_id)
        .where(
            func.coalesce(Compromiso.plazo_interno, Compromiso.fecha_limite) >= manana,
            Compromiso.estado.not_in(COMPROMISO_CERRADO),
        ),
    )
    for consulta, que in zip(plazos, ("plazo de demanda", "plazo de compromiso"), strict=True):
        if fecha := await session.scalar(consulta):
            eventos.append((fecha.isoformat(), que))
    if not eventos:
        return None
    fecha, que = min(eventos)
    return {"fecha": fecha, "evento": que}


async def _anotar(session, resumen: dict) -> None:
    await _escribir(session, CLAVE_BITACORA, [*await _leer(session, CLAVE_BITACORA, []), resumen])


# --- the run -----------------------------------------------------------------------------------


def _exigir_reloj() -> None:
    if not settings.sigc_reloj_archivo or settings.sigc_entorno == "produccion":
        raise RuntimeError("El reloj simulado no está habilitado (SIGC_RELOJ_ARCHIVO vacío).")


def _poner_reloj(dia: date) -> None:
    Path(settings.sigc_reloj_archivo).write_text(f"{dia.isoformat()}\n")


def avanzar(hasta: date, ejecutar=_ejecutar) -> list[dict]:
    """Runs every simulated day up to `hasta`, from the day after the last logged one (the first
    pliego's day when the log is empty)."""
    _exigir_reloj()
    if not es_destino_local():
        raise RuntimeError("SIMAT_ESCRITURA_HOST no es la copia local del SIMAT: no se simula.")
    # The reminder gate reads the real time of day; the tasks run in-process, so lift it here.
    settings.escalamiento_recordatorio_hora = 0
    # The simulated day keeps the real time of day: the ladder's office hours span the whole
    # day here, so only weekends and holidays hold it back (B3-07).
    settings.escalamiento_hora_inicio, settings.escalamiento_hora_fin = 0, 24

    async def contexto(session):
        return (
            await _leer(session, CLAVE_DOCUMENTOS, None),
            [d["fecha"] for d in await _leer(session, CLAVE_BITACORA, [])],
        )

    docs, hechos = _bd(contexto)
    if not docs:
        raise RuntimeError("Falta `simulacion_documentos`: corra antes make sim-preparar.")
    # The log, not the clock (which `make sim-dia` may have moved), says which days are done.
    if hechos:
        dia = date.fromisoformat(max(hechos)) + timedelta(days=1)
    else:
        dia = date.fromisoformat(min(d["fecha"] for d in docs))
    dias = []
    with _sin_broker():
        while dia <= hasta:
            _poner_reloj(dia)
            ids = _bd(_ids_del_dia, docs, dia)
            antes = _bd(_foto)
            resultados = {}
            pasos = [(n,) for n in MANANA]
            pasos += [("detector.llegadas", ids), ("detector.enriquecer",), ("detector.rebuscar",)]
            pasos += [(n,) for n in CICLO]
            for nombre, *args in pasos:
                try:
                    r = ejecutar(nombre, *args)
                except Exception as e:
                    raise FalloSimulacion(dia, nombre, e) from e
                resultados[nombre] = r
            resumen = _cerrar_dia(dia, docs, antes, resultados)
            _bd(_anotar, resumen)
            print(formatear(resumen), flush=True)
            dias.append(resumen)
            dia += timedelta(days=1)
    return dias


def _cerrar_dia(dia: date, docs, antes, resultados) -> dict:
    """Marks the day's mail as sent and summarizes it. The jobs already committed, so from here a
    failure only degrades the summary (with a warning); the day is still logged."""
    avisos = []
    try:
        marcados = _bd(_dar_por_enviados, antes)
    except Exception as e:
        marcados = None
        avisos.append(f"no se marcaron alertas/avisos como enviados ({type(e).__name__})")
    try:
        resumen = _bd(_resumen, dia, docs, antes, resultados)
    except Exception as e:
        resumen = {"fecha": dia.isoformat()}
        avisos.append(f"resumen no disponible ({type(e).__name__})")
    try:
        resumen["proximo_evento"] = _bd(_proximo_evento, dia, docs)
    except Exception as e:
        resumen["proximo_evento"] = None
        avisos.append(f"próximo evento no disponible ({type(e).__name__})")
    return resumen | {"marcados_enviados": marcados, "advertencias": avisos}


def formatear(r: dict) -> str:
    lineas = [f"=== {r['fecha']} ==="]
    for p in r.get("pliegos", []):
        estado = "caso creado" if p["caso"] else f"propuesta {p['propuesta'] or 'no generada'}"
        lineas.append(f"  Pliego llegado {p['nur']}: {estado}")
    for clave, n in sorted(r.get("propuestas", {}).items()):
        lineas.append(f"  Propuestas nuevas {clave}: {n}")
    lineas.append(f"  Respuestas nuevas de CÓDICE: {r.get('respuestas', '—')}")
    for fuente, error in (r.get("errores_respuestas") or {}).items():
        lineas.append(f"  Error leyendo respuestas de CÓDICE {fuente}: {error}")
    alertas = ", ".join(f"{k} {n}" for k, n in sorted(r.get("alertas", {}).items())) or "0"
    lineas.append(f"  Alertas nuevas: {alertas}; escalamientos nuevos: {r.get('escalamientos')}")
    lineas.append(f"  Alertas/avisos dados por enviados (sin correo): {r.get('marcados_enviados')}")
    for d in r.get("resumenes", []):
        lineas.append(f"  Resumen diario para {d['analista']}:")
        lineas += [f"    {x}" for x in d["texto"].splitlines()]
    s = r.get("simat") or {}
    lineas.append(f"  SIMAT local: {s.get('ok', 0)} ok, {s.get('error', 0)} con error")
    prox = r.get("proximo_evento")
    lineas.append(
        f"  Próximo evento: {prox['fecha']} ({prox['evento']})" if prox else "  Próximo evento: —"
    )
    lineas += [f"  Advertencia: {a}" for a in r.get("advertencias", [])]
    return "\n".join(lineas)


def main() -> None:
    parser = argparse.ArgumentParser(description="Simulación de pliegos (solo desarrollo)")
    sub = parser.add_subparsers(dest="orden", required=True)
    sub.add_parser("preparar")
    sub.add_parser("avanzar").add_argument("hasta", type=date.fromisoformat)
    sub.add_parser("resumen")
    a = parser.parse_args()
    try:
        _exigir_reloj()
        if a.orden == "preparar":
            docs = _bd(preparar)
            print(f"{len(docs)} pliegos encontrados y guardados en {CLAVE_DOCUMENTOS}.")
        elif a.orden == "avanzar":
            avanzar(a.hasta)
        else:
            dias = _bd(lambda s: _leer(s, CLAVE_BITACORA, []))
            print("\n".join(formatear(d) for d in dias) or "Bitácora vacía.")
    except (RuntimeError, ValueError) as e:  # FalloSimulacion included: the clock stays there
        raise SystemExit(str(e)) from e


if __name__ == "__main__":
    main()
