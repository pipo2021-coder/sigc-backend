"""Asociador: proposes CÓDICE route sheets (HDR) for the ministry's open manual or SIMAT cases
without one.

Rules pick up to three candidates per case: a staging document whose sender or reference names the
case's demanding organization or municipality, whose reference looks like the case title and whose
date is close to the case's. An LLM then judges each one; only `misma_nota` / `continuacion` become
a `propuesta` (`asociacion_hdr`) and an analyst approves it (project rule).
"""

import json
import logging
import re
import uuid
from bisect import bisect_left, bisect_right
from dataclasses import dataclass
from datetime import date, timedelta
from pathlib import Path

from rapidfuzz import fuzz, utils
from sqlalchemy import exists, func, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.agents import llm
from app.agents.asociador.schema import UNEN, Juicio
from app.agents.detector.agent import normalizar
from app.core.context import con_propuesta
from app.core.dates import LA_PAZ, hoy_la_paz
from app.core.db import engine
from app.integrations.codice import CODIGO_V2, FUENTE_V2, normalizar_codigo_hr
from app.models import (
    Caso,
    CasoHdr,
    Demanda,
    Municipio,
    Organizacion,
    Propuesta,
    StagingCodiceDocumento,
    StagingSimatCaso,
)
from app.models.aprendizaje import Configuracion
from app.models.base import Origen
from app.models.caso import CasoActor, RolActor
from app.models.propuesta import EstadoPropuesta
from app.services import aprobacion_automatica
from app.services.carga_simat import institucion_simat
from app.services.precision import CITADA
from app.services.reproponer import retirar

log = logging.getLogger("sigc.agents.asociador")
AGENTE = "asociador"
VERSION = "prompt_v1"
PROMPT = (Path(__file__).parent / f"{VERSION}.md").read_text(encoding="utf-8")
CLAVE_JUZGADOS = "asociador_juzgados"  # {"caso_id|fuente|nur": prompt version} judged not to join
CONFIANZA_MINIMA = 0.6  # same threshold as the classifier
OBJETO = "asociacion_hdr"
LOCK_KEY = 4_200_119  # advisory lock: one asociador run at a time (chain + manual `make asociar`)
PUNTAJE_MINIMO = 60
DIAS_VENTANA = 180  # cases considered: reference date within this many days of today
DIAS_CERCANIA = 15  # max distance between the document and the case date
MAX_POR_CASO = 3
MAX_ERRORES_SEGUIDOS = 3  # provider errors in a row after which a run stops judging
LEGADO = ("reglas_v1", "reglas_v2")  # rule-based generations, replaced by this agent
MOTIVO_LEGADO = "Reemplazada por el asociador con IA"
# Words that do not tell one organization or place from another: matching only on them is what made
# v1 tie any "SOLICITA" letter to any case.
GENERICAS = frozenset(
    """
    gobierno autonomo municipal municipio departamental central agraria sindicato federacion
    confederacion asociacion comunidad comunidades organizacion organizaciones productores provincia
    departamento nacional bolivia boliviana boliviano viceministerio ministerio direccion general
    desarrollo junta vecinal vecinos cooperativa union unica trabajadores campesinos originarios
    originaria distrito subcentral regional sector grande agua potable saneamiento basico riego
    regantes rural comite indigena pueblo pueblos nacion mujeres empresa social sociales
    proyecto proyectos usuarios agropecuarios agropecuaria agropecuario productivos productivo
    subalcaldia subcentral mancomunidad
""".split()
)


def _fecha_doc(payload: dict) -> date | None:
    try:
        return date.fromisoformat(str(payload.get("fecha_creacion") or "")[:10])
    except ValueError:
        return None


def _prep(texto: str | None) -> str:
    return utils.default_process(normalizar(texto or ""))  # lowercase, no accents or punctuation


def _distintivas(texto: str | None) -> set[str]:
    return {w for w in _prep(texto).split() if len(w) >= 4 and w not in GENERICAS}


Senas = list[tuple[str, set[str]]]
PRESENTADO_POR = "Presentado por: "
SIMILITUD_PALABRA = 85  # min fuzz.ratio for two words to count as the same name (misspellings)


@dataclass
class Candidato:
    fuente: str
    nur: str
    fila: StagingCodiceDocumento
    puntaje: float
    dias: int
    coincide_con: str


def _sena(etiqueta: str, *otros: str | None) -> tuple[str, set[str]]:
    """Label plus the distinctive words of the label and any other names."""
    return etiqueta, set().union(*map(_distintivas, (etiqueta, *otros)))


async def senas_casos(session: AsyncSession, casos: list[Caso]) -> dict[uuid.UUID, Senas]:
    """Per case, the signs of its demanding organizations, then municipality. A case without a
    demanding actor falls back to the organization in its "Presentado por:" description."""
    filas = await session.execute(
        select(CasoActor.caso_id, Organizacion)
        .join(Organizacion, Organizacion.id == CasoActor.organizacion_id)
        .where(CasoActor.caso_id.in_([c.id for c in casos]), CasoActor.rol == RolActor.demandante)
    )
    senas: dict = {c.id: [] for c in casos}
    for caso_id, o in filas:
        senas[caso_id].append(_sena(o.nombre_normalizado, o.sigla, *(o.alias or [])))
    municipios = dict((await session.execute(
        select(Municipio.codigo_ine, Municipio.nombre)
        .where(Municipio.codigo_ine.in_({c.municipio_ine for c in casos if c.municipio_ine}))
    )).all())  # fmt: skip
    for c in casos:
        if not senas[c.id] and (c.descripcion or "").startswith(PRESENTADO_POR):
            nombre = c.descripcion.removeprefix(PRESENTADO_POR).split("\n")[0].strip()
            if nombre:
                senas[c.id].append(_sena(nombre))
        if nombre := municipios.get(c.municipio_ine):
            senas[c.id].append(_sena(nombre))
    return senas


def coincide(senas: Senas, palabras_doc: set[str]) -> str | None:
    """Label of the first sign sharing a word with the document, equal or ≥85% similar."""
    return next(
        (
            n
            for n, p in senas
            if any(a == b or fuzz.ratio(a, b) >= SIMILITUD_PALABRA for a in p for b in palabras_doc)
        ),
        None,
    )


def doc_entry(fila: StagingCodiceDocumento) -> tuple | None:
    """(row, date, prepared reference, distinctive words), or None without NUR or date."""
    p = fila.payload
    if not p.get("nur") or not (fecha := _fecha_doc(p)):
        return None
    palabras = _distintivas(p.get("referencia")) | _distintivas(p.get("institucion_remitente"))
    return fila, fecha, _prep(p.get("referencia")), palabras


def docs_ordenados(docs: list) -> tuple[list, list[date]]:
    """The `doc_entry` list sorted by date, with the sorted dates (for `cercanos`)."""
    ordenados = sorted(docs, key=lambda e: e[1])
    return ordenados, [e[1] for e in ordenados]


def cercanos(ordenados: tuple[list, list[date]], fecha_caso: date) -> list:
    """The documents within DIAS_CERCANIA of the date, without scanning all of them."""
    docs, fechas = ordenados
    margen = timedelta(days=DIAS_CERCANIA)
    return docs[
        bisect_left(fechas, fecha_caso - margen) : bisect_right(fechas, fecha_caso + margen)
    ]


def error_proveedor(res) -> bool:
    """The provider failed (no valid or invalid answer to keep): retry the pair next time."""
    return bool(res.error) and not res.intentos


def candidatos(
    caso: Caso, fecha_caso: date, senas: Senas, docs: list, excluir: set[tuple[str, str]]
) -> list[Candidato]:
    """The best MAX_POR_CASO documents for the case, one per HDR (its best-scoring document)."""
    titulo = _prep(caso.titulo)
    mejores: dict[tuple, Candidato] = {}
    for fila, fecha, referencia, palabras in docs:
        clave = (fila.archivo, fila.payload["nur"])
        dias = abs((fecha - fecha_caso).days)
        if clave in excluir or dias > DIAS_CERCANIA:
            continue
        if (nombre := coincide(senas, palabras)) is None:
            continue
        puntaje = fuzz.token_set_ratio(referencia, titulo)
        if puntaje >= PUNTAJE_MINIMO and (clave not in mejores or puntaje > mejores[clave].puntaje):
            mejores[clave] = Candidato(*clave, fila, puntaje, dias, nombre)
    return sorted(mejores.values(), key=lambda c: (-c.puntaje, c.dias, c.fuente, c.nur))[
        :MAX_POR_CASO
    ]


def numero_citado(
    cite: str | None, recepcion: date | None
) -> tuple[str, int, int] | tuple[str, str] | None:
    """(archivo, year, number) of the route sheet a SIMAT "cite" field names, or None; for v2,
    (archivo, full code), since its counter restarts every day."""
    if v2 := CODIGO_V2.search((cite or "").upper()):
        return FUENTE_V2, normalizar_codigo_hr(v2[0])
    numeros = re.findall(r"(?<!\d)\d{4,5}(?!\d)", cite or "")
    anios = [int(n) for n in numeros if len(n) == 4 and 2019 <= int(n) <= 2030]
    sueltos = [int(n) for n in numeros if not (len(n) == 4 and 2019 <= int(n) <= 2030)]
    anio = anios[0] if anios else recepcion.year if recepcion else None
    if not sueltos or anio is None:
        return None
    return (
        ("codice_emapa" if re.search(r"\bEMP\b|EMAPA", cite, re.I) else "codice2"),
        anio,
        sueltos[0],
    )


async def datos_simat(
    session: AsyncSession, casos: list[Caso]
) -> dict[uuid.UUID, tuple[str | None, date | None]]:
    """Per SIMAT case, (citehrfechadoc, fecharecepcion) from its staging row."""
    ids = {str(c.simat_id): c.id for c in casos if c.simat_id}
    filas = await session.execute(
        select(StagingSimatCaso.payload).where(StagingSimatCaso.payload["id"].astext.in_(ids))
    )
    datos = {}
    for (p,) in filas:
        try:
            recepcion = date.fromisoformat(str(p.get("fecharecepcion") or "")[:10])
        except ValueError:
            recepcion = None
        datos[ids[str(p["id"])]] = (p.get("citehrfechadoc"), recepcion)
    return datos


def fecha_referencia(caso: Caso, recepcion: date | None) -> date:
    return recepcion or caso.fecha_inicio or caso.created_at.astimezone(LA_PAZ).date()


async def hoja_citada(
    session: AsyncSession, archivo: str, *numero: int | str
) -> StagingCodiceDocumento | None:
    """The document whose NUR ends in /{year}-{number}, with or without leading zeros (the
    ministry prefix changed between E-MDPRyA and E-MPSMAyA); for v2, the exact code."""
    S = StagingCodiceDocumento
    if archivo == FUENTE_V2:
        (codigo,) = numero
        cond = S.payload["nur"].astext == codigo
    else:
        anio, num = numero
        cond = S.payload["nur"].astext.op("~")(f"/{anio}-0*{num}$")
    return await session.scalar(select(S).where(S.archivo == archivo, cond).order_by(S.id).limit(1))


def armar_usuario(
    caso: Caso,
    demandas: list[str],
    organizacion: str | None,
    municipio: str | None,
    cand: Candidato,
) -> str:
    p = cand.fila.payload
    numeradas = "\n".join(f"{i}. {t}" for i, t in enumerate(demandas, 1)) or "(sin demandas)"
    return (
        f"CASO\nTítulo: {caso.titulo}\nDescripción: {caso.descripcion or ''}\n"
        f"Demandas:\n{numeradas}\nOrganización: {organizacion or '(sin dato)'}\n"
        f"Municipio: {municipio or '(sin dato)'}\n\n"
        f"DOCUMENTO\nAsunto: {p.get('referencia') or ''}\n"
        f"Remitente: {p.get('institucion_remitente') or ''}\n"
        f"Cite: {p.get('codigo') or ''}\nFecha: {p.get('fecha_creacion') or ''}"
    )


async def juzgar(caso, demandas, organizacion, municipio, cand) -> llm.Resultado[Juicio]:
    usuario = armar_usuario(caso, demandas, organizacion, municipio, cand)
    try:
        return await llm.completar_json(PROMPT, usuario, Juicio)
    except Exception as e:  # provider down: keep it visible for a human, no text in the log
        log.warning("asociador: error del modelo (%s)", type(e).__name__)
        return llm.Resultado(None, 0, 0, type(e).__name__)


def nueva_propuesta(caso: Caso, cand: Candidato, res, *, historica: bool = False) -> Propuesta:
    """The one builder of candidate proposals (daily run and self-test)."""
    datos, p = res.datos, cand.fila.payload
    contenido = {
        "fuente": cand.fuente, "nur": cand.nur, "cite": p.get("codigo"),
        "referencia": p.get("referencia"), "institucion_remitente": p.get("institucion_remitente"),
        "fecha": p.get("fecha_creacion"), "staging_id": str(cand.fila.id),
        "puntaje": cand.puntaje, "coincide_con": cand.coincide_con,
        "intentos": res.intentos, "tokens": res.tokens,
    }  # fmt: skip
    if datos:
        contenido |= {"relacion": datos.relacion.value, "confianza": datos.confianza}
    else:
        contenido["revision"] = ["salida_invalida"]  # waits for a person (spec decision 2)
    if res.error:
        contenido["error"] = res.error
    fallo = "Error del modelo." if res.error and not res.intentos else "La salida no validó."
    revisar = datos is None or datos.confianza < CONFIANZA_MINIMA
    return Propuesta(
        agente=AGENTE, version_prompt=VERSION, objeto_tipo=OBJETO, objeto_id=caso.id,
        contenido=contenido, confianza=datos.confianza if datos else None,
        justificacion=f"{datos.justificacion if datos else fallo} "
        f"(nombra a {cand.coincide_con}; asunto parecido {cand.puntaje:.0f}; a {cand.dias} días)",
        estado=EstadoPropuesta.requiere_revision if revisar else EstadoPropuesta.pendiente,
        historica=historica,
    )  # fmt: skip


async def textos_casos(session: AsyncSession, casos: list[Caso]) -> tuple[dict, dict, dict]:
    """What `juzgar` shows the model: demand texts per case id, first demanding organization per
    case id, and municipality names by INE code."""
    ids = [c.id for c in casos]
    demandas: dict = {i: [] for i in ids}
    for caso_id, texto in await session.execute(
        select(Demanda.caso_id, Demanda.texto)
        .where(Demanda.caso_id.in_(ids))
        .order_by(Demanda.numero)
    ):
        demandas[caso_id].append(texto)
    organizaciones = {}
    for caso_id, nombre in await session.execute(
        select(CasoActor.caso_id, Organizacion.nombre_normalizado)
        .join(Organizacion, Organizacion.id == CasoActor.organizacion_id)
        .where(CasoActor.caso_id.in_(ids), CasoActor.rol == RolActor.demandante)
        .order_by(Organizacion.nombre_normalizado)
    ):
        organizaciones.setdefault(caso_id, nombre)
    for c in casos:
        if c.id not in organizaciones and (c.descripcion or "").startswith(PRESENTADO_POR):
            organizaciones[c.id] = c.descripcion.removeprefix(PRESENTADO_POR).split("\n")[0].strip()
    municipios = dict((await session.execute(
        select(Municipio.codigo_ine, Municipio.nombre)
        .where(Municipio.codigo_ine.in_({c.municipio_ine for c in casos if c.municipio_ine}))
    )).all())  # fmt: skip
    return demandas, organizaciones, municipios


async def run(session: AsyncSession) -> dict[str, int]:
    # Session-level locks belong to one connection, so it gets its own, held for the whole run.
    async with engine.connect() as lock:
        if not await lock.scalar(text("SELECT pg_try_advisory_lock(:k)"), {"k": LOCK_KEY}):
            log.info("asociador: otra corrida en curso, se omite")
            return {"omitido": 1}
        await lock.commit()  # do not sit idle in a transaction for the whole run
        try:
            return await _run(session)
        finally:
            await lock.scalar(text("SELECT pg_advisory_unlock(:k)"), {"k": LOCK_KEY})


async def _run(session: AsyncSession) -> dict[str, int]:
    for version in LEGADO:  # their unreviewed proposals would block the AI ones
        await retirar(session, version, (("asociador", OBJETO),), MOTIVO_LEGADO)
    desde = hoy_la_paz() - timedelta(days=DIAS_VENTANA)
    duena = await institucion_simat(session)
    abiertos = list(
        await session.scalars(
            select(Caso).where(
                Caso.institucion_propietaria_id == duena,
                Caso.origen.in_((Origen.manual, Origen.simat)),
                Caso.estado != "cerrado",
                ~exists().where(CasoHdr.caso_id == Caso.id),
            ).order_by(Caso.created_at, Caso.id)
        )
    ) if duena else []  # fmt: skip
    simat = await datos_simat(session, abiertos)
    fechas = {c.id: fecha_referencia(c, simat.get(c.id, (None, None))[1]) for c in abiertos}
    casos = [c for c in abiertos if fechas[c.id] >= desde]
    conteo = {"casos": len(casos), "propuestas": 0, "en_otro_caso": 0}
    if not casos:
        return conteo
    S = StagingCodiceDocumento
    lo = min(fechas[c.id] for c in casos) - timedelta(days=DIAS_CERCANIA)
    hi = max(fechas[c.id] for c in casos) + timedelta(days=DIAS_CERCANIA)
    fecha_doc = func.left(S.payload["fecha_creacion"].astext, 10)  # ISO dates compare as text
    ventana = select(S).where(
        S.payload["nur"].astext.is_not(None),
        fecha_doc >= lo.isoformat(),
        fecha_doc <= hi.isoformat(),
    )
    docs = docs_ordenados([e for f in await session.scalars(ventana) if (e := doc_entry(f))])
    con_caso = set((await session.execute(select(CasoHdr.fuente, CasoHdr.nur))).all())
    previas = list(
        await session.scalars(
            select(Propuesta).where(
                Propuesta.objeto_tipo == OBJETO,
                Propuesta.objeto_id.in_([c.id for c in casos]),
                # a retired rule-based proposal is no answer: the AI judges the pair again
                ~(Propuesta.version_prompt.in_(LEGADO) & Propuesta.revisor_id.is_(None)),
            )
        )
    )

    def par(p):
        return p.objeto_id, p.contenido.get("fuente"), p.contenido.get("nur")

    ya = {par(p) for p in previas}
    rechazadas = {par(p) for p in previas if p.estado == EstadoPropuesta.rechazada}
    senas = await senas_casos(session, casos)
    ids = [c.id for c in casos]
    demandas, organizaciones, municipios = await textos_casos(session, casos)
    guardado = await session.get(Configuracion, CLAVE_JUZGADOS)
    juzgados: dict[str, str] = json.loads(guardado.valor) if guardado else {}
    activos = {str(i) for i in ids}
    juzgados = {k: v for k, v in juzgados.items() if k.split("|")[0] in activos}  # prune

    async def guardar_juzgados() -> None:
        nonlocal guardado
        if guardado is None:
            guardado = Configuracion(clave=CLAVE_JUZGADOS, valor="")
            session.add(guardado)
        guardado.valor = json.dumps(juzgados)

    await guardar_juzgados()

    async def proponer(caso: Caso, fila, extra: dict, confianza: float, texto: str) -> None:
        p = fila.payload
        nueva = Propuesta(
            agente=AGENTE, version_prompt=VERSION, objeto_tipo=OBJETO, objeto_id=caso.id,
            contenido={
                "fuente": fila.archivo, "nur": p["nur"], "cite": p.get("codigo"),
                "referencia": p.get("referencia"),
                "institucion_remitente": p.get("institucion_remitente"),
                "fecha": p.get("fecha_creacion"), "staging_id": str(fila.id), **extra,
            },
            confianza=confianza, justificacion=texto,
        )  # fmt: skip
        session.add(nueva)
        conteo["propuestas"] += 1
        await session.flush()
        await aprobacion_automatica.intentar(session, nueva)
        await session.commit()

    errores = 0  # provider errors in a row
    for caso in casos:
        if conteo.get("interrumpido"):
            break
        cite, recepcion = simat.get(caso.id, (None, None))
        if citada := numero_citado(cite, recepcion):
            if fila := await hoja_citada(session, *citada):
                clave = (fila.archivo, fila.payload["nur"])
                if clave in con_caso:
                    conteo["en_otro_caso"] += 1
                    continue
                if (caso.id, *clave) not in ya:
                    await proponer(
                        caso, fila, {"relacion": CITADA}, 1.0,
                        f"El SIMAT registra la hoja de ruta «{cite}».",
                    )  # fmt: skip
                    continue
                if (caso.id, *clave) not in rechazadas:
                    continue
                # a rejected citation: fall through to the AI candidates
        # The cap is on the best three ever: pairs already proposed (any state) or judged not to
        # join still take a slot.
        for c in candidatos(
            caso, fechas[caso.id], senas[caso.id], cercanos(docs, fechas[caso.id]), con_caso
        ):
            clave = f"{caso.id}|{c.fuente}|{c.nur}"
            if (caso.id, c.fuente, c.nur) in ya or juzgados.get(clave) == VERSION:
                continue
            await session.commit()  # no transaction open while waiting on the model
            res = await juzgar(
                caso, demandas[caso.id], organizaciones.get(caso.id),
                municipios.get(caso.municipio_ine), c,
            )  # fmt: skip
            if error_proveedor(res):  # not stored: the pair is retried next run
                errores += 1
                if errores >= MAX_ERRORES_SEGUIDOS:
                    log.warning("asociador: %d errores seguidos del modelo, se interrumpe", errores)
                    conteo["interrumpido"] = 1
                    break
                continue
            errores = 0
            if res.datos is not None and res.datos.relacion not in UNEN:
                juzgados[clave] = VERSION
                await guardar_juzgados()
                await session.commit()
                continue
            p = nueva_propuesta(caso, c, res)
            session.add(p)
            conteo["propuestas"] += 1
            await session.flush()
            await aprobacion_automatica.intentar(session, p)
            await session.commit()
            with con_propuesta(p.id):
                log.info("asociador", extra={"tokens": res.tokens})
    await session.commit()
    log.info("asociador: %s", conteo)
    return conteo
