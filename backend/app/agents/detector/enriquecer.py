"""Detector step 2: adds the OCR text of each CÓDICE case proposal's scans and asks the LLM only
for the points. Reads CÓDICE and the scans server (read-only); writes only `propuesta.contenido`
(plus the stored `documento` rows), and only while nobody has reviewed the proposal."""

import asyncio
import contextlib
import copy
import errno
import logging
import shutil
from pathlib import Path

import paramiko
from pydantic import ValidationError
from sqlalchemy import select, text

from app.agents import llm
from app.agents.detector.agent import (
    _SIN_REVISAR,
    CONFIANZA_MINIMA,
    FUENTE_LENTA,
    MAX_FALLOS,
    OBJETO,
    TRANSITORIOS,
    corte_por_tiempo,
    destinos_del_detector,
)
from app.agents.detector.schema import ParaInvestigar, PuntosV5
from app.agents.investigador.agent import filtrar, investigar
from app.agents.investigador.schema import ItemInvestigar
from app.agents.normalizer.agent import load_context
from app.core.context import con_propuesta
from app.core.db import engine
from app.integrations.codice import connect_codice
from app.integrations.codice.documentos import existe_nur, leer_adjuntos, leer_texto_hdr
from app.integrations.escaneos import lector_para
from app.models import Conocimiento, Propuesta, StagingCodiceDocumento
from app.models.propuesta import EstadoPropuesta
from app.services import aprobacion_automatica, falta_documento
from app.services import conocimiento as memoria
from app.services.almacen import guardar_documento, texto_de
from app.services.carga_simat import institucion_simat
from app.services.fallas import registrar_exito, registrar_falla
from app.services.notificaciones import avisar_propuesta_nueva
from app.services.salud import registrar

log = logging.getLogger("sigc.agents.detector")
PROMPT_PUNTOS = "prompt_puntos_v8"
PROMPT = (Path(__file__).parent / f"{PROMPT_PUNTOS}.md").read_text(encoding="utf-8")
PROMPT_ITEMS = "prompt_items_v1"
PROMPT_INVESTIGAR = (Path(__file__).parent / f"{PROMPT_ITEMS}.md").read_text(encoding="utf-8")
MAX_INTENTOS = 3  # research attempts per pending card
ENRIQUECER_LOTE = 20
# shortcut: hard cut of the concatenated scans, no summarizing; upgrade if long files lose the ask
MAX_ESCANEO = 20_000
LOCK_KEY = 4_200_118  # distinct from the detector's
LOCK_REBUSCAR = 4_200_119  # own key: an enrichment run must not make the hourly re-check skip
LOCK_DOCUMENTO = 4_200_120  # + hashtext(proposal id): re-check and upload of one parked proposal
CONEXION = (*TRANSITORIOS, paramiko.SSHException)  # outages: abort the run, retry next time
AVISO_ESCANEO = "No se pudo leer el escaneo"
SIN_LECTURA_CODICE = (
    "No se pudo leer el documento en CÓDICE"  # shown with the mark `lectura_codice`
)
# marks the scan's header re-decides; any other mark stays
MARCAS_CABECERA = (
    "confianza_baja", "departamento_no_reconocido", "municipio_no_reconocido", "municipio_ambiguo",
)  # fmt: skip


class SalidaInvalida(ValueError):
    """The LLM answer did not validate after its retry."""


class AperturaFallida(Exception):
    """Opening a connection failed (network, missing key or host key): an outage, not a bad row."""


def _aborta(e: Exception) -> bool:
    """Connection trouble ends the run (retried next time). A read cut for time is about that
    proposal: the run goes on with the others, and the older candidates still get their turn."""
    return isinstance(e, AperturaFallida) or (
        not _permanente(e) and isinstance(e, CONEXION) and not corte_por_tiempo(e)
    )


def _de_lectura(e: Exception) -> bool:
    """A CÓDICE read of this very proposal that failed with the connection up: cut for time,
    or a query error of the driver. It will repeat, so it is counted."""
    return corte_por_tiempo(e) or type(e).__module__.split(".")[0] in ("pymysql", "psycopg")


async def _contar_fallo_de_lectura(session, pid, ids) -> None:
    """Like the detector's poison row: the third failed read parks the proposal for a person,
    with a plain motive in view, instead of reading it again on every run."""
    p = await session.get(Propuesta, pid)
    fallos = p.contenido.get("lectura_fallos", 0) + 1
    if fallos < MAX_FALLOS:
        p.contenido = {**p.contenido, "lectura_fallos": fallos}
        await session.commit()
        return
    escaneo = {"documento_ids": ids, "error": SIN_LECTURA_CODICE, "version": PROMPT_PUNTOS}
    if await _escribir(
        session, pid, None, escaneo, "escaneo_error", EstadoPropuesta.requiere_revision
    ):
        p = await session.get(Propuesta, pid)
        c = {k: v for k, v in p.contenido.items() if k != "lectura_fallos"}
        p.contenido = c | {"revision": [*c.get("revision", []), "lectura_codice"]}
    await session.commit()


def _permanente(e: Exception) -> bool:
    """Errors that repeat for this proposal: bad file, missing remote file, bad LLM output."""
    return isinstance(e, (ValueError, *llm.PERMANENTES))


class EscaneosCaidos(Exception):
    """The scans server could not be reached: the run goes on without it, retried next time."""


class EscaneoInaccesible(ValueError):
    """The scans server refused or lacks this file (EACCES/ENOENT/EISDIR): not an outage."""


def _leer(lector, adjunto: dict) -> bytes:
    try:
        return lector.leer_adjunto(adjunto)
    except OSError as e:  # only reads: a local EACCES elsewhere must still abort the run
        if e.errno in (errno.EACCES, errno.ENOENT, errno.EISDIR):
            raise EscaneoInaccesible(type(e).__name__) from e
        raise EscaneosCaidos(f"{type(e).__name__}: {e}") from e
    except paramiko.SSHException as e:
        raise EscaneosCaidos(f"{type(e).__name__}: {e}") from e


class _Codice:
    """CÓDICE reads, one connection per source for the whole run."""

    def __init__(self):
        self._pila = contextlib.ExitStack()
        self._conns: dict[str, object] = {}
        self._vivas: set[str] = set()  # sources that answered in this run

    def viva(self, fuente: str) -> bool:
        """Did the source answer in this run: a good read, or a light query the guard knows
        (the lookup of one HDR)? Tells a proposal whose read is always cut from a slow CÓDICE."""
        if fuente not in self._vivas:
            try:
                existe_nur(self._conn(fuente), "0")
                self._vivas.add(fuente)
            except Exception:  # noqa: BLE001 — any failure means "it does not answer"
                self._conns.pop(fuente, None)
        return fuente in self._vivas

    def _conn(self, fuente: str):
        if fuente not in self._conns:
            try:
                self._conns[fuente] = self._pila.enter_context(connect_codice(fuente))
            except Exception as e:
                raise AperturaFallida(type(e).__name__) from e
        return self._conns[fuente]

    def _leer(self, fuente: str, leer):
        conn = self._conn(fuente)
        try:
            leido = leer(conn)
        except Exception:
            # A read timeout leaves the driver's connection closed: the next read opens a new
            # one instead of failing on the dead one (the stack still closes it at the end).
            self._conns.pop(fuente, None)
            raise
        self._vivas.add(fuente)
        return leido

    def hdr(self, fuente: str, nur: str) -> str:
        return self._leer(fuente, lambda conn: leer_texto_hdr(conn, nur))

    def adjuntos(self, fuente: str, id_documento: int, interno: bool = False) -> list[dict]:
        return self._leer(fuente, lambda conn: leer_adjuntos(conn, id_documento, interno=interno))

    def cerrar(self) -> None:
        self._pila.close()


async def enriquecer(
    session, completar=llm.completar_json, lector=None, codice=None, rebuscando=False
) -> dict[str, int]:
    clave = LOCK_REBUSCAR if rebuscando else LOCK_KEY
    async with engine.connect() as lock:
        if not await lock.scalar(text("SELECT pg_try_advisory_lock(:k)"), {"k": clave}):
            log.info("enriquecer: otra corrida en curso, se omite")
            return {"omitido": 1}
        try:
            conteo = await _run(session, completar, lector, codice, rebuscando)
            if rebuscando:  # under the same lock: overlapping runs would double-spend
                conteo["reinvestigadas"] = await _reinvestigar(session)
            return conteo
        finally:
            await lock.scalar(text("SELECT pg_advisory_unlock(:k)"), {"k": clave})


async def rebuscar(session, completar=llm.completar_json, lector=None, codice=None) -> dict:
    """Spec A.3b: proposals parked as `falta_documento` read CÓDICE and the scans server again.
    Also retries the pending research cards of unreviewed proposals (points are not rewritten)."""
    return await enriquecer(session, completar, lector, codice, rebuscando=True)


_CAMPOS = set(ItemInvestigar.model_fields)


async def _reinvestigar(session) -> int:
    c = Propuesta.contenido
    invs = await session.scalars(
        select(c["investigacion"]).where(
            Propuesta.objeto_tipo == OBJETO,
            Propuesta.estado.in_(_SIN_REVISAR),
            c.has_key("investigacion"),
        )
    )
    guardados: dict[str, dict] = {}  # card id -> the item as extracted (its context helps)
    citas: set[str] = set()
    for inv in invs:
        for it in [inv.get("actor"), *inv.get("referentes", [])]:
            if it and it.get("conocimiento_id"):
                guardados[it["conocimiento_id"]] = it
        citas |= set(inv.get("citas", []))
    ids = {*guardados, *citas}
    if not ids:
        return 0
    fichas = await session.scalars(
        select(Conocimiento).where(
            Conocimiento.id.in_(ids),
            Conocimiento.estado == "pendiente",
            Conocimiento.intentos < MAX_INTENTOS,
        )
    )
    items = []
    for f in fichas:
        d = guardados.get(str(f.id)) or {"nombre": f.nombre, "tipo": f.tipo, "rol": "cita"}
        items.append(ItemInvestigar.model_validate({k: v for k, v in d.items() if k in _CAMPOS}))
    if items:
        await _investigar(session, items)
        await session.commit()
    return len(items)


async def _investigar(session, items: list[ItemInvestigar]) -> dict:
    """Research never blocks the scan reading (Review Focus 3): on an error the cards stay
    `pendiente` for `rebuscar`, as do the ones skipped because the budget ran out."""
    try:
        async with session.begin_nested():
            conocidos = await investigar(session, items, await institucion_simat(session))
            for it in filtrar(items)[0]:  # no card at all: skipped (no budget), retried later
                k = (it.tipo, memoria.clave(it.nombre))
                if k not in conocidos and await memoria.buscar(session, it.tipo, it.nombre) is None:
                    await memoria.marcar(session, it.tipo, it.nombre, "pendiente")
            return conocidos
    except Exception as e:
        log.warning("detector: investigación fallida (%s)", type(e).__name__)
        claves = {(i.tipo, memoria.clave(i.nombre)): i for i in filtrar(items)[0]}
        for it in claves.values():
            await memoria.marcar(session, it.tipo, it.nombre, "pendiente")
        return {}


@contextlib.asynccontextmanager
async def turno(session, pid):
    """Re-check and upload race for one parked proposal: one at a time, the first one wins.
    Yields whether the proposal still waits for its document once the turn is taken."""
    async with engine.connect() as lock:
        args = {"k": LOCK_DOCUMENTO, "p": str(pid)}
        await lock.scalar(text("SELECT pg_advisory_lock(:k, hashtext(:p))"), args)
        try:
            # a column read, not the cached row: READ COMMITTED sees the other path's commit
            yield (
                await session.scalar(
                    select(Propuesta.id).where(
                        Propuesta.id == pid,
                        Propuesta.estado == EstadoPropuesta.requiere_revision,
                        Propuesta.contenido["falta_documento"].astext == "true",
                    )
                )
                is not None
            )
        finally:
            await lock.scalar(text("SELECT pg_advisory_unlock(:k, hashtext(:p))"), args)


async def _candidatas(session, rebuscando=False) -> list[tuple]:
    c = Propuesta.contenido
    if rebuscando:  # parked ones already have `escaneo`
        filtro = (
            Propuesta.estado == EstadoPropuesta.requiere_revision,
            c["falta_documento"].astext == "true",
        )
    else:
        filtro = (Propuesta.estado.in_(_SIN_REVISAR), ~c.has_key("escaneo"))
    filas = await session.execute(
        select(Propuesta.id, StagingCodiceDocumento.payload)
        .join(StagingCodiceDocumento, StagingCodiceDocumento.id == Propuesta.objeto_id)
        .where(
            Propuesta.objeto_tipo == OBJETO,
            Propuesta.historica.is_(False),
            c["fuente"].astext != "manual",
            *filtro,
        )
        .order_by(c["fecha"].astext.desc().nulls_last(), Propuesta.id)
        .limit(None if rebuscando else ENRIQUECER_LOTE)  # few parked: all of them, hourly
    )
    return [tuple(f) for f in filas]


def _mensaje(contenido: dict, hdr: str, escaneo: str, destinos=None, contexto=None) -> str:
    partes = [f"Referencia: {contenido.get('referencia') or ''}"]
    if hdr:
        partes += ["", "Texto de la hoja de ruta:", hdr]
    partes += ["", "Texto de los escaneos:", escaneo]
    if destinos:
        partes += ["", destinos.texto()]
    if contexto is not None:
        partes += ["", "CONTEXTO INVESTIGADO:", contexto or "- ninguno"]
    return "\n".join(partes)  # full text, contacts included (Álvaro, 2026-10-30)


def _contexto(fichas: list[Conocimiento], destinos) -> str:
    """One line per researched card: `[id] tipo · nombre: resumen · administra: …`."""
    lineas = []
    for f in fichas:
        linea = f"[{f.id}] {f.tipo} · {f.nombre}: {f.resumen or ''}"
        if adm := (f.datos or {}).get("administra"):
            linea += f" · administra: {destinos._nombre(adm)}"
        lineas.append(linea)
    return "\n".join(lineas)


async def _items(completar, contenido, hdr, escaneos) -> tuple[list[ItemInvestigar], int]:
    """Call 1 (no web): what to research. Each item is validated alone; a failure means none."""
    try:
        res = await completar(PROMPT_INVESTIGAR, _mensaje(contenido, hdr, escaneos), ParaInvestigar)
    except Exception as e:
        log.warning("detector: ítems a investigar fallidos (%s)", type(e).__name__)
        return [], 0
    validos, malos = [], 0
    for d in res.datos.items if res.datos is not None else []:
        try:
            validos.append(ItemInvestigar.model_validate(d))
        except ValidationError:
            malos += 1
    return validos, malos


async def _investigacion(session, items, malos) -> tuple[dict, list[Conocimiento]]:
    """Call 2: research the vetted items. Returns contenido["investigacion"] and the known cards
    for the CONTEXTO INVESTIGADO block."""
    aceptados, rechazados = filtrar(items)
    conocidos = await _investigar(session, aceptados) if aceptados else {}
    if aceptados:
        await session.commit()  # the cards (and the spend) outlive a later failure of the points

    async def con_ficha(it: ItemInvestigar) -> dict:
        f = None
        if it in aceptados:  # a pending card has an id too: rebuscar retries it
            k = (it.tipo, memoria.clave(it.nombre))
            f = conocidos.get(k) or await memoria.buscar(session, it.tipo, it.nombre)
        return it.model_dump() | {"conocimiento_id": str(f.id) if f else None}

    actor = next((i for i in items if i.rol == "actor"), None)
    citas = [
        str(f.id)
        for i in aceptados
        if i.rol == "cita" and (f := conocidos.get((i.tipo, memoria.clave(i.nombre))))
    ]
    investigacion = {
        "actor": await con_ficha(actor) if actor else None,
        "referentes": [await con_ficha(i) for i in items if i.rol == "referente"],
        "citas": list(dict.fromkeys(citas)),
        "no_investigados": malos + len(rechazados),
    }
    return investigacion, list({f.id: f for f in conocidos.values()}.values())


async def _escribir(
    session,
    pid,
    puntos,
    escaneo,
    marca=None,
    estado=None,
    destinos=None,
    representante=None,
    telefonos=(),
    falta=False,
    confianza=None,
    cabecera=None,
    investigacion=None,
    ilegible=False,
) -> bool:
    """Apply under lock; an analyst may have reviewed the proposal while the LLM answered."""
    p = await session.scalar(
        select(Propuesta)
        .where(Propuesta.id == pid)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if p is None or p.estado not in _SIN_REVISAR:
        return False
    if "escaneo" in p.contenido and not p.contenido.get("falta_documento"):
        return False  # a parked proposal (falta_documento) can be written again
    c = copy.deepcopy(p.contenido)
    d = c.get("deteccion", {})
    # prompt_v3 marks a placeholder ("Atender los puntos planteados en…") with "puntos" missing.
    generico = "puntos" in d.get("faltantes", [])
    # The scan is the letter itself: its points win, unless it was cut and found fewer.
    mas = len(puntos or []) > len(d.get("puntos", []))
    reemplaza = generico or marca != "escaneo_truncado" or mas
    if puntos and reemplaza:
        c.setdefault("deteccion", {})["puntos"] = puntos
        if generico:
            c["deteccion"]["faltantes"] = [f for f in d["faltantes"] if f != "puntos"]
        if destinos is not None:  # the header must describe the points now proposed
            p.justificacion = destinos.justificacion(
                puntos, c["deteccion"].get("justificacion") or ""
            )
    c["escaneo"] = escaneo
    if investigacion is not None:
        c["investigacion"] = investigacion
    if representante and not c.get("deteccion", {}).get("representante"):
        c.setdefault("deteccion", {})["representante"] = representante  # read from a seal
    c.pop("aviso_escaneo", None)
    c.pop("lectura_fallos", None)  # it was read: an earlier failed read no longer counts
    if telefonos:  # shown to analysts only (rule 3)
        c["telefonos"] = list(dict.fromkeys([*c.get("telefonos", []), *telefonos]))
    if confianza is not None:
        c["confianza_puntos"] = confianza
    marcas_cabecera = []
    if cabecera is not None:  # the scan re-decides place, what was missing and the confidence
        det = c.setdefault("deteccion", {})
        for k in ("departamento", "municipio", "faltantes", "confianza"):
            det[k] = cabecera[k]
        c["municipio_ine"] = cabecera["municipio_ine"]
        p.confianza = cabecera["confianza"]
        marcas_cabecera = [
            m
            for m in (
                "confianza_baja" if cabecera["confianza"] < CONFIANZA_MINIMA else None,
                cabecera["problema_lugar"],
            )
            if m
        ]
    # a rewrite replaces every mark left by the earlier document attempt
    previas = (
        ("falta_documento", "escaneo_vacio", "escaneo_error")
        if c.get("falta_documento")
        else ("falta_documento",)
    )
    if cabecera is not None:
        previas = (*previas, *MARCAS_CABECERA)
    marcas = [m for m in c.get("revision", []) if m not in previas]
    llego = c.pop("falta_documento", False) and not falta
    if falta:
        c["falta_documento"] = True
        estado = EstadoPropuesta.requiere_revision
    nuevas = [
        *([marca] if marca else []),
        *marcas_cabecera,
        *(["falta_documento"] if falta else []),
        *(["manuscrito_ilegible"] if ilegible else []),  # a person reads it (motivo_espera)
    ]
    c["revision"] = [*marcas, *(m for m in nuevas if m not in marcas)]
    if falta:  # first request on the parking day; recordar re-arms it on later days
        await falta_documento.pedir(session, p)
    if llego:  # the document arrived: drop the request; with no mark left it is reviewable again
        await falta_documento.cerrar(session, pid)
        if not c["revision"] and not estado:
            estado = EstadoPropuesta.pendiente
    if cabecera is not None and not c["revision"] and not estado:
        estado = EstadoPropuesta.pendiente  # its only marks were the header's, now cleared
    if estado:
        p.estado = estado
    p.contenido = c  # reassigned: JSONB in-place changes are not tracked
    return True


async def _avisar(session, pid) -> None:
    """The scans could not be read: say so on the proposal, which stays a candidate."""
    p = await session.scalar(select(Propuesta).where(Propuesta.id == pid).with_for_update())
    if p is not None and p.estado in _SIN_REVISAR and "escaneo" not in p.contenido:
        p.contenido = {**p.contenido, "aviso_escaneo": AVISO_ESCANEO}


async def _run(session, completar, lector, codice, rebuscando=False) -> dict[str, int]:
    conteo = {"enriquecidas": 0, "sin_adjunto": 0, "fallidos": 0, "tokens": 0}
    candidatas = await _candidatas(session, rebuscando)
    if not candidatas:
        return conteo
    destinos = await destinos_del_detector(session)
    # a broken image, not a bad row
    if not (shutil.which("tesseract") and shutil.which("pdftoppm")):
        log.error("enriquecer: faltan tesseract/pdftoppm, corrida abortada")
        return conteo | {"abortado": 1}
    propio = codice is None
    codice = codice or _Codice()
    with contextlib.ExitStack() as pila:
        if propio:
            pila.callback(codice.cerrar)
        caja: dict[str, object] = {}
        caida: dict[str, str] = {}
        ultima = [""]  # source of the reader in use: an outage is charged to it

        def obtener(
            fuente,
        ):  # one reader per source, opened lazily (runs with no attachments never connect)
            ultima[0] = fuente
            if fuente in caida:  # down once: not retried until the next run
                raise EscaneosCaidos(caida[fuente])
            if fuente not in caja:
                try:
                    caja[fuente] = lector or pila.enter_context(
                        lector_para(fuente)
                    )  # lector: injected
                except Exception as e:
                    raise EscaneosCaidos(f"{type(e).__name__}: {e}") from e
            return caja[fuente]

        for pid, payload in candidatas:
            ids: list[str] = []
            try:
                async with turno(session, pid) if rebuscando else contextlib.nullcontext(True) as t:
                    if t:  # False: an upload took it while this run was busy
                        args = (completar, obtener, codice, conteo, ids, destinos)
                        await _una(session, pid, payload, *args)
            except EscaneosCaidos as e:
                await session.rollback()
                conteo["fallidos"] += 1
                with con_propuesta(pid):
                    log.warning("enriquecer: propuesta %s sin escaneo (%s)", pid, e)
                await _avisar(session, pid)
                if not caida:
                    await registrar_falla(session, "escaneos", str(e))
                caida.setdefault(ultima[0], str(e))
                await session.commit()
            except Exception as e:
                await session.rollback()
                conteo["fallidos"] += 1
                causa = type(e).__name__
                if _aborta(e):
                    conteo["abortado"] = 1
                    log.warning("enriquecer: corrida abortada por conexión (%s)", causa)
                    break
                if _permanente(e):  # repeats every run: park it for a human
                    with con_propuesta(pid):
                        log.warning(
                            "enriquecer: propuesta %s con error permanente (%s)", pid, causa
                        )
                    escaneo = {"documento_ids": ids, "error": causa, "version": PROMPT_PUNTOS}
                    await _escribir(
                        session, pid, None, escaneo, "escaneo_error",
                        EstadoPropuesta.requiere_revision,
                    )  # fmt: skip
                    await session.commit()
                elif _de_lectura(e):
                    fuente = (await session.get(Propuesta, pid)).contenido.get("fuente")
                    probar = getattr(codice, "viva", None)  # a fake without it: assumed alive
                    if (
                        corte_por_tiempo(e)
                        and probar
                        and not await asyncio.to_thread(probar, fuente)
                    ):
                        # the source is slow for everyone: nobody is charged, the run ends
                        conteo["abortado"] = 1
                        log.warning("enriquecer: %s lenta, corrida abortada", fuente)
                        await asyncio.to_thread(registrar, fuente, False, 0, FUENTE_LENTA)
                        break
                    # about this proposal: counted, parked in view at MAX_FALLOS
                    with con_propuesta(pid):
                        log.warning("enriquecer: propuesta %s sin leer en CÓDICE (%s)", pid, causa)
                    await _contar_fallo_de_lectura(session, pid, ids)
                else:  # unknown: leave untouched, the run goes on
                    with con_propuesta(pid):
                        log.warning("enriquecer: propuesta %s sin enriquecer (%s)", pid, causa)
        if caja and not caida:  # read fine this run: the outage is over
            await registrar_exito(session, "escaneos")
            await session.commit()
    log.info("enriquecer: %s", conteo)
    return conteo


async def _una(session, pid, payload, completar, obtener, codice, conteo, ids, destinos) -> None:
    p = await session.get(Propuesta, pid)
    contenido = copy.deepcopy(p.contenido)
    fuente, nur = contenido["fuente"], contenido.get("nur")
    adjuntos = await asyncio.to_thread(codice.adjuntos, fuente, payload["id"])
    if not adjuntos:
        sin = {"documento_ids": [], "version": PROMPT_PUNTOS}
        if await _escribir(session, pid, None, sin, falta=True):
            conteo["sin_adjunto"] += 1
        await session.commit()
        return
    tipo = "pliego" if contenido.get("deteccion", {}).get("tipo") == "pliego" else "acta"
    hdr = await asyncio.to_thread(codice.hdr, fuente, nur) if nur else ""
    textos, metodo, paginas, leidas, truncado, fallo = [], None, 0, 0, False, None
    ilegible = False
    lector = await asyncio.to_thread(obtener, fuente)
    for a in adjuntos:
        try:
            datos = await asyncio.to_thread(_leer, lector, a)
            doc = await guardar_documento(session, datos, tipo)
            r = await texto_de(session, doc)
            await session.commit()  # the document and its text outlive any later failure
        except Exception as e:
            if not _permanente(e):
                raise
            await session.rollback()
            fallo = fallo or e
            continue
        ids.append(str(doc.id))
        textos.append(r.texto)
        metodo = metodo if metodo == "ocr" else r.metodo
        paginas += r.paginas
        leidas += r.paginas_leidas
        truncado = truncado or r.truncado
        ilegible = ilegible or r.ilegible
    if fallo and ids:  # some read, some did not: a human decides (escaneo_error)
        raise fallo
    if fallo:  # none could be read: same as having no document
        escaneo = {"documento_ids": ids, "error": type(fallo).__name__, "version": PROMPT_PUNTOS}
        await _escribir(session, pid, None, escaneo, falta=True)
        await session.commit()
        return
    extra = {"metodo": metodo, "paginas": paginas, "paginas_leidas": leidas, "truncado": truncado}
    tokens = await procesar_texto(
        session, pid, "\n\n".join(textos), ids, metodo,
        completar=completar, hdr=hdr, destinos=destinos, extra=extra, ilegible=ilegible,
    )  # fmt: skip
    if tokens is not None:
        conteo["enriquecidas"] += 1
        conteo["tokens"] += tokens


async def _completar_detector(*args, **kwargs):
    return await llm.completar_json(*args, agente="detector", **kwargs)  # spend under its agent


async def procesar_texto(
    session, pid, texto: str, documento_ids: list[str], metodo: str,
    *, completar=None, hdr: str = "", destinos=None, extra: dict | None = None,
    ilegible: bool = False,
) -> int | None:  # fmt: skip
    """Tail of the enrichment: message, LLM, write. Returns the LLM tokens when it wrote, else
    None. Blank text parks the proposal as `falta_documento` (also called with other scans)."""
    p = await session.get(Propuesta, pid)
    contenido = copy.deepcopy(p.contenido)
    truncado = bool((extra or {}).get("truncado"))
    escaneo = {"documento_ids": documento_ids, "metodo": metodo, "version": PROMPT_PUNTOS}
    escaneo |= {"truncado": truncado} | (extra or {})
    if not texto.strip():  # nothing readable: no point asking the LLM
        await _escribir(session, pid, None, escaneo | {"vacio": True}, "escaneo_vacio", falta=True)
        await session.commit()
        return None
    destinos = destinos or await destinos_del_detector(session)
    escaneo["version_items"] = PROMPT_ITEMS
    escaneos = texto[:MAX_ESCANEO]
    if completar in (None, llm.completar_json):
        completar = _completar_detector
    items, malos = await _items(completar, contenido, hdr, escaneos)
    investigacion, fichas = await _investigacion(session, items, malos)
    contexto = destinos.contexto | {
        "tipo": contenido.get("deteccion", {}).get("tipo"),
        "citas": {f.id for f in fichas},
    }
    mensaje = _mensaje(contenido, hdr, escaneos, destinos, _contexto(fichas, destinos))
    res = await completar(PROMPT, mensaje, PuntosV5, contexto=contexto)
    if res.datos is None:
        raise SalidaInvalida("salida inválida del LLM")
    datos = res.datos
    # place resolved against the INE catalog, never by the LLM (rule 2)
    geo = (await load_context(session)).geo.resolve(datos.departamento, datos.municipio)
    cabecera = {
        "departamento": datos.departamento,
        "municipio": datos.municipio,
        "faltantes": list(datos.faltantes),
        "confianza": datos.confianza,
        "municipio_ine": geo.municipio_ine,
        "problema_lugar": geo.problema if (datos.departamento or datos.municipio) else None,
    }
    puntos = [x.model_dump(mode="json") for x in res.datos.puntos]
    rep = res.datos.representante.model_dump() if res.datos.representante else None
    escrito = await _escribir(
        session,
        pid,
        puntos,
        escaneo,
        "escaneo_truncado" if truncado else None,
        destinos=destinos,
        representante=rep,
        telefonos=llm.extraer_telefonos(f"{hdr}\n{escaneos}"),
        confianza=res.datos.confianza,
        cabecera=cabecera,
        investigacion=investigacion,
        ilegible=ilegible,
    )
    if escrito:  # same transaction: it commits the case or leaves the proposal as written
        await session.flush()
        if await aprobacion_automatica.intentar(session, p):
            await avisar_propuesta_nueva(session, p)  # "abrió el caso"
    await session.commit()
    return res.tokens if escrito else None
