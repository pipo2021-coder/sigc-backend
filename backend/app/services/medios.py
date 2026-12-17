"""Media monitor (Sprint 10): keyword filter, grouping of one fact across outlets, case suggestion
and the analysts' alert. Only proposals and alerts are written here (rule 1)."""

import asyncio
import logging
import math
import re
import uuid
from datetime import date, datetime, time, timedelta

from pydantic import ValidationError
from sqlalchemy import Text, and_, func, or_, select, true, update
from sqlalchemy.dialects.postgresql import array
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.audit import audit_bulk
from app.core.context import audit_rows_var
from app.core.dates import LA_PAZ, ahora, hoy_la_paz
from app.core.texto import normalizar
from app.models import (
    Alerta,
    Auditoria,
    Caso,
    CasoActor,
    Demanda,
    Evento,
    Municipio,
    Organizacion,
    Propuesta,
    Usuario,
)
from app.models.alerta import NivelAlerta, TipoAlerta
from app.models.base import Alcance, Calidad, Origen, Rol
from app.models.caso import CASO_CODIGO_SEQ, RolActor, TipoOrigen
from app.models.catalogs import Ministerio, TipoEvento
from app.models.evento import EstadoEvento
from app.models.medios import EstadoNoticia, FuenteMedio, Noticia
from app.models.propuesta import EstadoPropuesta
from app.schemas.seguimiento import EventoIn
from app.services import bloqueos, riesgo_cola
from app.services.consultas import sin_tildes, validar_catalogo
from app.services.riesgo import recalcular_riesgo
from app.services.seguimiento import editar_evento, registrar_evento

log = logging.getLogger("sigc.services.medios")
OBJETO = "evento_medios"
AGENTE = "medios"
# (C) Calibrated on real notes (03/11, text-embedding-3-large): same fact 0.70-0.93, other
# facts 0.28-0.41.
SIMILITUD_HECHO = 0.65
# Outlets name one strike "paro", "huelga" or "paro movilizado": one family for grouping.
FAMILIAS = ({"paro", "paro_movilizado", "huelga"},)


def familia(tipo: str) -> set[str]:
    return next((f for f in FAMILIAS if tipo in f), {tipo})


SIMILITUD_CASO = 0.60  # (C) plan Task 2
DIAS_HECHO = 2
# B3-45: a fact a person undid absorbs its later notes for this many days after the person's
# decision (absorbed notes do not move that clock). After that, and until DIAS_MEMORIA, a note
# of the same fact opens a proposal that waits for a person; later still it is a fact like any.
DIAS_SIGUE = 3
DIAS_MEMORIA = 10
# Reasons the system leaves a press fact for a person (`fallo_aplicar_motivo`, shown in Prensa).
MOTIVO_VIEJA = "La nota más reciente de este hecho es del "
AVISO_VISIBLE = timedelta(hours=24)  # how long a card's `aviso` keeps it in «Por revisar»
# Spec meta 2, whole words on accent-free lowercase text: "paro" must not match "amparo".
_FILTRO = re.compile(
    r"\b(?:bloque(?:o|a|ar|ad)\w*|marcha\w*|paros?|huelga\w*|enfrent\w*|tomas?|tomaron"
    r"|cercos?|vigilia\w*|moviliz\w*|conflict\w*|protest\w*|piquete\w*|ultimatum|pliegos?)\b"
)


def pasa_filtro(texto: str) -> bool:
    return bool(_FILTRO.search(normalizar(texto)))


# "centro de La Paz" names the city, not a place called "centro" (real note 09/11/2026).
_PREFIJO = re.compile(r"^(?:centro|ciudad|casco viejo|zona \S+)\s+de\s+", re.IGNORECASE)
_RUTA = re.compile(r"\s*(y\s+)?(carretera|ruta|camino|tramo|autopista|v[ií]a)\b", re.IGNORECASE)


def municipio_de(geo, lugar: str | None, pista: str | None) -> str | None:
    """INE code of the place the note names, or None (rule 2: only the catalog's codes).

    "Caracollo, Oruro": a department among the parts narrows the others; then the name must be
    unique in Bolivia; the outlet's department is only the last hint (spec meta 3). A part that
    names a road goes last: "carretera Oruro – Potosí, sector de Challapata" is in Challapata
    (ensayo 06/11/2026: the road's cities won three times out of six)."""
    partes = [_PREFIJO.sub("", p.strip()) for p in re.split(r"[,;()]", lugar or "") if p.strip()]
    deps = [d for p in partes if (d := geo.departamento(p)[0])]
    # places first, then roads, then a bare department (its capital, the last resort); stable
    partes.sort(key=lambda p: 2 if geo.departamento(p)[0] else 1 if _RUTA.match(p) else 0)
    for dep in dict.fromkeys([*deps, None, pista]):
        for parte in partes:
            if codigo := geo.resolve(dep, parte).municipio_ine:
                return codigo
    return None


def _coseno(a: list[float], b: list[float]) -> float:
    na, nb = math.hypot(*a), math.hypot(*b)
    return sum(x * y for x, y in zip(a, b, strict=True)) / (na * nb) if na and nb else 0.0


async def _similitudes(embedder, texto: str, otros: list[str]) -> list[float] | None:
    """Cosine of `texto` against each of `otros`; None when the embedder fails (quota, key,
    network): the note goes on as if there were no embedder instead of losing the paid call."""
    try:
        vectores = await asyncio.to_thread(embedder.encode, [texto, *otros])
    except Exception as e:  # noqa: BLE001
        log.warning("medios: embeddings no disponibles (%s)", type(e).__name__)
        return None
    return [_coseno(vectores[0], v) for v in vectores[1:]]


def fecha_hecho(propuesta: Propuesta) -> date:
    """The fact's date: its start, else the earliest publication of its notes, else the day the
    proposal was born (an undated old fact must not absorb today's notes)."""
    c = propuesta.contenido
    if inicio := c["evento"].get("inicio"):
        return date.fromisoformat(inicio)
    fechas = [n["publicada_at"][:10] for n in c["notas"] if n.get("publicada_at")]
    return date.fromisoformat(min(fechas)) if fechas else propuesta.created_at.date()


def deshecho(p: Propuesta) -> bool:
    """A person undid or rejected this fact (B3-45). Turning down a card the system held only
    because its news was old is not that: the person discarded an old note, not the fact."""
    if p.estado != EstadoPropuesta.rechazada or p.revisor_id is None:
        return False
    return p.contenido.get("retenida_por") != "nota_vieja"


def anotar_retencion(p: Propuesta) -> None:
    """After an attempt to apply it: why a press proposal waits for a person, in a field of its
    own (`retenida_por`). `fallo_aplicar_motivo` is text for the screen and a later failure
    overwrites it; what a rejection means is decided by this field."""
    c, causa = p.contenido, None
    if p.estado == EstadoPropuesta.requiere_revision and c.get("evento"):
        if c.get("tras_deshacer"):
            causa = "tras_deshacer"
        elif _vieja(c["evento"]["estado"], _publicada(c["notas"])):
            causa = "nota_vieja"
    if c.get("retenida_por") != causa:
        resto = {k: v for k, v in c.items() if k != "retenida_por"}
        p.contenido = {**resto, **({"retenida_por": causa} if causa else {})}


def absorbe(p: Propuesta) -> bool:
    """An undone fact still takes its notes in silence: DIAS_SIGUE days from the decision."""
    return p.revisado_at is not None and ahora() - p.revisado_at <= timedelta(days=DIAS_SIGUE)


def motivo_tras_deshacer(p: Propuesta) -> str:
    cuando = f" el {p.revisado_at.astimezone(LA_PAZ):%d/%m}" if p.revisado_at else ""
    return (
        f"Una persona lo deshizo{cuando} y la prensa lo sigue informando: revise si corresponde "
        "registrarlo."
    )


def _cerca(p: Propuesta, cuando: date) -> bool:
    return abs((fecha_hecho(p) - cuando).days) < DIAS_HECHO


def _ultima_nota(p: Propuesta) -> date:
    fechas = [n["publicada_at"][:10] for n in p.contenido["notas"] if n.get("publicada_at")]
    return max([fecha_hecho(p), *map(date.fromisoformat, fechas)])


def _a_tiempo(p: Propuesta, cuando: date) -> bool:
    """May `p` be the fact of a note dated `cuando`? Around its own date, always. Later than
    that only for the two that have no event to be recognised by, and only on the text (the
    caller drops these when there is none): a card held for a person, up to DIAS_SIGUE days
    after its latest note (an open window let it swallow any later fact of its type and place,
    and the system applied it with the old card's data); and an undone fact while remembered."""
    if _cerca(p, cuando):
        return True
    if p.estado == EstadoPropuesta.requiere_revision:
        return fecha_hecho(p) <= cuando <= _ultima_nota(p) + timedelta(days=DIAS_SIGUE)
    return deshecho(p) and fecha_hecho(p) <= cuando


async def hecho_pendiente(
    session: AsyncSession, institucion_id: uuid.UUID, evento: dict, cuando: date, embedder
) -> Propuesta | None:
    """The proposal of the same fact (spec meta 4), locked for the update; or None.

    A live one first: pending or held for a person, or one the system applied (its note then
    joins the event, decision 4). Only when no live one matches, one a person undid or rejected
    in the last DIAS_MEMORIA days (B3-45; the caller absorbs the note or holds a new proposal,
    see `absorbe`). One a person approved is never reopened."""
    c = Propuesta.contenido
    municipio = evento["municipio_ine"]
    if municipio is None and embedder is None:
        return None  # no place and no text similarity: too loose to call it the same fact
    filas = await session.scalars(
        select(Propuesta)
        .where(
            Propuesta.agente == AGENTE,
            Propuesta.objeto_tipo == OBJETO,
            or_(
                Propuesta.estado.in_(
                    (EstadoPropuesta.pendiente, EstadoPropuesta.requiere_revision)
                ),
                and_(Propuesta.estado == EstadoPropuesta.aprobada, Propuesta.aprobada_por_sistema),
                and_(  # undone facts pile up for ever: only the recently decided are locked
                    Propuesta.estado == EstadoPropuesta.rechazada,
                    Propuesta.revisor_id.is_not(None),
                    Propuesta.revisado_at >= ahora() - timedelta(days=DIAS_MEMORIA),
                ),
            ),
            Propuesta.historica.is_(False),
            c["institucion_id"].astext == str(institucion_id),
            c["evento"]["tipo_evento"].astext.in_(familia(evento["tipo_evento"])),
            # A national note (no place) may be the same fact as a local one; two different
            # places never are.
            or_(
                c["evento"]["municipio_ine"].astext.is_(None),
                c["evento"]["municipio_ine"].astext == municipio,
            )
            if municipio
            else true(),
        )
        .order_by(Propuesta.created_at)
        .with_for_update()
        .execution_options(populate_existing=True)  # the locked row, not a stale copy
    )
    candidatas = [
        p
        for p in filas
        if (p.estado != EstadoPropuesta.rechazada or deshecho(p)) and _a_tiempo(p, cuando)
    ]
    if not candidatas:
        return None
    sims = embedder and await _similitudes(
        embedder, evento["resumen"], [p.contenido["evento"]["resumen"] for p in candidatas]
    )
    if sims is None:  # no embedder, or it failed: type + same known place + date only
        if not municipio:
            return None
        # Without the text only the days around the fact's own date count, for every kind:
        # later, the same type and place may be another blockade, and joining it to a held or
        # an undone one would hide it.
        mismos = [
            p
            for p in candidatas
            if p.contenido["evento"]["municipio_ine"] == municipio and _cerca(p, cuando)
        ]
        return next(
            (p for p in mismos if not deshecho(p)), next((p for p in mismos if deshecho(p)), None)
        )

    def mejor(grupo: list[int]) -> Propuesta | None:
        i = max(grupo, key=sims.__getitem__, default=None)
        return candidatas[i] if i is not None and sims[i] >= SIMILITUD_HECHO else None

    indices = range(len(candidatas))
    # A live fact wins over an undone one, however close the undone one reads.
    return mejor([i for i in indices if not deshecho(candidatas[i])]) or mejor(
        [i for i in indices if deshecho(candidatas[i])]
    )


def sumar_nota(propuesta: Propuesta, nota: dict, evento: dict) -> None:
    """Adds the note; the fact takes the earliest start and the state of the latest note (an
    undated note was just read, so it counts as the latest)."""
    c = propuesta.contenido
    notas = [*c["notas"], nota]
    inicios = [i for i in (c["evento"].get("inicio"), evento.get("inicio")) if i]
    previas = [n["publicada_at"] for n in c["notas"] if n.get("publicada_at")]
    ultima = not nota["publicada_at"] or not previas or nota["publicada_at"] >= max(previas)
    propuesta.contenido = {  # a new dict: SQLAlchemy only sees reassignment of JSONB
        **c,
        "evento": {
            **c["evento"],
            "inicio": min(inicios) if inicios else None,
            "estado": nota["estado"] if ultima else c["evento"]["estado"],
            # a national fact learns its place from the first note that names one
            "municipio_ine": c["evento"].get("municipio_ine") or evento.get("municipio_ine"),
        },
        "notas": notas,
        "cobertura": len({n["fuente"] for n in notas}),  # distinct outlets
    }


async def evento_registrado(
    session: AsyncSession, institucion_id: uuid.UUID, evento: dict, ahora: datetime
) -> dict | None:
    """The institution's registered event of the same fact: same type and municipality (needed
    to match), still on or lifted in the last DIAS_HECHO days, not merged into another."""
    if evento.get("municipio_ine") is None:
        return None
    ev = await session.scalar(
        select(Evento)
        .where(
            Evento.institucion_id == institucion_id,
            Evento.tipo_evento_id == evento["tipo_evento"],
            Evento.municipio_ine == evento["municipio_ine"],
            Evento.fusionado_en_id.is_(None),
            or_(
                Evento.estado != EstadoEvento.levantado,
                Evento.fin >= ahora - timedelta(days=DIAS_HECHO),
            ),
        )
        .order_by(Evento.estado == EstadoEvento.levantado, Evento.inicio.desc().nulls_last())
        .limit(1)
    )
    if ev is None:
        return None
    caso = ev.caso_id and await session.get(Caso, ev.caso_id)
    return {
        "id": str(ev.id),
        "estado": ev.estado.value,
        "inicio": ev.inicio and ev.inicio.isoformat(),
        "caso_id": ev.caso_id and str(ev.caso_id),
        # so the inbox can say which case the fact already belongs to
        "caso_codigo": caso.codigo if caso else None,
        "caso_titulo": caso.titulo if caso else None,
    }


async def hecho_sin_lugar(
    session: AsyncSession, institucion_id: uuid.UUID, evento: dict, ahora: datetime, embedder
) -> Propuesta | None:
    """B3-49: the applied proposal of a fact with no place that is still going on. With no
    municipality `evento_registrado` cannot tell, so a strike reported on days 1, 3 and 5 left
    three events. Same rule as there (same type, still on or lifted in the last DIAS_HECHO
    days, not merged), plus the text: only the similarity says it is the same fact."""
    if evento.get("municipio_ine") is not None or embedder is None:
        return None
    eventos = list(
        await session.scalars(
            select(Evento).where(
                Evento.institucion_id == institucion_id,
                Evento.tipo_evento_id.in_(familia(evento["tipo_evento"])),
                Evento.municipio_ine.is_(None),
                Evento.fusionado_en_id.is_(None),
                Evento.fuentes.is_not(None),
                or_(
                    Evento.estado != EstadoEvento.levantado,
                    Evento.fin >= ahora - timedelta(days=DIAS_HECHO),
                ),
            )
        )
    )
    urls = list({u for e in eventos for u in e.fuentes or []})
    if not urls:
        return None
    c = Propuesta.contenido
    candidatas = list(
        await session.scalars(
            select(Propuesta)
            .where(
                Propuesta.id.in_(select(Noticia.evento_propuesta_id).where(Noticia.url.in_(urls))),
                Propuesta.agente == AGENTE,
                Propuesta.objeto_tipo == OBJETO,
                Propuesta.estado.in_((EstadoPropuesta.aprobada, EstadoPropuesta.corregida)),
                Propuesta.historica.is_(False),
                c["institucion_id"].astext == str(institucion_id),
            )
            .order_by(Propuesta.created_at)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    )
    candidatas = [p for p in candidatas if p.contenido.get("evento")]
    if not candidatas:
        return None
    sims = await _similitudes(
        embedder, evento["resumen"], [p.contenido["evento"]["resumen"] for p in candidatas]
    )
    if sims is None:
        return None
    mejor = max(range(len(sims)), key=sims.__getitem__)
    return candidatas[mejor] if sims[mejor] >= SIMILITUD_HECHO else None


async def vincular(
    session: AsyncSession,
    institucion_id: uuid.UUID,
    municipio_ine: str | None,
    organizacion: str | None,
    resumen: str,
    embedder,
) -> dict | None:
    """The institution's open case most like the fact (spec meta 5), never another's (rule 8)."""
    if embedder is None:
        return None  # shortcut: no text similarity, no suggestion; the analyst picks the case
    abiertos = (Caso.institucion_propietaria_id == institucion_id, Caso.estado != "cerrado")
    motivos: dict[uuid.UUID, set[str]] = {}
    casos: dict[uuid.UUID, Caso] = {}
    if municipio_ine:
        for caso in await session.scalars(
            select(Caso).where(*abiertos, Caso.municipio_ine == municipio_ine)
        ):
            casos[caso.id] = caso
            motivos.setdefault(caso.id, set()).add("municipio")
    org = normalizar(organizacion or "")
    if org:
        filas = await session.execute(
            select(Caso, Organizacion.nombre_normalizado, Organizacion.sigla)
            .join(CasoActor, CasoActor.caso_id == Caso.id)
            .join(Organizacion, Organizacion.id == CasoActor.organizacion_id)
            .where(*abiertos)
        )
        for caso, nombre, sigla in filas:
            sigla = normalizar(sigla or "").strip()
            if normalizar(nombre).strip() in org or (
                len(sigla) >= 2 and re.search(rf"\b{re.escape(sigla)}\b", org)
            ):
                casos[caso.id] = caso
                motivos.setdefault(caso.id, set()).add("organización")
    if not casos:
        return None
    demandas: dict[uuid.UUID, list[str]] = {}
    for caso_id, texto in await session.execute(
        select(Demanda.caso_id, Demanda.texto)
        .where(Demanda.caso_id.in_(casos))
        .order_by(Demanda.numero)
    ):
        demandas.setdefault(caso_id, []).append(texto)
    lista = list(casos.values())
    textos = ["\n".join([c.titulo, c.descripcion or "", *demandas.get(c.id, [])]) for c in lista]
    sims = await _similitudes(embedder, resumen, textos)
    if sims is None:
        return None
    mejor = max(range(len(sims)), key=sims.__getitem__)
    if sims[mejor] < SIMILITUD_CASO:
        return None
    caso = lista[mejor]
    frases = {"municipio": "mismo municipio", "organización": "misma organización"}
    por = " y ".join(frases[m] for m in sorted(motivos[caso.id])).capitalize()
    return {
        "id": str(caso.id),
        "codigo": caso.codigo,
        "titulo": caso.titulo,
        "motivo": f"{por}; similitud de texto {sims[mejor]:.2f}",
    }


async def texto_alerta(session: AsyncSession, propuesta: Propuesta) -> str:
    """ "N medios reportan <tipo> en <municipio>" (spec meta 8)."""
    c = propuesta.contenido
    tipo = await session.get(TipoEvento, c["evento"]["tipo_evento"])
    mun = c["evento"]["municipio_ine"] and await session.get(
        Municipio, c["evento"]["municipio_ine"]
    )
    n = c["cobertura"]
    medios_ = "1 medio reporta" if n == 1 else f"{n} medios reportan"
    lugar = f"en {mun.nombre}" if mun else "en un lugar sin identificar"
    return f"{medios_} {(tipo.nombre if tipo else c['evento']['tipo_evento']).lower()} {lugar}"


async def alertar(session: AsyncSession, propuesta: Propuesta, institucion_id: uuid.UUID) -> None:
    """One alert per fact, to the institution's analysts, when 2+ outlets report it or it is a
    clash (spec meta 8). Never copied to the WhatsApp group (services/reporte_grupo)."""
    c = propuesta.contenido
    if c["cobertura"] < 2 and c["evento"]["tipo_evento"] != "enfrentamiento":
        return
    existe = await session.scalar(
        select(Alerta.id).where(
            Alerta.objeto_id == propuesta.id, Alerta.tipo == TipoAlerta.evento_medios
        )
    )
    if existe:
        return
    analistas = await session.scalars(
        select(Usuario).where(
            Usuario.activo, Usuario.rol == Rol.analista, Usuario.institucion_id == institucion_id
        )
    )
    destinatarios = [
        {"usuario_id": str(u.id), "email": u.email, "nombre": u.nombre} for u in analistas
    ]
    if destinatarios:
        session.add(
            Alerta(
                tipo=TipoAlerta.evento_medios,
                nivel=NivelAlerta.advertencia,
                objeto_tipo="propuesta",
                objeto_id=propuesta.id,
                destinatarios=destinatarios,
            )
        )


class AplicarError(Exception):
    def __init__(self, detail: str, status: int = 422):
        super().__init__(detail)
        self.detail, self.status = detail, status


async def _organizacion_id(session: AsyncSession, nombre: str | None) -> uuid.UUID | None:
    """An existing organization by exact accent-free name or sigla; never created here."""
    clave = normalizar(nombre or "").strip()
    if not clave:
        return None
    return await session.scalar(
        select(Organizacion.id)
        .where(
            or_(
                sin_tildes(func.trim(Organizacion.nombre_normalizado)) == clave,
                sin_tildes(func.trim(Organizacion.sigla)) == clave,
            )
        )
        .order_by(Organizacion.id)
        .limit(1)
    )


async def _crear_caso(
    session: AsyncSession, usuario: Usuario, datos: dict, titulo: str, organizacion: str | None
) -> Caso:
    ine = datos.get("municipio_ine")
    if not ine:
        raise AplicarError("Indique el municipio para crear el caso.")
    if await session.get(Municipio, ine) is None:
        raise AplicarError("Municipio no encontrado en el catálogo INE.")
    inicio = date.fromisoformat(datos["inicio"]) if datos.get("inicio") else hoy_la_paz()
    numero = await session.scalar(select(CASO_CODIGO_SEQ.next_value()))
    caso = Caso(
        id=uuid.uuid4(),
        codigo=f"SIGC-{inicio.year}-{numero:05d}",
        tipo_origen=TipoOrigen.conflicto,
        titulo=titulo.strip()[:300],
        estado="conflicto",
        municipio_ine=ine,
        alcance=Alcance.municipal,
        fecha_inicio=inicio,
        institucion_propietaria_id=usuario.institucion_id,
        origen=Origen.ia,
        calidad=Calidad.validado,
    )
    session.add(caso)
    await session.flush()
    if org_id := await _organizacion_id(session, organizacion):
        session.add(CasoActor(caso_id=caso.id, organizacion_id=org_id, rol=RolActor.demandante))
    return caso


_NO_EVENTO = ("caso_id", "crear_caso", "hecho_distinto")


async def _sobreviviente(session: AsyncSession, evento_id: uuid.UUID) -> uuid.UUID:
    """The event that absorbed `evento_id` through its merges (itself if never merged)."""
    vistos: set[uuid.UUID] = set()
    actual = evento_id
    while (siguiente := await session.scalar(
        select(Evento.fusionado_en_id).where(Evento.id == actual)
    )) and actual not in vistos:  # fmt: skip
        vistos.add(actual)
        actual = siguiente
    return actual


async def _mismo_evento(
    session: AsyncSession, evento_id: str, institucion: uuid.UUID, datos: dict
) -> Evento | None:
    """The registered event, if it is still the same fact (a corrected type or place is not);
    a merged one stands for the event that absorbed it."""
    actual = await _sobreviviente(session, uuid.UUID(evento_id))
    return await session.scalar(
        select(Evento)
        .where(
            Evento.id == actual,
            Evento.institucion_id == institucion,
            Evento.fusionado_en_id.is_(None),
            Evento.tipo_evento_id == datos["tipo_evento"],
            Evento.municipio_ine == datos.get("municipio_ine"),
        )
        .with_for_update()
    )


def _publicada(notas: list[dict]) -> datetime | None:
    """When the newest of these notes was published (None: none carries a date)."""
    fechas = [datetime.fromisoformat(n["publicada_at"]) for n in notas if n.get("publicada_at")]
    return max(fechas) if fechas else None


def _vieja(estado: str, publicada: datetime | None) -> bool:
    """Old news (B3-36, the cap of `bloqueos.estado_por_frescura`): on the system's word alone
    it neither opens a live blockade nor brings one (back) to life."""
    return bloqueos.estado_por_frescura(estado, publicada, ahora()) is None


def _motivo_vieja(publicada: datetime) -> str:
    return (
        f"{MOTIVO_VIEJA}{publicada.astimezone(LA_PAZ):%d/%m/%Y}: revise si sigue antes de "
        "registrarlo."
    )


def _daria_vida(ev: Evento, estado: str, publicada: datetime | None) -> bool:
    """Would this note turn an announced blockade on, or reopen a lifted one?"""
    if estado not in ("activo", "intermitente"):
        return False
    if ev.estado == EstadoEvento.anunciado:
        return True
    # Only a blockade reopens (`bloqueos.reabrir`). An undated note cannot show it is news
    # from after the lift.
    return (
        ev.estado == EstadoEvento.levantado
        and ev.tipo_evento_id == bloqueos.TIPO
        and publicada is not None
        and (ev.fin is None or publicada > ev.fin)
    )


def _aviso_no_aplicada(ev: Evento, publicada: datetime) -> dict:
    """The mark Prensa shows on the fact's card: old news said the blockade was on (again) and
    the system, rightly, did nothing; a person should know."""
    que = "el bloqueo" if ev.tipo_evento_id == bloqueos.TIPO else "el hecho"
    fecha = f"{publicada.astimezone(LA_PAZ):%d/%m/%Y}"
    if ev.estado == EstadoEvento.levantado:
        texto = (
            f"Una nota del {fecha} dice que {que} se reanudó; no se reabrió porque la nota es "
            "antigua. Si sigue, reábralo desde «Editar bloqueo»."
        )
    else:
        texto = (
            f"Una nota del {fecha} dice que {que} ya empezó; sigue como anunciado porque la "
            "nota es antigua. Si empezó, cámbielo desde «Editar bloqueo»."
        )
    return {"at": ahora().isoformat(), "texto": texto}


async def _actualizar(
    session: AsyncSession, ev: Evento, estado: str, urls: list[str],
    publicada: datetime | None, *, sistema: bool,
) -> bool:  # fmt: skip
    """News of a registered fact: its sources grow and its state moves forward (lifted, or
    announced -> on). No case effects: the fact was already counted (no second escalation).

    B3-28 (Álvaro, 11/11/2026): a lifted blockade the press reports on again is the same
    blockade, reopened with its notice; `publicada` keeps a note older than the lift from doing
    it. True when it was reopened.

    `sistema`: nobody is looking. Old news then changes no state (B3-36), and the event keeps
    the calidad it had, or `original` when reopened (rule 7): `editar_evento` validates, which
    is right only for a person."""
    reabierto, calidad = False, ev.calidad
    vida = _daria_vida(ev, estado, publicada) and not (sistema and _vieja(estado, publicada))
    cambios: dict = {"fuentes": list(dict.fromkeys([*(ev.fuentes or []), *urls]))}
    if estado == EstadoEvento.levantado and ev.estado != EstadoEvento.levantado:
        cambios["estado"] = EstadoEvento.levantado
    elif vida and ev.estado == EstadoEvento.anunciado:
        cambios["estado"] = EstadoEvento(estado)
    elif vida:
        reabierto = await bloqueos.reabrir(
            session, ev, fuente=urls[-1] if urls else None, estado=EstadoEvento(estado),
            desde=publicada,
        )  # fmt: skip
    await editar_evento(session, ev, cambios)
    if sistema:
        ev.calidad = Calidad.original if reabierto else calidad
    return reabierto


async def sumar_a_evento(session: AsyncSession, p: Propuesta, nota: dict) -> None:
    """A note about a fact the system already applied: the event `p` created or updated (the
    survivor if merged since) gains its source and state (decision 4). No event: nothing.

    A system write: the event keeps its calidad (rule 7), and the rows join `p`'s MARCA list,
    so reverting `p` still undoes the event."""
    from app.services import reversion  # noqa: PLC0415  (cycle via propuestas)

    fila = next(
        (f for f in await reversion.filas_de(session, p) or [] if f.objeto_tipo == "evento"), None
    )
    if fila is not None:
        ev_id = uuid.UUID(fila.objeto_id)
    else:  # approved by a person (B3-49): no MARCA row, the event cites the fact's notes
        ev_id = await session.scalar(
            select(Evento.id)
            .where(
                Evento.institucion_id == uuid.UUID(p.contenido["institucion_id"]),
                Evento.fuentes.op("?|")(
                    array([n["url"] for n in p.contenido["notas"]], type_=Text)
                ),
            )
            .order_by(Evento.created_at)
            .limit(1)
        )
        if ev_id is None:
            return
    ev = await session.get(Evento, await _sobreviviente(session, ev_id), with_for_update=True)
    if ev is None:
        return
    filas: list[Auditoria] = []
    token = audit_rows_var.set(filas)
    try:
        publicada = _publicada([nota])
        if _daria_vida(ev, nota["estado"], publicada) and _vieja(nota["estado"], publicada):
            # nothing will change (B3-36); a person gets to know on the fact's card
            p.contenido = {**p.contenido, "aviso": _aviso_no_aplicada(ev, publicada)}
        await _actualizar(session, ev, nota["estado"], [nota["url"]], publicada, sistema=True)
        await session.flush()
    finally:
        audit_rows_var.reset(token)
    marca = await session.scalar(
        select(Auditoria).where(
            Auditoria.objeto_tipo == "propuesta",
            Auditoria.objeto_id == str(p.id),
            Auditoria.accion == reversion.MARCA,
        )
    )
    if marca is None:  # a person's approval: nothing to revert through the proposal
        return
    marca.despues = {
        **marca.despues, "auditoria": [*marca.despues["auditoria"], *(str(f.id) for f in filas)]
    }  # fmt: skip


async def aplicar(
    session: AsyncSession, p: Propuesta, usuario: Usuario, correccion: dict | None
) -> None:
    """Approval: the event goes through the same path as one typed by hand (seguimiento.
    registrar_evento: road location, merge proposal, notice, escalation), then it is marked as
    the agent's (`origen` ia) and validated by the approving analyst."""
    c, corr = p.contenido, correccion or {}
    ev = c["evento"]
    if ev is None and not (
        corr.get("tipo_evento")
        and corr.get("estado")
        and (corr.get("municipio_ine") or corr.get("caso_id"))
    ):
        raise AplicarError(
            "El agente no pudo leer el hecho: rechace la propuesta o corríjala indicando "
            "tipo, estado y municipio o caso."
        )
    datos = {
        **(ev or {}),
        **{k: v for k, v in corr.items() if v is not None and k not in _NO_EVENTO},
    }
    await validar_catalogo(session, "tipo de evento", TipoEvento.codigo, datos["tipo_evento"])
    # B3-46 (Álvaro, 11/11/2026): another ministry's fact reaches the map as a loose event; it
    # never hangs from a case nor escalates, whoever approves it.
    from app.services.aprobacion_automatica import SISTEMA_EMAIL  # noqa: PLC0415  (cycle)

    es_sistema = getattr(usuario, "email", None) == SISTEMA_EMAIL
    if es_sistema and c.get("tras_deshacer"):
        # B3-45: what a person undid is never applied again by the system; a person decides.
        raise AplicarError(c["tras_deshacer"]["motivo"])
    publicada = _publicada(c["notas"])
    fuera = bool(c.get("fuera_competencia"))
    if fuera and (corr.get("crear_caso") or corr.get("caso_id")):
        raise AplicarError(
            "Es un hecho de otro ministerio: queda como hecho suelto en el mapa y no se "
            "vincula a ningún caso."
        )
    urls = [n["url"] for n in c["notas"]]
    institucion = uuid.UUID(c["institucion_id"])
    # Live, as the inbox shows it: the stored link may be stale or missing (typed by hand later).
    registrado = await evento_registrado(session, institucion, datos, ahora())
    if registrado and not corr.get("hecho_distinto"):
        if ev_reg := await _mismo_evento(session, registrado["id"], institucion, datos):
            if corr.get("crear_caso") or "caso_id" in corr:
                raise AplicarError(
                    "Este hecho ya está registrado: marque «Es un hecho distinto» para "
                    "vincularlo a otro caso o crear uno."
                )
            if (
                es_sistema
                and _daria_vida(ev_reg, datos["estado"], publicada)
                and _vieja(datos["estado"], publicada)
            ):  # B3-36 on a registered blockade: old news does not turn it on or reopen it
                raise AplicarError(_motivo_vieja(publicada))
            await _actualizar(session, ev_reg, datos["estado"], urls, publicada, sistema=es_sistema)
            return
    if corr.get("crear_caso"):
        caso = await _crear_caso(
            session, usuario, datos,
            (ev or {}).get("resumen") or c["notas"][0]["titulo"], datos.get("organizacion"),
        )  # fmt: skip
    else:
        pedido = corr["caso_id"] if "caso_id" in corr else (c.get("caso_sugerido") or {}).get("id")
        pedido = None if fuera else pedido  # a suggestion stored before B3-46 is ignored
        caso = pedido and await session.scalar(
            select(Caso)
            .where(Caso.id == pedido, Caso.institucion_propietaria_id == institucion)
            .with_for_update()
        )
        if pedido and "caso_id" in corr and caso is None:
            raise AplicarError("El caso no existe o no es de su institución.")
        if caso and caso.estado == "cerrado":
            if "caso_id" in corr:
                raise AplicarError("El caso está cerrado.")
            caso = None  # the suggestion went stale: the event stays loose
    # B3-36: the system does not open a live blockade today from old news (same cap as CÓDICE).
    # It waits for a person, who can still approve it knowing how old the note is.
    if es_sistema and _vieja(datos["estado"], publicada):
        raise AplicarError(_motivo_vieja(publicada))
    inicio = datos.get("inicio")
    try:
        datos_evento = EventoIn(
            tipo_evento=datos["tipo_evento"], estado=datos["estado"],
            municipio_ine=datos.get("municipio_ine"),
            personas_estimadas=datos.get("personas_estimadas"),
            # EventoIn.fuente holds 500 chars: the first URL that fits (all go in `fuentes`)
            fuente=next((u for u in urls if len(u) <= 500), None),
            inicio=inicio and datetime.combine(date.fromisoformat(inicio), time(), LA_PAZ),
        )  # fmt: skip
    except ValidationError as e:
        raise AplicarError("Datos del evento no válidos.") from e
    await registrar_evento(
        session, usuario, caso or None, datos_evento, origen=Origen.ia, fuentes=urls
    )
    if corr.get("crear_caso"):
        await recalcular_riesgo(session, caso)
        riesgo_cola.marcar(session, caso.id)
    await session.flush()


async def contexto(session: AsyncSession, p: Propuesta) -> dict:
    """What the inbox shows beside the proposal: notes, suggested case and the place's name."""
    c = p.contenido
    ine = (c["evento"] or {}).get("municipio_ine")
    mun = ine and await session.get(Municipio, ine)
    sug = c.get("caso_sugerido")
    ev = c["evento"]
    ids = {}
    for n in c["notas"]:
        try:
            ids[n.get("noticia_id")] = uuid.UUID(str(n.get("noticia_id")))
        except ValueError:
            continue
    imagenes = {}
    if ids:
        filas = await session.execute(
            select(Noticia.id, Noticia.imagen_url).where(Noticia.id.in_(set(ids.values())))
        )
        imagenes = {str(i): url for i, url in filas}
    return {
        "notas": [
            {**n, "imagen": imagenes.get(str(n.get("noticia_id")))}
            for n in sorted(c["notas"], key=lambda n: n.get("publicada_at") or "", reverse=True)
        ],  # newest first
        "evento_existente": ev
        and await evento_registrado(session, uuid.UUID(c["institucion_id"]), ev, ahora()),
        # B3-46: another ministry's fact has no case, whatever an old proposal stored
        "caso_sugerido": None
        if not sug or c.get("fuera_competencia")
        else {k: sug[k] for k in ("id", "codigo", "titulo", "motivo")},
        "municipio": mun.nombre if mun else None,
    }


_SIN_DIRECCION = ("name or service not known", "no address associated", "name resolution")
_CODIGO = re.compile(r"'(\d{3}) ")


def motivo_llano(error: str | None) -> str | None:
    """B3-53: the reader's exception (`ultimo_error`, "Clase: detalle") as a person would say
    it. The raw text stays in `ultimo_error` for whoever has to fix it."""
    if not error:
        return None
    clase, _, detalle = error.partition(": ")
    bajo = detalle.lower()
    if clase == "HTTPStatusError" and (m := _CODIGO.search(detalle)):
        codigo = int(m[1])
        if codigo in (401, 403):
            return f"el sitio rechazó la lectura (código {codigo})"
        if codigo in (404, 410):
            return f"la dirección ya no existe (código {codigo})"
        if codigo == 429:
            return "el sitio pidió bajar el ritmo de lectura (código 429)"
        if codigo >= 500:
            return f"el sitio respondió con un error propio (código {codigo})"
        return f"el sitio respondió con el código {codigo}"
    if "certificate" in bajo or "ssl" in clase.lower():
        return "el certificado de seguridad del sitio no es válido"
    if clase.startswith("Connect"):
        if any(t in bajo for t in _SIN_DIRECCION):
            return "no se encontró la dirección del sitio"
        return "no se pudo conectar con el sitio"
    if "Timeout" in clase:
        return "el sitio tardó demasiado en responder"
    if clase in ("ValueError", "JSONDecodeError", "XMLSyntaxError"):
        return "el sitio respondió, pero no con el contenido esperado"
    return "error inesperado al leer el sitio"


ALERTA_FUENTES = uuid.uuid5(uuid.NAMESPACE_URL, "sigc:integracion:medios")


async def avisar_fuentes(session: AsyncSession, fallos: int) -> None:
    """B3-47: one in-app alert for the ministry's admins while any source has failed `fallos`
    reads in a row (the reader's back-off threshold). It is raised (or shown as new again) only
    when a source joins the list, and withdrawn when none is left; no e-mail, no WhatsApp."""
    from app.services.carga_simat import institucion_simat  # noqa: PLC0415

    caidas = list(
        await session.scalars(
            select(FuenteMedio)
            .where(FuenteMedio.activa, FuenteMedio.fallos_seguidos >= fallos)
            .order_by(FuenteMedio.nombre)
        )
    )
    previa = await session.scalar(
        select(Alerta)
        .where(Alerta.objeto_id == ALERTA_FUENTES, Alerta.tipo == TipoAlerta.integracion_caida)
        .with_for_update()
    )
    if not caidas:
        if previa is not None:
            await session.delete(previa)
        return
    nombres = [f.nombre for f in caidas]
    antes = previa.destinatarios[0].get("fuentes", []) if previa and previa.destinatarios else []
    if nombres == antes:
        return
    detalle = "No se pudo leer: " + "; ".join(
        f"{f.nombre} ({motivo_llano(f.ultimo_error)})" for f in caidas
    )
    admins = await session.scalars(
        select(Usuario).where(
            Usuario.activo,
            Usuario.rol == Rol.admin,
            Usuario.institucion_id == await institucion_simat(session),
        )
    )
    destinatarios = [
        {
            "usuario_id": str(u.id), "email": u.email, "nombre": u.nombre,
            "integracion": "medios", "detalle": detalle[:500], "fuentes": nombres,
        }
        for u in admins
    ]  # fmt: skip
    if not destinatarios:
        return  # nobody to tell: nothing is raised, and an old alert is not re-dated every run
    if previa is None:
        # ON CONFLICT: two overlapping reads must not lose the run to an IntegrityError
        nueva = await session.scalar(
            pg_insert(Alerta)
            .values(
                tipo=TipoAlerta.integracion_caida,
                nivel=NivelAlerta.advertencia,
                objeto_tipo="integracion",
                objeto_id=ALERTA_FUENTES,
                destinatarios=destinatarios,
            )
            .on_conflict_do_nothing(index_elements=["objeto_id", "tipo"])
            .returning(Alerta.id)
        )
        if nueva is not None:  # a Core INSERT skips the ORM audit hook (rule 5)
            audit_bulk(session, "alerta", {"agente": "medios", "fuentes": nombres})
        return
    previa.destinatarios = destinatarios
    if set(nombres) - set(antes):  # another source fell: it is new and unread for everyone
        previa.created_at, previa.leida_at, previa.leida_por = ahora(), None, []


async def estado_fuentes(session: AsyncSession, ahora: datetime) -> dict:
    """Source health for the Calidad screen; "today" is the La Paz calendar day. Every count
    covers active sources only (a switched-off one is not "healthy" nor "broken")."""
    from app.services import gasto_ia  # noqa: PLC0415

    inicio_hoy = datetime.combine(ahora.astimezone(LA_PAZ).date(), time(), LA_PAZ)
    ultima = (
        select(Noticia.fuente_id, func.max(Noticia.created_at).label("ultima"))
        .where(Noticia.estado != EstadoNoticia.error_extraccion)  # a page we could not read
        .group_by(Noticia.fuente_id)
        .subquery()
    )
    filas = (
        await session.execute(
            select(FuenteMedio, ultima.c.ultima)
            .outerjoin(ultima, ultima.c.fuente_id == FuenteMedio.id)
            .where(FuenteMedio.activa)
            .order_by(FuenteMedio.nombre)
        )
    ).all()
    hace_24h = ahora - timedelta(hours=24)

    async def notas(*cond):
        return await session.scalar(
            select(func.count())
            .select_from(Noticia)
            .join(FuenteMedio, FuenteMedio.id == Noticia.fuente_id)
            .where(FuenteMedio.activa, Noticia.created_at >= inicio_hoy, *cond)
        )

    return {
        "activas": len(filas),
        "con_error": sum(f.ultimo_error is not None for f, _ in filas),
        # B3-53: a failing source is counted once, as failing
        "sin_notas_24h": sum(
            f.ultimo_error is None and (u is None or u < hace_24h) for f, u in filas
        ),
        # B3-54: what waits for the detector, what expired unread today, and why it may wait
        "en_espera": await session.scalar(
            select(func.count()).select_from(Noticia).where(Noticia.estado == EstadoNoticia.nueva)
        ),
        "vencidas_hoy": await notas(Noticia.estado == EstadoNoticia.vencida),
        "sin_presupuesto": not await gasto_ia.presupuesto_disponible(session),
        "notas_hoy": await notas(),
        "detectadas_hoy": await notas(Noticia.estado == EstadoNoticia.detectada),
        "otro_ministerio_hoy": await notas(Noticia.estado == EstadoNoticia.otro_ministerio),
        "fuentes_con_problema": [
            {
                "id": str(f.id), "nombre": f.nombre, "ultimo_error": f.ultimo_error,
                "ultima_lectura": f.ultima_lectura and f.ultima_lectura.isoformat(),
                "motivo": "error" if f.ultimo_error is not None else "sin_notas",
                "motivo_llano": motivo_llano(f.ultimo_error),
                "error_desde": f.error_desde and f.error_desde.isoformat(),
                "fallos_seguidos": f.fallos_seguidos,
                "reintentar_at": f.reintentar_at and f.reintentar_at.isoformat(),
            }
            for f, u in filas
            if f.ultimo_error is not None or u is None or u < hace_24h
        ],
    }  # fmt: skip


DIAS_CUERPO = 30


LOTE_LIMPIEZA = 1000


async def limpiar(session: AsyncSession, ahora: datetime) -> int:
    """Drops the article text of notes the filter discarded long ago (they were never read by
    the model), in batches. Core update, so one summary row per batch lists the ids (rule 5)."""
    total = 0
    while True:
        lote = (
            select(Noticia.id)
            .where(
                Noticia.estado == EstadoNoticia.descartada_filtro,
                Noticia.cuerpo.is_not(None),
                Noticia.created_at < ahora - timedelta(days=DIAS_CUERPO),
            )
            .limit(LOTE_LIMPIEZA)
        )
        ids = list(
            await session.scalars(
                update(Noticia)
                .where(Noticia.id.in_(lote.scalar_subquery()))
                .values(cuerpo=None)
                .returning(Noticia.id)
            )
        )
        if not ids:
            return total
        audit_bulk(
            session, "noticia", {"cuerpo": None, "ids": [str(i) for i in ids]}, accion="limpiar"
        )
        total += len(ids)


_ESTADOS_DETECCION = {
    "por_revisar": (EstadoPropuesta.pendiente, EstadoPropuesta.requiere_revision),
    "aprobada": (EstadoPropuesta.aprobada, EstadoPropuesta.corregida),
    "rechazada": (EstadoPropuesta.rechazada,),
}


async def listar_detecciones(
    session: AsyncSession,
    institucion_id: uuid.UUID,
    estado: str,
    competencia: str,
    dias: int,
    limit: int,
    offset: int,
) -> dict:
    """The Prensa inbox: the institution's media proposals with notes, images and the registered
    blockade (if any) that cites one of their URLs."""
    c = Propuesta.contenido
    fuera = func.coalesce(c["fuera_competencia"].astext, "false") == "true"
    cond = [
        Propuesta.agente == AGENTE,
        Propuesta.objeto_tipo == OBJETO,
        c["institucion_id"].astext == str(institucion_id),
        Propuesta.created_at >= ahora() - timedelta(days=dias),
    ]
    from app.services import sala  # noqa: PLC0415  (sala reads this module)

    no_verificadas, _ = await sala._no_verificadas(session, institucion_id, ahora())
    if estado == "por_revisar":  # spec decision 4: applied by the system, still unconfirmed
        por_estado = Propuesta.estado.in_(_ESTADOS_DETECCION[estado])
        # ...and, for a day, a fact with a mark a person should read (old news of a resumption)
        con_aviso = c["aviso"]["at"].astext >= (ahora() - AVISO_VISIBLE).isoformat()
        cond.append(or_(por_estado, Propuesta.id.in_(no_verificadas), con_aviso))
    elif estado in _ESTADOS_DETECCION:
        cond.append(Propuesta.estado.in_(_ESTADOS_DETECCION[estado]))
    if competencia != "todas":
        cond.append(fuera if competencia == "otro" else ~fuera)
    total = await session.scalar(select(func.count()).select_from(Propuesta).where(*cond))
    props = list(
        await session.scalars(
            select(Propuesta)
            .where(*cond)
            .order_by(Propuesta.created_at.desc(), Propuesta.id)
            .limit(limit)
            .offset(offset)
        )
    )
    notas_ids = {
        uuid.UUID(n["noticia_id"])
        for p in props
        for n in p.contenido["notas"]
        if n.get("noticia_id")
    }
    filas_img = await session.execute(
        select(Noticia.id, Noticia.imagen_url).where(Noticia.id.in_(notas_ids))
    )
    imagenes = dict(filas_img.tuples().all())
    urls = list({n["url"] for p in props for n in p.contenido["notas"]})
    filas_ev = (
        await session.execute(
            select(Evento, func.ST_X(Evento.geom), func.ST_Y(Evento.geom))
            .where(
                Evento.institucion_id == institucion_id,
                Evento.fusionado_en_id.is_(None),
                Evento.fuentes.op("?|")(array(urls, type_=Text)),
            )
            .order_by(Evento.inicio.desc().nulls_last(), Evento.created_at.desc())
        )
    ).all() if urls else []  # fmt: skip
    eventos = [e for e, _, _ in filas_ev]
    xy = {e.id: (x, y) for e, x, y in filas_ev}
    casos = {
        k.id: k
        for k in await session.scalars(
            select(Caso).where(Caso.id.in_({e.caso_id for e in eventos if e.caso_id}))
        )
    }
    tipos = {t.codigo: t.nombre for t in await session.scalars(select(TipoEvento))}
    ministerios = {m.codigo: m.nombre for m in await session.scalars(select(Ministerio))}
    revisores = dict(
        (
            await session.execute(
                select(Usuario.id, Usuario.nombre).where(
                    Usuario.id.in_({p.revisor_id for p in props if deshecho(p)})
                )
            )
        ).all()
    )
    # The analyst's correction wins over what the detector read (the applied values)
    leidos = {
        p.id: {**(p.contenido["evento"] or {}), **{
            k: v for k, v in (p.correccion or {}).items()
            if v is not None and k in ("tipo_evento", "estado", "inicio", "municipio_ine")
        }} if p.contenido["evento"] else None
        for p in props
    }  # fmt: skip
    ines = {ev["municipio_ine"] for ev in leidos.values() if ev} - {None}
    municipios = {
        m.codigo_ine: m.nombre
        for m in await session.scalars(select(Municipio).where(Municipio.codigo_ine.in_(ines)))
    }
    hoy = hoy_la_paz()
    items = []
    for p in props:
        ct, ev = p.contenido, leidos[p.id]
        notas = sorted(ct["notas"], key=lambda n: n.get("publicada_at") or "", reverse=True)
        mias = {n["url"] for n in notas}
        reg = next((e for e in eventos if mias & set(e.fuentes or [])), None)
        caso = reg and reg.caso_id and casos.get(reg.caso_id)
        items.append({
            "id": str(p.id), "estado": p.estado.value, "creada_at": p.created_at.isoformat(),
            "revisado_at": p.revisado_at and p.revisado_at.isoformat(),
            "aplicada_por_sistema": p.estado == EstadoPropuesta.aprobada
            and p.aprobada_por_sistema,
            "sin_verificar": sala._sin_verificar(p, no_verificadas),
            "fuera_competencia": bool(ct.get("fuera_competencia")),
            "ministerio": ct.get("ministerio") and {
                "codigo": ct["ministerio"], "nombre": ministerios.get(ct["ministerio"]),
            },
            "evento": ev and {
                "tipo_evento": ev["tipo_evento"], "tipo_nombre": tipos.get(ev["tipo_evento"]),
                "estado": ev.get("estado"), "inicio": ev.get("inicio") and ev["inicio"][:10],
                "municipio_ine": ev.get("municipio_ine"),
                "municipio": municipios.get(ev.get("municipio_ine")),
                "lugar_texto": ev.get("lugar_texto"), "organizacion": ev.get("organizacion"),
                "resumen": ev.get("resumen"),
            },
            "cita": next((n["cita"] for n in notas if n.get("cita")), None),
            "notas": [
                {
                    "noticia_id": n.get("noticia_id"), "medio": n.get("fuente"),
                    "titulo": n.get("titulo"), "url": n.get("url"),
                    "publicada_at": n.get("publicada_at"),
                    "imagen": imagenes.get(uuid.UUID(n["noticia_id"])) if n.get("noticia_id")
                    else None,
                }
                for n in notas
            ],
            # B3-46: another ministry's fact has no case, whatever an old proposal stored
            "caso_sugerido": None if not ct.get("caso_sugerido") or ct.get("fuera_competencia")
            else {k: ct["caso_sugerido"][k] for k in ("id", "codigo", "titulo", "motivo")},
            "aviso": (ct.get("aviso") or {}).get("texto"),
            # why the system left it for a person (e.g. B3-36: the note is old)
            "espera": ct.get("fallo_aplicar_motivo")
            if p.estado == EstadoPropuesta.requiere_revision
            and isinstance(ct.get("fallo_aplicar_motivo"), str)
            and " " in ct["fallo_aplicar_motivo"] else None,
            # B3-45: who undid it and when; its later notes pile up here, never applied
            "deshecho": {
                "por": revisores.get(p.revisor_id), "motivo": p.motivo,
                "at": p.revisado_at and p.revisado_at.isoformat(),
                "notas_despues": sum(bool(n.get("absorbida")) for n in notas),
            } if deshecho(p) else None,
            "bloqueo": reg and {
                "id": str(reg.id), "estado": reg.estado.value,
                "dias": bloqueos.texto_dias(reg, hoy),
                # B3-29: the same place text as every other screen (the municipality when
                # the blockade has no route)
                "ubicacion_texto": await bloqueos.lugar(session, reg),
                "lon": xy[reg.id][0], "lat": xy[reg.id][1],
                "caso": caso and {"id": str(caso.id), "codigo": caso.codigo, "titulo": caso.titulo},
            },
        })  # fmt: skip
        items[-1]["imagen"] = next((n["imagen"] for n in items[-1]["notas"] if n["imagen"]), None)
    return {"total": total, "items": items}


async def listar_noticias(
    session: AsyncSession,
    q: str | None,
    estado: EstadoNoticia | None,
    dias: int,
    limit: int,
    offset: int,
) -> dict:
    fecha = func.coalesce(Noticia.publicada_at, Noticia.created_at)
    cond = [fecha >= ahora() - timedelta(days=dias)]
    if q:
        cond.append(Noticia.titulo.ilike(f"%{q}%"))
    if estado:
        cond.append(Noticia.estado == estado)
    total = await session.scalar(select(func.count()).select_from(Noticia).where(*cond))
    filas = (
        await session.execute(
            select(Noticia, FuenteMedio.nombre, Ministerio.nombre)
            .join(FuenteMedio, FuenteMedio.id == Noticia.fuente_id)
            .outerjoin(Ministerio, Ministerio.codigo == Noticia.ministerio_competente)
            .where(*cond)
            .order_by(fecha.desc(), Noticia.id)
            .limit(limit)
            .offset(offset)
        )
    ).all()
    return {
        "total": total,
        "items": [
            {
                "id": str(n.id), "medio": medio, "titulo": n.titulo, "url": n.url,
                "publicada_at": n.publicada_at and n.publicada_at.isoformat(),
                "estado": n.estado.value, "imagen": n.imagen_url,
                "propuesta_id": n.evento_propuesta_id and str(n.evento_propuesta_id),
                "ministerio": n.ministerio_competente and {
                    "codigo": n.ministerio_competente, "nombre": min_nombre,
                },
            }
            for n, medio, min_nombre in filas
        ],
    }  # fmt: skip


async def reprocesar_noticia(session: AsyncSession, noticia_id: uuid.UUID, client=None) -> bool:
    """Puts a closed note back in the detector's queue, as if just read (B3-48: its age no
    longer parks it); False when it does not exist. With a `client`, a note stored without its
    text is downloaded again first. Raises AplicarError: 409 when it already has a proposal,
    502 when that download fails."""
    from app.integrations.medios import ingestar  # noqa: PLC0415

    n = await session.get(Noticia, noticia_id)
    if n is None:
        return False
    if n.estado == EstadoNoticia.detectada:
        raise AplicarError("La nota ya tiene una propuesta; revísela en Prensa.", 409)
    if n.estado in ingestar.REABRIBLES:
        if client is not None and not n.cuerpo:
            try:
                await ingestar.completar(client, await session.get(FuenteMedio, n.fuente_id), n)
            except Exception as e:  # noqa: BLE001
                llano = motivo_llano(f"{type(e).__name__}: {e}")
                raise AplicarError(f"No se pudo volver a descargar la nota: {llano}.", 502) from e
        ingestar.reabrir(n)
        audit_bulk(session, "noticia", {"id": str(n.id), "estado": "nueva"}, "reprocesar")
    await session.commit()
    return True
