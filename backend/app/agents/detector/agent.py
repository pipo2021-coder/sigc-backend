"""Detector agent: finds petitions, agreements and minutes among external CÓDICE documents.

Two levels (plan 4b-2): a cheap keyword filter on the reference, then one LLM call that reads the
reference, the sender and the HDR text. It only writes `propuesta` rows (`caso_codice`) and its own
verdict on the staging row. The municipality is resolved against the INE catalog, never by the LLM.
"""

import asyncio
import contextlib
import logging
from pathlib import Path

from sqlalchemy import delete, or_, select, text, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.agents import llm
from app.agents.classifier.agent import cargar_catalogos
from app.agents.detector.schema import Deteccion, DeteccionV3
from app.agents.normalizer.agent import load_context
from app.agents.reiteracion import agent as reiteracion
from app.core.audit import audit_bulk
from app.core.config import settings
from app.core.db import engine
from app.core.texto import normalizar  # noqa: F401  (re-exported for existing callers)
from app.integrations.codice import FUENTE_V2, connect_codice, fuente_de_codigo
from app.integrations.codice.documentos import existe_nur, leer_texto_hdr
from app.models import Alerta, Caso, Propuesta, StagingCodiceDocumento
from app.models.alerta import TipoAlerta
from app.models.catalogs import MedidaPresion
from app.models.propuesta import EstadoPropuesta
from app.services.carga_simat import institucion_simat
from app.services.derivacion import Destinos, cargar_destinos
from app.services.ejemplos import cargar, con_ejemplos, elegir, tokens_aprox
from app.services.hdr import hdr_con_caso
from app.services.notificaciones import avisar_propuesta_nueva
from app.services.parecidos import casos_parecidos
from app.services.reproponer import no_retirada
from app.services.salud import registrar

log = logging.getLogger("sigc.agents.detector")
AGENTE = "detector"
PROMPT_VERSION = "prompt_v11"
# v4-v8 only add rules (v5: Minister dialogue -> Gabinete; v6: "respuesta" type; v7: acta
# commitments are derived too; v8: deadlines in days from the document); older proposals stay
# reviewable.
VERSIONES_VIGENTES = (
    "prompt_v3", "prompt_v4", "prompt_v5", "prompt_v6", "prompt_v7", "prompt_v8",
    "prompt_v9", "prompt_v10", PROMPT_VERSION,
)  # fmt: skip
PROMPT = (Path(__file__).parent / f"{PROMPT_VERSION}.md").read_text(encoding="utf-8")
CONFIANZA_MINIMA = 0.6  # below this a human must look at it before approving
OBJETO = "caso_codice"
REACTIVACION = "reactivacion_caso"
MAX_CANDIDATOS = 5
# A response (tipo "respuesta") answers points of a case: it can never open one.
RESPUESTA_SIN_CASO = "Este documento responde a un caso existente: elija el caso al cargarlo."
_SIN_REVISAR = (EstadoPropuesta.pendiente, EstadoPropuesta.requiere_revision)


def pasa_filtro(referencia: str, palabras: list[str]) -> bool:
    ref = normalizar(referencia or "")
    return any(p and p in ref for p in (normalizar(p.strip()) for p in palabras))


class _LectorHdr:
    """Reads HDR text from CÓDICE, one connection per source for the whole run."""

    def __init__(self):
        self._pila = contextlib.ExitStack()  # closes every connection even if one close fails
        self._conns: dict[str, object] = {}

    def __call__(self, fuente: str, nur: str) -> str:
        if fuente not in self._conns:
            self._conns[fuente] = self._pila.enter_context(connect_codice(fuente))
        try:
            return leer_texto_hdr(self._conns[fuente], nur)
        except Exception:
            # A read timeout leaves the driver's connection closed: the next row opens a new
            # one instead of failing on the dead one (the stack still closes it at the end).
            self._conns.pop(fuente, None)
            raise

    def viva(self, fuente: str) -> bool:
        """A light query the guard knows (the lookup of one HDR): does the source answer at all?
        Tells a document whose read is always cut from a CÓDICE that is slow for everyone."""
        try:
            if fuente not in self._conns:
                self._conns[fuente] = self._pila.enter_context(connect_codice(fuente))
            existe_nur(self._conns[fuente], "0")
            return True
        except Exception:  # noqa: BLE001 — any failure means "it does not answer"
            self._conns.pop(fuente, None)
            return False

    def cerrar(self) -> None:
        self._pila.close()


def _mensaje(payload: dict, texto_hdr: str) -> str:
    return mensaje_y_telefonos(payload, texto_hdr)[0]


def mensaje_y_telefonos(payload: dict, texto_hdr: str) -> tuple[str, list[str]]:
    """What the LLM reads, and the phones it carried, kept on the server for the case contact."""
    partes = [
        f"Referencia: {payload.get('referencia') or ''}",
        f"Institución remitente: {payload.get('institucion_remitente') or ''}",
        f"Cargo del remitente: {payload.get('cargo_remitente') or ''}",
        *(
            [f"Persona remitente: {payload['persona_remitente']}"]
            if payload.get("persona_remitente")
            else []
        ),
        *(
            [f"Nota de ventanilla: {payload['nota_ventanilla']}"]
            if payload.get("nota_ventanilla")
            else []
        ),
        f"Fecha: {payload.get('fecha_creacion') or ''}",
    ]
    if texto_hdr:
        partes += ["", "Texto de la hoja de ruta:", texto_hdr]
    # Full text, contacts included (Álvaro, 2026-10-30); the phones also feed the contact.
    crudo = "\n".join(partes)
    return crudo, llm.extraer_telefonos(crudo)


async def listas_v3(session: AsyncSession, destinos: Destinos) -> tuple[str, dict]:
    """The closed lists appended to the message and the validation context (prompt_v3)."""
    cat = await cargar_catalogos(session)
    cat["medida_presion"] = set(await session.scalars(select(MedidaPresion.codigo)))
    listas = (
        f"{destinos.texto()}\n\nFASES: {', '.join(sorted(cat['fase']))}\n"
        f"TIPOS DE ORGANIZACION: {', '.join(sorted(cat['organizacion_tipo']))}\n"
        f"MEDIDAS DE PRESION: {', '.join(sorted(cat['medida_presion']))}"
    )
    return listas, destinos.contexto | cat


async def destinos_del_detector(session: AsyncSession) -> Destinos:
    return await cargar_destinos(session, await institucion_simat(session))


def justificar(destinos: Destinos, d: Deteccion) -> str:
    """Why it was detected, preceded by what is asked and where each point goes."""
    if d.tipo == "respuesta":  # it asks nothing: the header would only say so
        return d.justificacion
    return destinos.justificacion([p.model_dump(mode="json") for p in d.puntos], d.justificacion)


async def _duplicada(session: AsyncSession, fuente: str, nur: str | None, fila_id=None) -> bool:
    """One proposal per HDR (fuente, nur), in any state, or a case already created from it.

    A case in standby is the exception (plan ruling 6): each new document of its HDR may be
    proposed once as a reactivation."""
    if not nur:
        return False
    caso_id = await hdr_con_caso(session, fuente, nur)
    if caso_id is not None:
        if await session.scalar(select(Caso.estado).where(Caso.id == caso_id)) != "vigilancia":
            return True
        # Earlier proposals of this HDR made or joined the case: only this document counts.
        return bool(
            await session.scalar(
                select(Propuesta.id)
                .where(
                    Propuesta.objeto_tipo == REACTIVACION,
                    Propuesta.contenido["codice_documento_id"].astext == str(fila_id),
                )
                .limit(1)
            )
        )
    existe = await session.scalar(
        select(Propuesta.id)
        .where(
            Propuesta.objeto_tipo.in_((OBJETO, REACTIVACION)),
            Propuesta.contenido["fuente"].astext == fuente,
            Propuesta.contenido["nur"].astext == nur,
            no_retirada(),  # retired, not answered
            Propuesta.historica.is_(False),
        )
        .limit(1)
    )
    return existe is not None


async def proponer_reactivacion(
    session: AsyncSession, contenido: dict, d, justificacion: str | None = None, **claves
):
    """A `reactivacion_caso` proposal instead of a new case when the petition belongs to a case
    in standby (its HDR) or any open similar case; None otherwise. Nothing joins until approved."""
    if d is None or d.tipo not in ("pliego", "acta", "acuerdo", "respuesta"):
        return None
    duena = await institucion_simat(session)
    if duena is None:
        return None
    nur = contenido.get("nur")
    fuente = fuente_de_codigo(nur) if contenido["fuente"] == "manual" else contenido["fuente"]
    caso_id = await hdr_con_caso(session, fuente, nur) if nur else None
    if caso_id is not None:
        caso = await session.get(Caso, caso_id)
        # A response belongs to its HDR's case in any open state (CÓDICE already skips an
        # active case's HDR in _duplicada: its documents arrive as avances_hdr seguimientos).
        abierto = caso.estado != "cerrado" if d.tipo == "respuesta" else caso.estado == "vigilancia"
        if not abierto or caso.institucion_propietaria_id != duena:
            return None
        candidatos, motivo, disparador = [caso], "hdr", "documento"
    elif d.tipo in ("pliego", "respuesta"):
        municipio = contenido.get("municipio_ine")
        # The organization's cases in any state but closed (plan ruling 5) come first; for a
        # pliego a municipality alone only points at cases in standby, but a response answers a
        # live case, so any open one of its municipality is a candidate (simulacro 05/11/2026).
        candidatos = (
            await casos_parecidos(
                session, duena, d.organizacion, municipio, estados=None,
                estados_por_municipio=None if d.tipo == "respuesta" else ("vigilancia",),
            )
        )[:MAX_CANDIDATOS]  # fmt: skip
        if not candidatos:
            return None
        por_org = await casos_parecidos(session, duena, d.organizacion, None, estados=None)
        motivo = "organizacion" if por_org else "municipio"
        disparador = "pliego" if d.tipo == "pliego" else "documento"
    elif d.organizacion:  # E21: an acta or agreement joins its organization's open case only
        candidatos = (await casos_parecidos(session, duena, d.organizacion, None, estados=None))[
            :MAX_CANDIDATOS
        ]
        if not candidatos:
            return None
        motivo, disparador = "organizacion", "documento"
    else:
        return None
    destino = candidatos[0]
    p = Propuesta(
        agente=AGENTE,
        version_prompt=PROMPT_VERSION,
        objeto_tipo=REACTIVACION,
        objeto_id=destino.id,
        contenido={
            "fuente": contenido["fuente"],
            "nur": nur,
            "caso_destino": str(destino.id),
            "candidatos": [
                {"id": str(c.id), "codigo": c.codigo, "titulo": c.titulo, "estado": c.estado}
                for c in candidatos
            ],
            "disparador": disparador,
            "referencia": contenido.get("referencia"),
            "motivo": motivo,
            "deteccion_original": contenido,
            **claves,
        },  # fmt: skip
        confianza=d.confianza,
        justificacion=justificacion or d.justificacion,
        estado=EstadoPropuesta.requiere_revision
        if contenido.get("revision")
        else EstadoPropuesta.pendiente,
    )
    if d.tipo == "pliego":
        reiteracion.encolar(session, p)  # E20: points the case already has (once committed)
    return p


async def aplicar_si_no_espera(session: AsyncSession, p: Propuesta) -> None:
    """Applies it at once, unless it adds a pliego's points to a case: the reiteracion agent
    marks the ones the case already has first, and applies it then (E20)."""
    if reiteracion.puntos_y_caso(p) is None:
        from app.services import aprobacion_automatica  # noqa: PLC0415

        await aprobacion_automatica.intentar(session, p)


def armar_usuario(fila, texto_hdr: str, listas: str, pool) -> str:
    """The user text of one document (shared with scripts/pasada_historica.py)."""
    return con_ejemplos(
        _mensaje(fila.payload, texto_hdr) + "\n\n" + listas,
        elegir(pool, excluir_objeto_id=fila.id),
    )


def armar_contenido(fila, res, ctx, texto_hdr: str, pool) -> tuple[dict, list[str]]:
    """The LLM result as proposal content plus the reasons a human must look at it first."""
    d = res.datos
    revisar = []
    contenido = {
        "fuente": fila.archivo,
        "nur": fila.payload.get("nur"),
        "cite": fila.payload.get("codigo"),
        "fecha": fila.payload.get("fecha_creacion"),
        "referencia": fila.payload.get("referencia"),
        "institucion_remitente": fila.payload.get("institucion_remitente"),
        "con_texto_hdr": bool(texto_hdr),
        "ejemplos": [str(e.propuesta_id) for e in elegir(pool, excluir_objeto_id=fila.id)],
        "intentos": res.intentos,
        # Phones of the text, for the case contact; analysts only (rule 3).
        "telefonos": mensaje_y_telefonos(fila.payload, texto_hdr)[1],
    }
    if d is None:
        revisar.append("salida_invalida")
        contenido["error"] = res.error
        contenido["municipio_ine"] = None
    else:
        contenido["deteccion"] = d.model_dump(mode="json")
        geo = ctx.geo.resolve(d.departamento, d.municipio)
        contenido["municipio_ine"] = geo.municipio_ine
        if geo.problema and (d.departamento or d.municipio):
            revisar.append(geo.problema)
        if d.confianza < CONFIANZA_MINIMA:
            revisar.append("confianza_baja")
    contenido["revision"] = revisar
    return contenido, revisar


def nueva_propuesta(fila, res, contenido: dict, revisar: list, destinos: Destinos) -> Propuesta:
    d = res.datos
    return Propuesta(
        agente=AGENTE,
        version_prompt=PROMPT_VERSION,
        objeto_tipo=OBJETO,
        objeto_id=fila.id,
        contenido=contenido,
        confianza=d.confianza if d else None,
        justificacion=justificar(destinos, d) if d else "La salida no validó.",
        estado=EstadoPropuesta.requiere_revision if revisar else EstadoPropuesta.pendiente,
    )


CHUNK = 1000
LOCK_KEY = 4_200_117  # advisory lock: one detector run at a time (chain + manual `make detect`)


async def run(
    session: AsyncSession, completar=llm.completar_json, texto_hdr=None, ids=None
) -> dict[str, int]:
    """`ids` (dev simulation only): evaluate exactly these staging rows, again if already done."""
    # Session-level locks belong to one connection, so it gets its own, held for the whole run.
    async with engine.connect() as lock:
        if not await lock.scalar(text("SELECT pg_try_advisory_lock(:k)"), {"k": LOCK_KEY}):
            log.info("detector: otra corrida en curso, se omite")
            return {"omitido": 1}
        try:
            return await _run(session, completar, texto_hdr, ids)
        finally:
            await lock.scalar(text("SELECT pg_advisory_unlock(:k)"), {"k": LOCK_KEY})


def _transitorios() -> tuple[type[BaseException], ...]:
    """Errors that say nothing about the row (provider or CÓDICE hiccups); imported defensively."""
    tipos: list[type[BaseException]] = [OSError, TimeoutError]  # OSError covers connection drops
    for modulo, nombres in (
        ("litellm", ("RateLimitError", "Timeout", "APIConnectionError", "ServiceUnavailableError")),
        # InterfaceError: what a connection that a timeout closed gives on its next use
        ("pymysql.err", ("OperationalError", "InterfaceError")),
        ("psycopg", ("OperationalError", "InterfaceError")),  # CÓDICE v2: statement_timeout
    ):
        with contextlib.suppress(ImportError):
            mod = __import__(modulo, fromlist=["x"])
            tipos += [t for n in nombres if isinstance(t := getattr(mod, n, None), type)]
    return tuple(tipos)


TRANSITORIOS = _transitorios()


class FuenteLenta(Exception):
    """It is the source that is slow, not the row: a read was cut for time and the source does
    not answer a light query either, or MAX_CORTES reads of one run were cut. That row is not
    charged and the run stops reading the source."""


MAX_CORTES = 3  # reads cut for time in one run and source before the run stops reading it
FUENTE_LENTA = (
    "CÓDICE respondió lento: sus lecturas se cortaron por tiempo y la corrida dejó de leerlo, "
    "sin contarle el fallo a los documentos que no se leyeron."
)


def corte_por_tiempo(e: BaseException) -> bool:
    """The database cut this very read for taking too long (the v2 statement_timeout, or v1's
    read timeout, which pymysql reports as 2013). It will happen again for the same row, unlike
    a connection that could not be opened; matched by name, the drivers are imported lazily."""
    nombre = type(e).__name__
    return nombre == "QueryCanceled" or (nombre == "OperationalError" and e.args[:1] == (2013,))


def es_pasajero(e: BaseException) -> bool:
    """Connection trouble (cannot open, was cut, credentials) or a provider hiccup: it says
    nothing about the row. A read cut for time, or any query error, is about the row."""
    return isinstance(e, TRANSITORIOS) and not corte_por_tiempo(e)


MAX_FALLOS = 3  # a row that fails this many runs is parked instead of retried forever


async def _retirar_previas(session: AsyncSession, fila_id) -> None:
    """Drop the document's earlier proposals that no analyst has reviewed yet.

    Re-read under lock: one may have been reviewed while the LLM was answering."""
    previas = await session.scalars(
        select(Propuesta)
        .where(
            Propuesta.agente == AGENTE,
            Propuesta.historica.is_(False),
            or_(
                Propuesta.objeto_id == fila_id,  # a reactivation points at its case instead
                Propuesta.contenido["codice_documento_id"].astext == str(fila_id),
            ),
        )
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    for previa in previas:
        if previa.estado in _SIN_REVISAR:
            await session.execute(
                delete(Alerta).where(
                    Alerta.objeto_id == previa.id, Alerta.tipo == TipoAlerta.propuesta_nueva
                )
            )  # its alert would point at nothing
            await session.delete(previa)
    await session.flush()


async def _run(session: AsyncSession, completar, texto_hdr, ids=None) -> dict[str, int]:
    ctx = await load_context(session)
    destinos = await destinos_del_detector(session)
    from app.services.filtro_detector import palabras_activas  # noqa: PLC0415  (cycle)

    palabras = await palabras_activas(session)  # once per run
    # Pliegos always enter through the mesa de entrada (ventanilla única); other offices
    # receive the tuición entities' own mail (Álvaro, 2026-11-01). Empty = read every office.
    ingreso = {int(x) for x in settings.codice_oficinas_ingreso.split(",") if x.strip()}
    conteo = {
        "evaluados": 0, "filtrados": 0, "propuestas": 0,
        "requiere_revision": 0, "fallidos": 0, "tokens": 0,
    }  # fmt: skip
    S = StagingCodiceDocumento
    # Only rows never evaluated; also true for {"fallos": n} (no version key), so failed
    # rows are retried. A prompt bump does not re-run the backlog (re-run by ids instead).
    sin_evaluar = S.evaluacion["version"].astext.is_(None)
    if ids is not None:
        sin_evaluar = S.id.in_(ids)
    # Keyword-less rows are free (no LLM): clear them all, in chunks. Only rows that pass the
    # filter are capped at `detector_lote`, so the first backfill does not wait days.
    candidatas, ultimo = [], None
    while True:
        consulta = select(S).where(sin_evaluar).order_by(S.id).limit(CHUNK)
        if ultimo is not None:
            consulta = consulta.where(S.id > ultimo)
        chunk = list(await session.scalars(consulta))
        if not chunk:
            break
        ultimo = chunk[-1].id
        sin_palabras, sin_hdr, otra_oficina = [], [], []
        for fila in chunk:
            if (
                ingreso
                and fila.archivo != FUENTE_V2
                and fila.payload.get("id_oficina") not in ingreso
            ):
                otra_oficina.append(fila.id)
            elif not pasa_filtro(fila.payload.get("referencia"), palabras):
                sin_palabras.append(fila.id)
            elif not fila.payload.get("nur"):
                sin_hdr.append(fila.id)  # no HDR: nothing for the LLM to read, no case to open
            else:
                candidatas.append(fila)
        marcadas = {"otra_oficina": otra_oficina, "sin_palabras": sin_palabras, "sin_hdr": sin_hdr}
        for clave, ids in marcadas.items():
            if ids:
                evaluacion = {"version": PROMPT_VERSION, "tipo": "otro"}
                evaluacion["motivo" if clave == "sin_hdr" else "filtro"] = clave
                await session.execute(
                    update(S).where(S.id.in_(ids)).values(evaluacion=evaluacion)
                    .execution_options(synchronize_session=False)
                )  # fmt: skip
        todas = otra_oficina + sin_palabras + sin_hdr
        if todas:
            # An edit may have taken a document out of scope: drop its unreviewed proposal.
            con_propuesta = await session.scalars(
                select(Propuesta.objeto_id)
                .where(Propuesta.agente == AGENTE, Propuesta.objeto_id.in_(todas))
                .distinct()
            )
            for fila_id in list(con_propuesta):
                await _retirar_previas(session, fila_id)
            audit_bulk(
                session,
                "staging_codice_documento",
                {"evaluacion": PROMPT_VERSION, **{k: len(v) for k, v in marcadas.items()}},
            )
            conteo["filtrados"] += len(todas)
        await session.commit()
    # Newest CÓDICE document first: a petition that arrives today must not wait for the backlog.
    candidatas.sort(key=lambda f: (f.archivo, f.id_fuente))  # tie-break; the sort is stable
    candidatas.sort(key=lambda f: f.payload.get("fecha_creacion") or "", reverse=True)
    pendientes = candidatas[: settings.detector_lote]

    listas, contexto = await listas_v3(session, destinos)
    pool = await cargar(session, AGENTE, OBJETO, cache={})  # one owner: no institution filter
    lector = texto_hdr or _LectorHdr()
    limite = asyncio.Semaphore(settings.llm_concurrency)
    textos: dict[tuple, str] = {}
    lectura = asyncio.Lock()  # one pymysql connection per source: never two reads at once
    vivas: set[str] = set()  # sources that answered in this run: a good read or the probe
    lentas: set[str] = set()
    cortes: dict[str, int] = {}  # reads cut for time in this run, per source

    async def leer_hdr(clave: tuple) -> str:
        fuente = clave[0]
        if fuente in lentas:
            raise FuenteLenta(fuente)
        try:
            texto = await asyncio.to_thread(lector, *clave)
        except Exception as e:
            # A read cut for time is charged to its row only if the source is alive in this
            # run: another read of it worked, or it answers a light query. Otherwise it is the
            # source that is slow: nothing is charged and the run stops reading it.
            if corte_por_tiempo(e):
                # A source that answers small queries and is slow for the big ones: each read
                # costs its whole time limit under the read lock. At the third cut of a run it
                # is slow whatever the probe says; at most the first two rows are charged.
                cortes[fuente] = cortes.get(fuente, 0) + 1
                if cortes[fuente] >= MAX_CORTES:
                    lentas.add(fuente)
                    raise FuenteLenta(fuente) from e
                if fuente not in vivas:
                    probar = getattr(lector, "viva", None)  # a plain function: assumed alive
                    if probar is None or await asyncio.to_thread(probar, fuente):
                        vivas.add(fuente)
                    else:
                        lentas.add(fuente)
                        raise FuenteLenta(fuente) from e
            raise
        vivas.add(fuente)
        return texto

    async def evaluar(fila):
        async with limite:
            clave = (fila.archivo, fila.payload.get("nur"))
            async with lectura:
                if clave not in textos:  # documents of one HDR share its text
                    textos[clave] = await leer_hdr(clave) if clave[1] else ""
            mensaje = armar_usuario(fila, textos[clave], listas, pool)
            return await completar(PROMPT, mensaje, DeteccionV3, contexto=contexto)

    try:
        resultados = await asyncio.gather(*(evaluar(f) for f in pendientes), return_exceptions=True)
    finally:
        if texto_hdr is None:
            lector.cerrar()
    for fuente in sorted(lentas):
        log.warning("detector: %s lenta, la corrida dejó de leerla", fuente)
        await asyncio.to_thread(registrar, fuente, False, 0, FUENTE_LENTA)

    hubo_exito = any(not isinstance(r, Exception) for r in resultados)
    if resultados and not hubo_exito:
        tipos = sorted({type(r).__name__ for r in resultados})
        log.warning(
            "detector: todo el lote falló (%d, %s); no cuenta como fallo", len(resultados), tipos
        )
    for fila, res in zip(pendientes, resultados, strict=True):
        if isinstance(res, Exception):
            # Provider or CÓDICE down: the row stays unevaluated and the next run retries it,
            # until it has failed MAX_FALLOS times (a poison row must not block every run).
            causa = type(res).__name__
            log.warning("detector: documento %s sin evaluar (%s)", fila.id_fuente, causa)
            conteo["fallidos"] += 1
            # An outage or a hiccup says nothing about this row. A read cut for time does, even
            # when it is the only row of the batch: otherwise it would never be parked.
            if (
                isinstance(res, FuenteLenta)
                or es_pasajero(res)
                or (not hubo_exito and not corte_por_tiempo(res))
            ):
                continue
            fallos = (fila.evaluacion or {}).get("fallos", 0) + 1
            fila.evaluacion = (
                {"version": PROMPT_VERSION, "tipo": "fallido", "fallos": fallos}
                if fallos >= MAX_FALLOS
                else {"fallos": fallos}
            )
            continue
        d = res.datos
        evaluacion = {
            "version": PROMPT_VERSION, "tipo": d.tipo if d else "invalido",
            "confianza": d.confianza if d else None, "tokens": res.tokens,
        }  # fmt: skip
        conteo["evaluados"] += 1
        conteo["tokens"] += res.tokens
        fila.evaluacion = evaluacion
        # An edited document: its earlier proposal is replaced unless an analyst decided.
        await _retirar_previas(session, fila.id)
        # A CÓDICE reply reaches its case by HDR (registrar_respuestas / avances_hdr): the
        # response type only joins manual uploads (final review I4).
        if d is not None and d.tipo in ("otro", "respuesta"):
            continue
        nur = fila.payload.get("nur")
        if await _duplicada(session, fila.archivo, nur, fila.id):
            fila.evaluacion = evaluacion | {"duplicado": True}
            continue
        contenido, revisar = armar_contenido(
            fila, res, ctx, textos.get((fila.archivo, nur), ""), pool
        )
        reactivacion = await proponer_reactivacion(
            session,
            contenido,
            d,
            justificar(destinos, d) if d else None,
            codice_documento_id=str(fila.id),
        )
        if reactivacion is not None:
            session.add(reactivacion)
            await session.flush()
            await aplicar_si_no_espera(session, reactivacion)
            await avisar_propuesta_nueva(session, reactivacion)
            conteo["propuestas"] += 1
            conteo["requiere_revision"] += bool(revisar)
            continue
        if await hdr_con_caso(session, fila.archivo, nur):
            # A standby case's HDR: only a petition or minutes propose its reactivation.
            fila.evaluacion = evaluacion | {"duplicado": True}
            continue
        nueva = nueva_propuesta(fila, res, contenido, revisar, destinos)
        session.add(nueva)
        await session.flush()  # the next document of the same HDR must see this proposal
        await avisar_propuesta_nueva(session, nueva)
        conteo["propuestas"] += 1
        conteo["requiere_revision"] += bool(revisar)
    await session.commit()
    log.info(
        "detector: %s ejemplos=%d (~%d tokens/llamada)",
        conteo,
        len(elegir(pool)),
        tokens_aprox(elegir(pool)),
    )
    return conteo
