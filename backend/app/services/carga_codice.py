"""Approving a detector proposal creates the case of a CÓDICE document (project rule).

The actor the Detector researched (an organization or a person) is registered and linked as the
demanding actor (`registrar_actores`); without research, or when the analyst corrected the
organization, it is linked by name only when it matches an existing one (plan ruling 6). The name
also stays in the description.
"""

import re
import uuid
from datetime import date, datetime, time
from types import SimpleNamespace

from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.agents.detector.agent import RESPUESTA_SIN_CASO
from app.agents.normalizer.orgs import looks_like_person
from app.api.deps import filtrar_casos
from app.core.context import user_id_var
from app.core.dates import LA_PAZ, hoy_la_paz
from app.core.texto import normalizar
from app.integrations.codice import fuente_de_codigo
from app.models import (
    Acuerdo,
    Auditoria,
    Caso,
    CasoActor,
    CasoDocumento,
    CasoHdr,
    Compromiso,
    Demanda,
    Documento,
    Evento,
    Municipio,
    Propuesta,
    Usuario,
)
from app.models.base import Alcance, Calidad, Origen
from app.models.caso import CASO_CODIGO_SEQ, RolActor, TipoOrigen
from app.models.evento import EstadoEvento
from app.schemas.seguimiento import EventoIn, SeguimientoIn
from app.services import avances_hdr, carga_simat, riesgo_cola, seguimiento
from app.services.actores import aplicar_actores, buscar_o_crear_organizacion, registrar_actores
from app.services.asignacion import asignar_demandas_nuevas
from app.services.carga_simat import CargaError
from app.services.derivacion import cargar_destinos
from app.services.edicion import _bloquear, siguiente_numero
from app.services.estados import DEMANDA_ABIERTA_O_INCUMPLIDA, acuerdo_registrado
from app.services.hdr import hdr_con_caso, mensaje_ocupada
from app.services.parecidos import organizacion_parecida
from app.services.reactivacion import Disparador, reactivar
from app.services.riesgo import recalcular_riesgo

TIPO_ORIGEN = {
    "pliego": TipoOrigen.pliego,
    "acuerdo": TipoOrigen.acuerdo,
    "acta": TipoOrigen.acuerdo,
}


async def caso_creado(session: AsyncSession, p: Propuesta) -> uuid.UUID | None:
    """The case an approved `caso_codice` proposal created: by its documents, else its HDR."""
    c = p.contenido
    ids = (
        [c["documento_id"]]
        if c.get("documento_id")
        else (c.get("escaneo") or {}).get("documento_ids", [])
    )
    if ids:
        return await session.scalar(
            select(CasoDocumento.caso_id)
            .where(CasoDocumento.documento_id.in_([uuid.UUID(i) for i in ids]))
            .limit(1)
        )
    if c.get("nur"):
        return await session.scalar(
            select(Caso.id).where(Caso.codice_expediente == f"{c['fuente']}:{c['nur']}")
        )
    return None


async def cargar_caso_codice(
    session: AsyncSession, p: Propuesta, usuario: Usuario, correccion: dict | None
) -> Caso:
    c, corr = p.contenido, correccion or {}
    d = c.get("deteccion")
    if not d:
        raise CargaError("La propuesta no tiene detección; rechácela.")
    manual = c["fuente"] == "manual"
    if not c.get("nur") and not manual:
        raise CargaError("El documento no tiene hoja de ruta; rechácelo.")
    # A manual upload's source is inferred from its HDR code (v2 shape, else codice2).
    fuente = fuente_de_codigo(c.get("nur")) if manual else c["fuente"]
    expediente = f"{fuente}:{c['nur']}" if c.get("nur") else None
    if expediente and await hdr_con_caso(session, fuente, c["nur"]):
        raise CargaError("Esta hoja de ruta ya tiene un caso.")
    ids = [c["documento_id"]] if manual else (c.get("escaneo") or {}).get("documento_ids", [])
    en_caso = await session.scalar(
        select(Caso.codigo)
        .join(CasoDocumento, CasoDocumento.caso_id == Caso.id)
        .where(CasoDocumento.documento_id.in_([uuid.UUID(i) for i in ids]))
        .limit(1)
    )
    if en_caso:
        raise CargaError(f"Este documento ya está en el caso {en_caso}.")
    duena = await carga_simat.institucion_simat(session)
    if duena is None:
        raise CargaError("No está configurada la institución propietaria de los casos.")

    municipio = corr["municipio_ine"] if "municipio_ine" in corr else c.get("municipio_ine")
    if municipio is not None and await session.get(Municipio, municipio) is None:
        raise CargaError(f"municipio_ine: {municipio!r} no existe en el catálogo.")
    if d["tipo"] == "respuesta" and not corr.get("tipo_origen"):  # the analyst's type wins
        raise CargaError(RESPUESTA_SIN_CASO, 422)
    tipo = corr.get("tipo_origen") or TIPO_ORIGEN.get(d["tipo"])
    if tipo is None:
        raise CargaError("El documento no es un pliego ni un acuerdo.")
    tipo = TipoOrigen(tipo)
    titulo = corr.get("titulo") or d.get("titulo") or (c.get("referencia") or "Sin título")[:200]
    organizacion = corr["organizacion"] if "organizacion" in corr else d.get("organizacion")
    firma = _fecha_firma(c, d)  # the signing date never falls back to the upload date
    fecha = firma or await _fecha_subida(session, ids)

    numero = await session.scalar(select(CASO_CODIGO_SEQ.next_value()))
    caso = Caso(
        id=uuid.uuid4(),
        codigo=f"SIGC-{(fecha or hoy_la_paz()).year}-{numero:05d}",
        tipo_origen=tipo,
        titulo=titulo,
        descripcion=f"Presentado por: {organizacion}" if organizacion else None,
        estado="recibido",
        fase=d.get("fase"),  # prompt_v3; risk is computed from it at creation
        municipio_ine=municipio,
        alcance=Alcance.municipal if municipio else Alcance.nacional,
        institucion_propietaria_id=duena,
        fecha_inicio=fecha,
        codice_expediente=expediente,
        origen=Origen.manual if manual else Origen.codice,
        calidad=Calidad.validado,
    )
    session.add(caso)
    investigacion = dict(c.get("investigacion") or {})
    if "organizacion" in corr:  # the analyst's organization wins over the researched actor
        investigacion["actor"] = None
    org = None
    if not investigacion.get("actor") and organizacion and organizacion.strip():
        # the analyst approved this name: an unknown organization is created, not dropped;
        # a person's name is never made an organization (as in the normalizer)
        nombre = organizacion.strip()
        org = (
            await organizacion_parecida(session, nombre)
            if looks_like_person(nombre)
            else await buscar_o_crear_organizacion(session, nombre)
        )
    if expediente or org:
        await session.flush()  # the case row must exist before its links
    if org:
        session.add(CasoActor(caso_id=caso.id, organizacion_id=org.id, rol=RolActor.demandante))
    if expediente:
        session.add(
            CasoHdr(
                caso_id=caso.id, fuente=fuente, nur=c["nur"],
                origen="manual" if manual else "codice",
            )
        )  # fmt: skip
    for doc_id in dict.fromkeys(ids):
        session.add(
            CasoDocumento(
                caso_id=caso.id, documento_id=uuid.UUID(doc_id),
                origen=Origen.manual if manual else Origen.codice,
            )
        )  # fmt: skip
    await session.flush()
    telefonos, documento_id = c.get("telefonos") or [], uuid.UUID(ids[0]) if ids else None
    await registrar_actores(session, caso, investigacion, telefonos, documento_id)
    await aplicar_actores(session, caso.id, d, telefonos, documento_id)
    puntos = _con_correccion(d.get("puntos") or [], corr.get("puntos"))
    # Before the agreement: a signed acta must end the case in "acuerdo", not "conflicto".
    await registrar_medidas(session, usuario, caso, d.get("medidas"), fecha, firma)
    if tipo == TipoOrigen.pliego:
        await crear_demandas(session, caso, puntos)
    else:
        await crear_acuerdo(session, caso, firma, puntos, None)
        acuerdo_registrado(caso)
    await recalcular_riesgo(session, caso)  # new case: no one else holds its row
    riesgo_cola.marcar(session, caso.id)
    await asignar_demandas_nuevas(session, caso)  # after the risk: it sets the deadline
    return caso


def _fecha_firma(c: dict, d: dict) -> date | None:
    """CÓDICE date, else the date written on the document. A written date in the future or more
    than a year old is ignored (a misread)."""
    if c.get("fecha"):
        return date.fromisoformat(c["fecha"][:10])
    if d.get("fecha_documento"):
        escrita, hoy = date.fromisoformat(d["fecha_documento"][:10]), hoy_la_paz()
        if 0 <= (hoy - escrita).days <= 365:
            return escrita
    return None


async def _fecha_subida(session: AsyncSession, ids: list[str]) -> date | None:
    if not ids:
        return None
    subido = await session.scalar(
        select(Documento.created_at).where(Documento.id == uuid.UUID(ids[0]))
    )
    return subido.astimezone(LA_PAZ).date() if subido else None


async def _fecha_documento(session: AsyncSession, c: dict, d: dict, ids: list[str]) -> date | None:
    """CÓDICE date, else the date written on the document, else the upload date (La Paz)."""
    return _fecha_firma(c, d) or await _fecha_subida(session, ids)


# Pressure measure -> event type (catalog tipo_evento). Amenaza/estado de emergencia/otro: none.
EVENTO_DE_MEDIDA = {
    "bloqueo": "bloqueo",
    "cerco": "cerco",
    "marcha": "marcha",
    "paro": "paro",
    "huelga_hambre": "huelga",
    "toma_instalaciones": "toma_instalaciones",
}


async def registrar_medidas(
    session: AsyncSession,
    usuario: Usuario,
    caso: Caso,
    medidas: list[dict] | None,
    fecha: date | None,
    confiable: date | None,
) -> None:
    """One follow-up per distinct measure the detector read ("ninguna" none); a pressure
    measure also opens its event, which raises the case (seguimiento.efectos_de_caso)."""
    fecha = fecha or hoy_la_paz()
    unicas: dict[str, dict] = {}
    for m in medidas or []:
        if m["codigo"] != "ninguna":
            unicas.setdefault(m["codigo"], m)  # first mention of each code wins
    for m in unicas.values():
        levantada = m["situacion"] == "levantada"
        await seguimiento.registrar_seguimiento(
            session, usuario, caso,
            SeguimientoIn(
                fecha=fecha, situacion=m["cita"], fuente_tipo="codice",
                # E14: a lifted measure is news about the case, not pressure (SIMAT, riesgo)
                medida_presion=None if levantada else m["codigo"],
            ),
            origen=Origen.ia,
        )  # fmt: skip
        # Only a reliable date (CÓDICE's or the written one in range) can open a live event: an
        # announced measure up to 7 days old, one under way up to 3. Otherwise follow-up only.
        dias = (hoy_la_paz() - confiable).days if confiable else None
        viva = dias is not None and dias <= (7 if m["situacion"] == "anunciada" else 3)
        abierto = await session.scalar(
            select(Evento.id).where(
                Evento.caso_id == caso.id,
                Evento.tipo_evento_id == EVENTO_DE_MEDIDA.get(m["codigo"]),
                Evento.estado != EstadoEvento.levantado,
            )
        )  # E13: a measure already open on the case is the same one, not a second event
        if levantada:
            if abierto is not None:  # E14: the organization lifts it, so the event ends
                ev = await session.get(Evento, abierto)
                await seguimiento.editar_evento(session, ev, {"estado": EstadoEvento.levantado})
            continue
        if m["codigo"] in EVENTO_DE_MEDIDA and viva and abierto is None:
            await seguimiento.registrar_evento(
                session, usuario, caso,
                EventoIn(
                    tipo_evento=EVENTO_DE_MEDIDA[m["codigo"]],
                    estado="anunciado" if m["situacion"] == "anunciada" else "activo",
                    inicio=datetime.combine(fecha, time(), LA_PAZ),
                    municipio_ine=caso.municipio_ine,
                ),
                origen=Origen.ia,
            )  # fmt: skip


async def registrar_respuesta(
    session: AsyncSession,
    usuario: Usuario,
    caso: Caso,
    justificacion: str | None,
    fecha: date | None,
    documento_id: uuid.UUID | None,
) -> None:
    """A response document adds no point: it joins the case as a follow-up with the document,
    which the Evaluador reads against the open points (queued after the commit)."""
    texto = (justificacion or "").strip()
    seg = await seguimiento.registrar_seguimiento(
        session, usuario, caso,
        SeguimientoIn(
            fecha=fecha or hoy_la_paz(),
            situacion=f"Respuesta recibida: {texto[:300]}" if texto else "Respuesta recibida.",
            fuente_tipo="unidad",
        ),
    )  # fmt: skip
    if documento_id is not None:
        await avances_hdr.adjuntar(session, seg, await session.get(Documento, documento_id),
                                   Origen.manual)  # fmt: skip
        session.info.setdefault("evaluar_seguimiento", set()).add(seg.id)


async def leer_acta(
    session: AsyncSession, usuario: Usuario, caso: Caso, fecha: date, documento_id
) -> None:
    """E12 (Álvaro, 05/11/2026): an acta joining a case with open points is read against them
    (queued after the commit), so each commitment that answers a point fulfils it."""
    if documento_id is None or not any(
        "demanda_id" in x for x in await avances_hdr.puntos_abiertos(session, caso.id)
    ):
        return
    seg = await seguimiento.registrar_seguimiento(
        session, usuario, caso,
        SeguimientoIn(
            fecha=fecha, situacion="Acta firmada: se lee contra los puntos del pliego.",
            fuente_tipo="otra",
        ),
    )  # fmt: skip
    await avances_hdr.adjuntar(
        session, seg, await session.get(Documento, documento_id), Origen.manual
    )
    session.info.setdefault("evaluar_seguimiento", set()).add(seg.id)


def _con_correccion(puntos: list[dict], cambios: list[dict] | None) -> list[dict]:
    """The analyst's destination for a point replaces the proposed one (numero = position)."""
    puntos = [dict(p) for p in puntos]
    for cambio in cambios or []:
        n = cambio["numero"]
        if not 1 <= n <= len(puntos):
            raise CargaError(f"Corrección no válida en: puntos (no existe el punto {n}).", 422)
        # a new destination drops the AI's reason for the old one, unless the correction gives one
        puntos[n - 1] |= {"cargo_id": None, "entidad_sigla": None, "fuera_de_competencia": False}
        puntos[n - 1] |= {"por_que": None, "citas": None}
        puntos[n - 1] |= {k: v for k, v in cambio.items() if k != "numero"}
    return puntos


_IA = dict(origen=Origen.ia, calidad=Calidad.validado)


def _plazo(punto: dict) -> date | None:
    return date.fromisoformat(punto["plazo"]) if punto.get("plazo") else None


def del_ministerio(punto: dict) -> bool:
    """Only this ministry's points become demands. A point that names another ministry, the
    Presidencia or another State organ is never registered (Álvaro, 2026-11-01 for organs,
    2026-11-03 for every ministry: "no deberían ni aparecer"). A fuera_de_competencia point that
    names no ministry stays: unknown, the analyst decides."""
    return not (punto.get("fuera_de_competencia") and punto.get("ministerio"))


_VACIAS = frozenset(
    "a al con de del e el en la las lo los o para por que se su sus u un una unos unas y".split()
)


def _palabras(texto: str) -> set[str]:
    return set(re.findall(r"[a-z0-9]+", normalizar(texto))) - _VACIAS


MARCADOR = "atender los puntos"  # the detector's placeholder (prompt_v3 and later)


def _es_marcador(punto: dict) -> bool:
    """The placeholder for points detailed in another document ("Atender los puntos planteados
    en el pliego del…"): on a case that already has demands, those are its points."""
    return any(normalizar(punto.get(k) or "").startswith(MARCADOR) for k in ("texto", "que_piden"))


def _repetido(punto: dict, abiertos: list[tuple[int, set[str]]]) -> int | None:
    """Number of the open demand that already is this point: >= 90 % of its words are in it,
    by the model's summary or by the document's own words (each re-read paraphrases the summary
    anew: simulacro E15). A point of fewer than 5 words is never a repeat ("Perforación de
    pozos" is a new ask).
    shortcut: word overlap, no synonyms or paraphrase; upgrade to embeddings if it misses."""
    for campo in ("que_piden", "texto"):
        palabras = _palabras(punto.get(campo) or "")
        if len(palabras) < 5:
            continue
        igual = next(
            (n for n, otra in abiertos if len(palabras & otra) >= 0.9 * len(palabras)), None
        )
        if igual is not None:
            return igual
    return None


def reiteran(contenido: dict, caso_id: uuid.UUID, correccion: dict | None) -> dict[int, int]:
    """E20: point index -> open demand it claims again, as the reiteracion agent marked it for
    this very case; the points the analyst kept as new (`nuevos`) are left out."""
    r = contenido.get("reiteraciones") or {}
    if r.get("caso_id") != str(caso_id):
        return {}  # never marked, or read against another case than the one chosen
    nuevos = set((correccion or {}).get("nuevos") or [])
    return {int(i): n for i, n in (r.get("puntos") or {}).items() if int(i) not in nuevos}


async def _reclamos(session, usuario, caso, omitidos: list[dict], fecha) -> None:
    """A point that claims an open demand again joins the case as that demand's follow-up."""
    for o in omitidos:
        if o.get("reclamo"):
            await seguimiento.registrar_seguimiento(
                session, usuario, caso,
                SeguimientoIn(
                    fecha=fecha or hoy_la_paz(), fuente_tipo="otra",
                    situacion=f"Reclamo sobre el punto {o['igual_a']}: {o['texto']}"[:2000],
                ),
                origen=Origen.ia,
            )  # fmt: skip


def _adoptar_plazo(session, demanda: Demanda, punto: dict) -> None:
    """A skipped point's deadline goes to the open demand it repeats when that one has none
    (simulacro 06/11: "hasta fin de mes" was lost). A deadline already set is kept."""
    plazo = _plazo(punto)
    if plazo is None or demanda.plazo is not None:
        return
    demanda.plazo = plazo
    session.add(
        Auditoria(
            usuario_id=user_id_var.get(), accion="adoptar_plazo", objeto_tipo="demanda",
            objeto_id=str(demanda.id), antes={"plazo": None}, despues={"plazo": plazo.isoformat()},
        )
    )  # fmt: skip


async def crear_demandas(
    session: AsyncSession, caso: Caso, puntos: list[dict], reiteran: dict[int, int] | None = None
) -> tuple[int, list[dict]]:
    """One demand per point, numbered after the case's last (the caller holds the case lock).
    A point an open demand of the case already has is skipped and audited (a re-sent pliego
    must not duplicate it; a re-sent fulfilled one is kept), and so is one the reiteracion agent
    marked as a claim on an open demand (`reiteran`, E20). Returns (created, skipped)."""
    inicio = await siguiente_numero(session, caso)
    destinos = await cargar_destinos(session, caso.institucion_propietaria_id)
    por_numero = {
        d.numero: d
        for d in await session.scalars(
            select(Demanda).where(
                Demanda.caso_id == caso.id, Demanda.estado.in_(DEMANDA_ABIERTA_O_INCUMPLIDA)
            )
        )
    }
    abiertos = [(n, _palabras(d.texto)) for n, d in por_numero.items()]
    numeros = set(por_numero)
    nuevos, omitidos = [], []
    for i, p in enumerate(puntos):
        if not del_ministerio(p):
            continue
        if abiertos and _es_marcador(p):  # its points are already the case's (simulacro FERDE)
            continue
        igual, reclamo = _repetido(p, abiertos), False
        if igual is None and (reiteran or {}).get(i) in numeros:
            igual, reclamo = reiteran[i], True
        if igual is None:
            nuevos.append(p)
            continue
        marca = {"reclamo": True} if reclamo else {}
        omitidos.append({"texto": p["texto"], "igual_a": igual, **marca})
        session.add(
            Auditoria(
                usuario_id=user_id_var.get(),
                accion="omitir_reiteracion" if reclamo else "omitir_duplicado",
                objeto_tipo="caso", objeto_id=str(caso.id), antes={"texto": p["texto"]},
                despues={"igual_a": igual},
            )
        )  # fmt: skip
        _adoptar_plazo(session, por_numero[igual], p)
    for n, pt in enumerate(nuevos, start=inicio):
        demanda = Demanda(
            caso_id=caso.id, numero=n, texto=pt["texto"], plazo=_plazo(pt),
            por_que=pt.get("por_que"), citas=pt.get("citas") or None, **_IA,
        )  # fmt: skip
        try:
            destinos.aplicar(demanda, pt)  # the point's own derivation, in the order proposed
        except ValueError as e:
            raise CargaError(str(e), 422) from None
        session.add(demanda)
    return len(nuevos), omitidos


def _anotar_omitidos(p, omitidos: list[dict]) -> None:
    """The proposal keeps the skipped points, so the analyst sees them in its detail."""
    if omitidos:
        p.contenido = {**p.contenido, "omitidos": omitidos}


async def crear_acuerdo(
    session: AsyncSession,
    caso: Caso,
    fecha: date | None,
    puntos: list[dict],
    documento_id,
    lugar: str | None = None,
) -> Acuerdo | None:
    """One agreement with a commitment per point of this ministry, each with the unit the point
    derives to (as a demand); nothing when the document names no such points."""
    puntos = list(filter(del_ministerio, puntos))
    if not puntos:
        return None
    destinos = await cargar_destinos(session, caso.institucion_propietaria_id)
    acuerdo = Acuerdo(
        id=uuid.uuid4(),
        caso_id=caso.id,
        fecha_firma=fecha,
        lugar=lugar,
        documento_id=documento_id,
        **_IA,
    )
    session.add(acuerdo)
    for pt in puntos:
        compromiso = Compromiso(
            acuerdo_id=acuerdo.id, texto=pt["texto"], fecha_limite=_plazo(pt), **_IA
        )
        try:
            destinos.aplicar(compromiso, pt)
        except ValueError as e:
            raise CargaError(str(e), 422) from None
        session.add(compromiso)
    return acuerdo


async def agregar_a_caso(
    session: AsyncSession, p: Propuesta, usuario: Usuario, correccion: dict | None
) -> None:
    """Approving `pliego_caso` / `acta_caso`: the points join the existing case. On a case in
    vigilancia that is a reactivation (plan ruling 8): the new points count as what is open."""
    caso = await session.get(Caso, p.objeto_id)
    if caso is None:
        raise CargaError("El caso ya no existe; rechace la propuesta.")
    await _bloquear(session, caso)  # same lock as the manual adds
    if caso.estado == "cerrado":
        raise CargaError("El caso está cerrado.", 409)
    d, c = p.contenido, correccion or {}
    # The analyst's type wins over the detector's (rule 1).
    tipo = (
        c.get("tipo") or d.get("tipo") or ("pliego" if p.objeto_tipo == "pliego_caso" else "acta")
    )
    if tipo == "respuesta":  # no points: a follow-up, never a reactivation (incumplidos ignored)
        fecha = _fecha_firma({}, d)
        await registrar_medidas(session, usuario, caso, d.get("medidas"), fecha, fecha)
        await registrar_respuesta(
            session, usuario, caso, d.get("justificacion"), fecha, uuid.UUID(d["documento_id"])
        )
        return
    puntos = p.contenido.get("puntos") or []
    if not puntos:
        raise CargaError("La propuesta no tiene puntos; rechácela.")
    fecha = await _fecha_documento(
        session, {}, d, [d["documento_id"]] * bool(d.get("documento_id"))
    )
    # Before the agreement: a signed acta must end the case in "acuerdo", not "conflicto".
    await registrar_medidas(session, usuario, caso, d.get("medidas"), fecha, _fecha_firma({}, d))
    nuevas = len(puntos)
    if tipo == "pliego":
        marcas = reiteran(p.contenido, caso.id, c)
        nuevas, omitidos = await crear_demandas(session, caso, puntos, marcas)
        _anotar_omitidos(p, omitidos)
        await _reclamos(session, usuario, caso, omitidos, fecha)
    else:
        escrita = _fecha_firma({}, d)  # the date written on the acta, when plausible
        texto_fecha = c.get("fecha_firma") or p.contenido.get("fecha") or (escrita and str(escrita))
        if not texto_fecha:  # the manual path requires it too
            raise CargaError("Indique la fecha de firma del acta.", 422)
        firma = date.fromisoformat(texto_fecha[:10])
        documento = uuid.UUID(p.contenido["documento_id"])
        await crear_acuerdo(session, caso, firma, puntos, documento, c.get("lugar"))
        acuerdo_registrado(caso)
        await leer_acta(session, usuario, caso, firma, documento)
    riesgo_cola.marcar(session, caso.id)
    if caso.estado == "vigilancia" or c.get("incumplidos"):
        subido = (
            "pliego subido al caso" if p.objeto_tipo == "pliego_caso" else "acta subida al caso"
        )
        disparador = Disparador(
            "pliego", documento_id=p.contenido.get("documento_id"),
            referencia=p.contenido.get("referencia") or subido,
        )  # fmt: skip
        await _reactivar(session, usuario, caso, disparador, c.get("incumplidos", []), nuevas)
    await asignar_demandas_nuevas(session, caso)  # after any reactivation moved the state


async def _reactivar(session, usuario, caso, disparador, incumplidos, demandas_nuevas) -> Caso:
    try:
        return await reactivar(session, usuario, caso.id, disparador, incumplidos, demandas_nuevas)
    except HTTPException as e:
        raise CargaError(e.detail, e.status_code) from None


async def unir_a_caso(
    session: AsyncSession, p: Propuesta, usuario: Usuario, correccion: dict | None
) -> Caso:
    """Approving `reactivacion_caso`: the detected document joins an existing case; one in
    standby is also reactivated, an active one just takes it, a closed one refuses. With
    `crear_nuevo` it becomes a new case, as `caso_codice` (plan ruling 7)."""
    c, corr = p.contenido, correccion or {}
    original, por_hdr = c["deteccion_original"], c.get("motivo") == "hdr"
    salida = (
        "rechace la propuesta" if por_hdr else "apruebe la propuesta como caso nuevo o rechácela"
    )
    if corr.get("crear_nuevo"):
        if por_hdr:
            raise CargaError(
                "Esta hoja de ruta ya tiene un caso: únala a ese caso o rechace la propuesta.", 422
            )
        nueva = SimpleNamespace(contenido=original)
        caso_corr = dict(corr.get("caso") or {})
        if corr.get("tipo") in TIPO_ORIGEN:
            caso_corr.setdefault("tipo_origen", TIPO_ORIGEN[corr["tipo"]])
        return await cargar_caso_codice(session, nueva, usuario, caso_corr)
    destino = uuid.UUID(str(corr.get("caso_destino") or c["caso_destino"]))
    # Scope first (rule 8): a case the analyst cannot see is never locked.
    caso = await session.scalar(filtrar_casos(select(Caso).where(Caso.id == destino), usuario))
    if caso is None:
        raise CargaError("Caso no encontrado.", 404)
    await _bloquear(session, caso)
    if caso.estado == "cerrado":
        raise CargaError(f"El caso está cerrado; {salida}.")
    d = original["deteccion"]
    tipo = corr.get("tipo") or d["tipo"]  # the analyst's type wins (rule 1)
    respuesta = tipo == "respuesta"
    # A case that already left vigilancia only takes the document: nothing to reactivate; a
    # response never reactivates (the Evaluador reads it against the open points) and its
    # incumplidos are ignored.
    reactiva = caso.estado == "vigilancia" and not respuesta
    if caso.estado != "vigilancia" and not respuesta and corr.get("incumplidos"):
        raise CargaError("El caso ya no está en vigilancia: no marque ítems incumplidos.", 422)
    manual = original["fuente"] == "manual"
    nur = original.get("nur")
    fuente = fuente_de_codigo(nur) if manual else original["fuente"]
    documento_id = uuid.UUID(original["documento_id"]) if manual else None
    ids = (
        [str(documento_id)] if manual else (original.get("escaneo") or {}).get("documento_ids", [])
    )
    en_otro = await session.scalar(
        select(Caso.codigo)
        .join(CasoDocumento, CasoDocumento.caso_id == Caso.id)
        .where(CasoDocumento.documento_id.in_([uuid.UUID(i) for i in ids]), Caso.id != caso.id)
        .limit(1)
    )
    if en_otro:
        raise CargaError(f"Este documento ya está en el caso {en_otro}.")
    if nur:
        otro = await hdr_con_caso(session, fuente, nur)
        if otro is not None and otro != caso.id:
            raise CargaError(await mensaje_ocupada(session, caso.id, fuente, nur))
        if otro is None:
            session.add(
                CasoHdr(
                    caso_id=caso.id, fuente=fuente, nur=nur, origen="manual" if manual else "codice"
                )
            )
    ya = set(
        await session.scalars(
            select(CasoDocumento.documento_id).where(CasoDocumento.caso_id == caso.id)
        )
    )
    for doc_id in dict.fromkeys(ids):
        if uuid.UUID(doc_id) not in ya:
            session.add(
                CasoDocumento(
                    caso_id=caso.id, documento_id=uuid.UUID(doc_id),
                    origen=Origen.manual if manual else Origen.codice,
                )
            )  # fmt: skip
    # The representative becomes a case contact, as on a new case.
    await aplicar_actores(
        session, caso.id, d, original.get("telefonos") or [], uuid.UUID(ids[0]) if ids else None
    )
    puntos = d.get("puntos") or []
    nuevas = len(puntos)
    fecha = await _fecha_documento(session, original, d, ids)
    await registrar_medidas(
        session, usuario, caso, d.get("medidas"), fecha, _fecha_firma(original, d)
    )
    if respuesta:
        primero = uuid.UUID(ids[0]) if ids else None
        await registrar_respuesta(
            session, usuario, caso, d.get("justificacion"), _fecha_firma(original, d), primero
        )
    elif tipo == "pliego":
        marcas = reiteran(c, caso.id, corr)
        nuevas, omitidos = await crear_demandas(session, caso, puntos, marcas)
        _anotar_omitidos(p, omitidos)
        await _reclamos(session, usuario, caso, omitidos, fecha)
    else:
        escrita = _fecha_firma({}, d)  # the date written on the acta, when plausible
        texto_fecha = corr.get("fecha_firma") or original.get("fecha") or (escrita and str(escrita))
        if not texto_fecha:  # as when an acta is added to a case
            raise CargaError("Indique la fecha de firma del acta.", 422)
        firma = date.fromisoformat(texto_fecha[:10])
        await crear_acuerdo(session, caso, firma, puntos, documento_id)
        acuerdo_registrado(caso)
        await leer_acta(session, usuario, caso, firma, documento_id)
    if not reactiva:
        await recalcular_riesgo(session, caso)
    else:
        disparador = Disparador(
            "pliego", documento_id=documento_id, referencia=c.get("referencia") or "pliego nuevo"
        )
        caso = await _reactivar(
            session, usuario, caso, disparador, corr.get("incumplidos", []), nuevas
        )
    await asignar_demandas_nuevas(session, caso)
    return caso
