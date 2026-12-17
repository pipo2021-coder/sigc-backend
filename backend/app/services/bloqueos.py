"""Road blockades: events that may live without a case, located on the national road network
(the point comes from a person, SIGC only snaps it: rule 2), day count, impact and merge."""

import uuid
from datetime import date, datetime, timedelta
from types import SimpleNamespace

from geoalchemy2 import WKTElement
from geoalchemy2.types import Geography
from sqlalchemy import Select, and_, cast, false, func, or_, select, text
from sqlalchemy.dialects.postgresql import ARRAY, array
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.types import Text

from app.core.config import settings
from app.core.dates import LA_PAZ, ahora
from app.models import (
    Auditoria,
    Caso,
    CasoActor,
    Compromiso,
    Evento,
    Municipio,
    Organizacion,
    Propuesta,
    Seguimiento,
    Usuario,
)
from app.models.base import Calidad, Origen, Rol
from app.models.catalogs import Sector
from app.models.demanda import Acuerdo, Demanda
from app.models.evento import EstadoEvento
from app.models.medios import FuenteMedio, Noticia
from app.models.propuesta import EstadoPropuesta
from app.services import consultas
from app.services.estados import COMPROMISO_VENCIBLE, DEMANDA_VENCIBLE
from app.services.prisma import CONCLUIDOS
from app.services.red_vial import ubicar

RADIO_FUSION_M = 10_000
RADIO_IMPACTO_M = 30_000
# Schools and health centres cut off by the blockade: a tighter ring than the project zone.
RADIO_SERVICIOS_M = 5_000
MAX_PROYECTOS = 5
TIPO = "bloqueo"
LAPSO = timedelta(days=30)  # lifted blockades stay listed this long
VIVOS = (EstadoEvento.activo, EstadoEvento.intermitente)
SIN_VERIFICAR = timedelta(hours=24)  # decision 4: no correction in this long counts as verified
# A press note opens a live blockade only this fresh (the same cap CÓDICE measures use): an
# older note is history, not today's road (B3-36).
FRESCURA_VIVO, FRESCURA_ANUNCIADO = timedelta(days=3), timedelta(days=7)


def alcance(stmt: Select, user: Usuario) -> Select:
    """Rule 8 over events: a blockade without a case belongs to its institution; the entity
    role only sees those tied to a case it can see."""
    from app.api.deps import filtrar_casos  # local: the api layer imports this module

    if user.institucion_id is None:
        return stmt.where(false())
    if user.rol == Rol.entidad:
        return filtrar_casos(stmt.join(Caso, Caso.id == Evento.caso_id), user)
    return stmt.where(Evento.institucion_id == user.institucion_id)


async def ubicar_evento(
    session: AsyncSession, e: Evento, lon: float | None, lat: float | None
) -> None:
    """Snaps the point to the road network and snapshots the section on the event."""
    if lon is None or lat is None:
        return
    if e.tipo_evento_id != TIPO:  # other events keep the typed point, unsnapped
        e.geom = WKTElement(f"POINT({lon} {lat})", srid=4326)
        await session.flush()
        return
    u = await ubicar(session, lon, lat)
    if u is None:
        # Kept as typed, flagged: no route, section or merge proposal can come from it.
        e.geom = WKTElement(f"POINT({lon} {lat})", srid=4326)
        if e.tramo_id is not None:  # the route was computed from an earlier snap; a typed one stays
            e.ruta = None
        e.tramo_id = e.tramo_texto = e.km_tramo = e.sentido_confirmado = None
        e.fuera_de_red = True
    else:
        e.geom = WKTElement(f"POINT({u.lon} {u.lat})", srid=4326)
        e.tramo_id, e.ruta = u.tramo_id, str(u.ruta)
        e.tramo_texto = f"Ruta {u.ruta} · tramo {u.de} – {u.a} ({u.departamento})"
        e.km_tramo, e.sentido_confirmado = round(u.km, 3), u.sentido_confirmado
        e.fuera_de_red = False
    await session.flush()


async def municipio_de_punto(session: AsyncSession, lon: float, lat: float) -> str | None:
    """INE code of the municipality that contains the point (deterministic: rule 2)."""
    punto = WKTElement(f"POINT({lon} {lat})", srid=4326)
    return await session.scalar(
        select(Municipio.codigo_ine).where(func.ST_Contains(Municipio.geom, punto)).limit(1)
    )


async def completar_municipio(
    session: AsyncSession, e: Evento, caso: Caso | None = None, *, del_punto: bool = False
) -> None:
    """An event keeps the municipality it already has at hand (B3-33): the one that contains its
    point, else its case's. `del_punto`: the point moved, so the municipality follows it."""
    if e.municipio_ine is not None and not del_punto:
        return
    await session.flush()
    xy = (
        await session.execute(
            select(func.ST_X(Evento.geom), func.ST_Y(Evento.geom)).where(Evento.id == e.id)
        )
    ).one()
    ine = await municipio_de_punto(session, *xy) if xy[0] is not None else None
    if ine is None and e.municipio_ine is None and caso is not None:
        ine = caso.municipio_ine
    if ine is not None and ine != e.municipio_ine:
        e.municipio_ine = ine
        await session.flush()


def estado_por_frescura(estado: str, publicada: datetime | None, ahora_: datetime) -> str | None:
    """The state a press note may give a NEW event: a note older than the cap does not open a
    live (or announced) blockade today. None: too old to register as live; `levantado` passes."""
    if estado == EstadoEvento.levantado or publicada is None:
        return estado
    tope = FRESCURA_ANUNCIADO if estado == EstadoEvento.anunciado else FRESCURA_VIVO
    return estado if ahora_ - publicada <= tope else None


def _dia(dt: datetime) -> date:
    return (dt if dt.tzinfo else dt.replace(tzinfo=LA_PAZ)).astimezone(LA_PAZ).date()


def _lifted(e: Evento) -> bool:
    return e.estado == EstadoEvento.levantado


def dia_n(e: Evento, hoy: date) -> int:
    """Calendar days in La Paz; day 1 is the day of `inicio`. Lifted: up to `fin`, inclusive."""
    ini = _dia(e.inicio or e.created_at)
    fin = _dia(e.fin) if _lifted(e) and e.fin else hoy
    return max((fin - ini).days + 1, 1)


def texto_dias(e: Evento, hoy: date) -> str:
    if e.estado == EstadoEvento.anunciado:  # not started: no day count
        if e.inicio is None:
            return "por iniciar (sin fecha)"
        ini = _dia(e.inicio)
        if ini > hoy:
            return f"desde el {ini:%d/%m}"
        # Its date passed and nobody said whether it started (B3-38). The date may be the
        # announced start or the letter's, so the text does not say "para el".
        return "por iniciar" if ini == hoy else f"anunciado ({ini:%d/%m}): ¿empezó?"
    if e.inicio is None:  # the count would start at the day it was typed in, not at the fact
        return f"sin fecha de inicio (registrado el {_dia(e.created_at):%d/%m})"
    n = dia_n(e, hoy)
    if _lifted(e):
        return f"duró {n} día" + ("" if n == 1 else "s")
    return f"día {n}"


# The reference point and the municipalities within range of it. Without a point nothing is
# measured "within N km": the zone is the blockade's municipality, whole, and says so (B3-30).
# The project filters mirror services/prisma.presente() (ausente_en_prisma) and CONCLUIDOS: keep
# them in step.
_REF_ZONA = """
WITH ref AS (
    SELECT e.geom::geography AS g, me.geom AS mg, me.codigo_ine AS ine
    FROM evento e LEFT JOIN municipio me ON me.codigo_ine = e.municipio_ine
    WHERE e.id = :eid
),
zona AS (
    SELECT m.codigo_ine, m.nombre,
           CASE WHEN ref.g IS NULL THEN NULL ELSE ST_Distance(m.geom::geography, ref.g) END AS d
    FROM municipio m, ref
    WHERE (ref.g IS NOT NULL AND ST_DWithin(m.geom::geography, ref.g, :radio))
       OR (ref.g IS NULL AND m.codigo_ine = ref.ine)
)
"""
_EN_ZONA = (
    "((ref.g IS NOT NULL AND ST_DWithin(s.geom::geography, ref.g, :radio_serv)) "
    "OR (ref.g IS NULL AND ref.mg IS NOT NULL AND ST_Covers(ref.mg, s.geom)))"
)
_PROYECTOS = """
FROM zona JOIN proyecto p ON p.municipio_ine = zona.codigo_ine
WHERE COALESCE(p.estado, '') <> ALL(:concluidos)
  AND COALESCE((p.flags_calidad->>'ausente_en_prisma')::boolean, false) = false
ORDER BY zona.d NULLS LAST, p.nombre
"""
_IMPACTO = text(
    _REF_ZONA
    + "SELECT p.id, p.nombre, p.avance_fisico, count(*) OVER () AS total "
    + _PROYECTOS
    + " LIMIT :lim"
)
_PROYECTOS_TODOS = text(
    _REF_ZONA + "SELECT p.id, p.nombre, zona.nombre AS municipio, p.avance_fisico, "
    "p.inversion_total, p.estado " + _PROYECTOS
)
_ZONA = text(
    _REF_ZONA + "SELECT codigo_ine, nombre, d FROM zona ORDER BY d NULLS LAST, nombre"  # noqa: S608
)
_EDUCACION = text(
    _REF_ZONA + "SELECT s.municipio, s.ambito, count(*) AS n FROM servicio s, ref "  # noqa: S608
    "WHERE s.tipo = 'educacion' AND " + _EN_ZONA + " GROUP BY s.municipio, s.ambito"
)
_CERCA = (
    _REF_ZONA + "SELECT s.id, s.nombre, s.municipio, s.detalle, "
    "ST_Distance(s.geom::geography, ref.g) AS d, count(*) OVER () AS total "
    "FROM servicio s, ref WHERE s.tipo = '{tipo}' AND " + _EN_ZONA + " "
    "ORDER BY d NULLS LAST, s.nombre, s.id LIMIT :lim"
)
_SALUD = text(_CERCA.format(tipo="salud"))  # noqa: S608
_EDUCACION_CERCA = text(_CERCA.format(tipo="educacion"))  # noqa: S608


def _par(e: Evento, **extra) -> dict:
    return {"eid": e.id, "radio": RADIO_IMPACTO_M, "radio_serv": RADIO_SERVICIOS_M,
            "concluidos": list(CONCLUIDOS), **extra}  # fmt: skip


def _km(d) -> float | None:
    return None if d is None else round(d / 1000, 1)


def base_impacto(e: Evento) -> str | None:
    """What the impact is measured from: the blockade's point, its whole municipality (no
    point: nothing is "within 5 km"), or nothing at all (None: not measured, never a zero)."""
    if e.geom is not None:
        return "punto"
    return "municipio" if e.municipio_ine is not None else None


def _edu_item(f) -> dict:
    d = f.detalle or {}
    return {"id": f.id, "nombre": f.nombre, "codigo": d.get("codigo_sie"),
            "municipio": f.municipio, "distancia_km": _km(f.d)}  # fmt: skip


def _salud_item(f) -> dict:
    d = f.detalle or {}
    return {"id": f.id, "nombre": f.nombre, "tipo": d.get("tipo_establecimiento"),
            "nivel": d.get("nivel"), "red": d.get("red_salud"), "subsector": d.get("subsector"),
            "codsnis": d.get("codsnis"), "municipio": f.municipio,
            "distancia_km": _km(f.d)}  # fmt: skip


async def _vencidos(session: AsyncSession, e: Evento, hoy: date) -> tuple[list, list]:
    """Overdue demands and commitments of the blockade's case, with the shared sets (B4-57: a
    broken point or commitment is overdue too, as in Hoy, the dashboard and the room). Nothing of
    a closed case counts (B4-01)."""
    if e.caso_id is None:
        return [], []
    puntos = (
        await session.execute(
            select(Demanda.id, Demanda.texto, Demanda.plazo, Demanda.plazo_interno, Demanda.estado)
            .where(
                Demanda.caso_id == e.caso_id,
                Demanda.estado.in_(DEMANDA_VENCIBLE),
                consultas.sin_caso_cerrado_sql(Demanda.caso_id),
                func.coalesce(Demanda.plazo_interno, Demanda.plazo) < hoy,
            )
            .order_by(func.coalesce(Demanda.plazo_interno, Demanda.plazo), Demanda.numero)
        )
    ).all()
    comps = (
        await session.execute(
            select(
                Compromiso.id,
                Compromiso.texto,
                Compromiso.fecha_limite,
                Compromiso.plazo_interno,
                Compromiso.estado,
            )  # fmt: skip
            .join(Acuerdo, Acuerdo.id == Compromiso.acuerdo_id)
            .where(
                Acuerdo.caso_id == e.caso_id,
                Compromiso.estado.in_(COMPROMISO_VENCIBLE),
                consultas.sin_caso_cerrado_sql(Acuerdo.caso_id),
                func.coalesce(Compromiso.plazo_interno, Compromiso.fecha_limite) < hoy,
            )
            .order_by(func.coalesce(Compromiso.plazo_interno, Compromiso.fecha_limite))
        )
    ).all()
    return puntos, comps


async def impacto(session: AsyncSession, e: Evento, hoy: date) -> dict:
    await session.flush()
    base = base_impacto(e)
    if base is None:  # no point, no municipality: nothing to measure from
        puntos, comps = await _vencidos(session, e, hoy)
        return {
            "base": None, "proyectos": [], "proyectos_total": None,
            "puntos_vencidos": len(puntos), "compromisos_vencidos": len(comps),
            "educacion_total": None, "educacion_rural": None, "educacion_urbana": None,
            "educacion": [], "salud_total": None, "salud": [],
        }  # fmt: skip
    filas = (await session.execute(_IMPACTO, _par(e, lim=MAX_PROYECTOS))).all()
    edu = (await session.execute(_EDUCACION, _par(e))).all()
    salud = (await session.execute(_SALUD, _par(e, lim=3))).all()
    cerca = (await session.execute(_EDUCACION_CERCA, _par(e, lim=3))).all()
    rural = sum(f.n for f in edu if f.ambito == "rural")
    urbana = sum(f.n for f in edu if f.ambito == "urbano")
    total = sum(f.n for f in edu)
    puntos, comps = await _vencidos(session, e, hoy)
    return {
        "base": base,
        "proyectos": [
            {"id": str(f.id), "nombre": f.nombre,
             "avance_fisico": None if f.avance_fisico is None else float(f.avance_fisico)}
            for f in filas
        ],
        "proyectos_total": filas[0].total if filas else 0,
        "puntos_vencidos": len(puntos),
        "compromisos_vencidos": len(comps),
        "educacion_total": total,
        "educacion_rural": rural,
        "educacion_urbana": urbana,
        "educacion": [_edu_item(f) for f in cerca],
        "salud_total": salud[0].total if salud else 0,
        "salud": [_salud_item(f) for f in salud],
    }  # fmt: skip


async def impacto_detalle(session: AsyncSession, e: Evento, hoy: date) -> dict:
    """The full picture behind `impacto`: same point, radius and filters, no caps."""
    await session.flush()
    zona = (await session.execute(_ZONA, _par(e))).all()
    proy = (await session.execute(_PROYECTOS_TODOS, _par(e))).all()
    edu = (await session.execute(_EDUCACION, _par(e))).all()
    salud = (await session.execute(_SALUD, _par(e, lim=100_000))).all()
    cerca = (await session.execute(_EDUCACION_CERCA, _par(e, lim=100_000))).all()
    por: dict[str, dict] = {}
    for f in edu:
        m = por.setdefault(f.municipio or "Sin municipio", {"rural": 0, "urbana": 0, "total": 0})
        if f.ambito in ("rural", "urbano"):  # the register carries no ambito: only the total
            m["rural" if f.ambito == "rural" else "urbana"] += f.n
        m["total"] += f.n
    por_municipio = sorted(
        ({"municipio": k, **v} for k, v in por.items()), key=lambda m: (-m["total"], m["municipio"])
    )
    rural = sum(m["rural"] for m in por_municipio)
    urbana = sum(m["urbana"] for m in por_municipio)
    total = sum(m["total"] for m in por_municipio)
    puntos, comps = await _vencidos(session, e, hoy)
    caso = await session.get(Caso, e.caso_id) if e.caso_id else None
    plazo = lambda a, b: (a or b) and (a or b).isoformat()  # noqa: E731
    muni = await session.get(Municipio, e.municipio_ine) if e.municipio_ine else None
    return {
        "bloqueo": {
            "id": str(e.id), "estado": e.estado.value, "dias": texto_dias(e, hoy),
            "ubicacion_texto": ubicacion_texto(e, muni),
            "municipio": muni and muni.nombre,
            "caso": caso and {"id": str(caso.id), "codigo": caso.codigo, "titulo": caso.titulo},
        },
        # punto: measured from the blockade's point; municipio: the whole municipality, no
        # distances; None: not measured (the lists are empty, never "zero found").
        "base": base_impacto(e),
        "radio_km": RADIO_IMPACTO_M // 1000,
        "radio_servicios_km": RADIO_SERVICIOS_M // 1000,
        "zona": [
            {"codigo_ine": f.codigo_ine, "nombre": f.nombre, "distancia_km": _km(f.d)}
            for f in zona
        ],
        "proyectos": {
            "total": len(proy),
            "items": [
                {"id": str(f.id), "nombre": f.nombre, "municipio": f.municipio,
                 "avance_fisico": None if f.avance_fisico is None else float(f.avance_fisico),
                 "inversion_total": None if f.inversion_total is None else float(f.inversion_total),
                 "estado": f.estado}
                for f in proy
            ],
        },
        "salud": {"total": len(salud), "items": [_salud_item(f) for f in salud]},
        "educacion": {
            "total": total, "rural": rural, "urbana": urbana,
            "por_municipio": por_municipio,
            "items": [_edu_item(f) for f in cerca],
        },
        "puntos_vencidos": [
            {"id": str(f.id), "texto": f.texto, "plazo": plazo(f.plazo_interno, f.plazo),
             "estado": f.estado.value}
            for f in puntos
        ],
        "compromisos_vencidos": [
            {"id": str(f.id), "texto": f.texto, "plazo": plazo(f.plazo_interno, f.fecha_limite),
             "estado": f.estado.value}
            for f in comps
        ],
    }  # fmt: skip


def _num(x) -> str:
    return f"{float(x):g}"


def ubicacion_texto(e: Evento, municipio: Municipio | None = None) -> str | None:
    """The one text of the place, the same on every screen (B3-29): the road when there is one,
    else the municipality (INE catalogue) and what is missing. None: really nothing is known."""
    base = e.tramo_texto or (f"Ruta {e.ruta}" if e.ruta else None)
    if e.progresiva_km is not None:
        return f"{base or 'Km'} · km {_num(e.progresiva_km)} (cargado a mano)"
    if e.tramo_texto and e.km_tramo is not None:
        sin = "" if e.sentido_confirmado else " (sentido sin confirmar)"
        return f"{e.tramo_texto} · km {float(e.km_tramo):.1f} del tramo{sin}"
    if base is None and municipio is not None:
        falta = "sin punto en el mapa" if e.geom is None else "fuera de la red vial fundamental"
        return f"{municipio.nombre} ({municipio.departamento}) · {falta}"
    return base


async def lugar(session: AsyncSession, e: Evento) -> str | None:
    """`ubicacion_texto` with the event's municipality looked up."""
    muni = await session.get(Municipio, e.municipio_ine) if e.municipio_ine else None
    return ubicacion_texto(e, muni)


async def detalle_casos(session: AsyncSession, caso_ids: set[uuid.UUID]) -> dict:
    """caso id -> (first actor organisation, sector name, description), in bulk."""
    if not caso_ids:
        return {}
    orgs = dict(
        (
            await session.execute(
                select(CasoActor.caso_id, Organizacion.nombre_normalizado)
                .join(Organizacion, CasoActor.organizacion_id == Organizacion.id)
                .where(CasoActor.caso_id.in_(caso_ids))
                .distinct(CasoActor.caso_id)
                .order_by(CasoActor.caso_id, CasoActor.rol, Organizacion.nombre_normalizado)
            )
        ).all()
    )
    filas = await session.execute(
        select(Caso.id, Sector.nombre, Caso.descripcion)
        .outerjoin(Sector, Sector.codigo == Caso.sector_id)
        .where(Caso.id.in_(caso_ids))
    )
    return {i: (orgs.get(i), sec, (desc or None) and desc[:300]) for i, sec, desc in filas}


async def notas_de(session: AsyncSession, fuentes: list | None) -> tuple[list[dict], dict]:
    """The stored press notes behind a blockade's source URLs, newest first (public data), plus
    what the media detector read: synopsis and organisation of the newest note's proposal."""
    urls = [f for f in fuentes or [] if isinstance(f, str) and f.startswith("http")]
    if not urls:
        return [], {}
    filas = (
        await session.execute(
            select(
                Noticia.id,
                FuenteMedio.nombre,
                Noticia.titulo,
                Noticia.url,
                Noticia.publicada_at,
                func.left(Noticia.cuerpo, 600),
                Noticia.imagen_url,
                Propuesta.contenido,
            )
            .join(FuenteMedio, FuenteMedio.id == Noticia.fuente_id)
            .outerjoin(Propuesta, Propuesta.id == Noticia.evento_propuesta_id)
            .where(Noticia.url.in_(urls))
            .order_by(Noticia.publicada_at.desc().nulls_last())
        )  # fmt: skip
    ).all()
    notas = []
    for i, medio, titulo, url, pub, resumen, img, contenido in filas:
        leidas = (contenido or {}).get("notas") or []
        cita = next((n.get("cita") for n in leidas if n.get("noticia_id") == str(i)), None)
        notas.append(
            {"noticia_id": str(i), "medio": medio, "titulo": titulo, "url": url,
             "publicada_at": pub and pub.astimezone(LA_PAZ).isoformat(), "resumen": resumen,
             "cita": cita, "imagen": img}
        )  # fmt: skip
    ev = next(((c or {}).get("evento") or {} for *_, c in filas if c), {})
    return notas, {"sinopsis": ev.get("resumen"), "organizacion": ev.get("organizacion")}


_HECHOS = {  # proposal type -> (what the system did to the blockade, where it read it)
    "evento_medios": ("registro", "prensa"),
    "bloqueo_abc": ("registro", "abc"),
    "fusion_bloqueo": ("union", None),
    "levantamiento_abc": ("levantamiento", "abc"),
}


async def aplicado_por_sistema_lote(
    session: AsyncSession, eventos: list[Evento], ahora_: datetime
) -> dict[uuid.UUID, list[dict]]:
    """What the system applied on each blockade and a person can still confirm or undo (rule 1,
    B3-34): the press or ABC proposal that registered it, a merge it survived, an ABC lift, and a
    reopening (no proposal behind it: the person answers on the blockade itself).
    `sin_verificar`: applied in the last 24 h and no analyst confirmed it (decision 4).

    Three queries whatever the number of blockades: the list and the TVs read all of them."""
    from app.models import Etiqueta  # noqa: PLC0415
    from app.models.aprendizaje import FuenteEtiqueta  # noqa: PLC0415
    from app.services import reversion  # noqa: PLC0415  (cycle via propuestas)

    out: dict[uuid.UUID, list[dict]] = {e.id: [] for e in eventos}
    if not eventos:
        return out
    por_id = {str(e.id): e for e in eventos}
    estado_antes, estado_despues = (
        Auditoria.antes["estado"].astext,
        Auditoria.despues["estado"].astext,
    )
    # Audit rows of these events: the creation (a proposal's MARCA row lists it) and reopenings.
    rastros = (
        await session.execute(
            select(Auditoria)
            .where(
                Auditoria.objeto_tipo == "evento", Auditoria.objeto_id.in_(por_id),
                or_(
                    Auditoria.accion == "crear",
                    and_(Auditoria.accion == "actualizar", estado_antes == "levantado",
                         estado_despues != "levantado"),
                ),
            )
            .order_by(Auditoria.fecha)
        )
    ).scalars().all()  # fmt: skip
    creacion = {str(a.id): a.objeto_id for a in rastros if a.accion == "crear"}
    de_marca: dict[uuid.UUID, str] = {}  # proposal id -> the event it created
    if creacion:
        marcas = await session.execute(
            select(Auditoria.objeto_id, Auditoria.despues["auditoria"]).where(
                Auditoria.objeto_tipo == "propuesta", Auditoria.accion == reversion.MARCA,
                Auditoria.despues["auditoria"].has_any(cast(array(list(creacion)), ARRAY(Text))),
            )
        )  # fmt: skip
        for propuesta_id, escritas in marcas:
            for a in escritas or []:
                if a in creacion:
                    de_marca[uuid.UUID(propuesta_id)] = creacion[a]
    confirmada = (
        select(Etiqueta.id)
        .where(Etiqueta.propuesta_id == Propuesta.id, Etiqueta.correcta,
               Etiqueta.fuente == FuenteEtiqueta.analista)
        .exists()
    )  # fmt: skip
    filas = await session.execute(
        select(Propuesta, confirmada)
        .where(
            Propuesta.estado == EstadoPropuesta.aprobada, Propuesta.aprobada_por_sistema,
            or_(
                and_(Propuesta.objeto_tipo.in_(("evento_medios", "bloqueo_abc")),
                     Propuesta.id.in_(list(de_marca))),
                and_(Propuesta.objeto_tipo.in_(("fusion_bloqueo", "levantamiento_abc")),
                     Propuesta.objeto_id.in_([e.id for e in eventos])),
            ),
        )
        .order_by(Propuesta.revisado_at)
    )  # fmt: skip
    for p, conf in filas:
        hecho, fuente = _HECHOS[p.objeto_tipo]
        e = por_id[de_marca[p.id] if hecho == "registro" else str(p.objeto_id)]
        if hecho == "levantamiento" and not _lifted(e):
            continue  # reopened since: nothing of that lift is left to undo
        reciente = p.revisado_at is not None and p.revisado_at >= ahora_ - SIN_VERIFICAR
        out[e.id].append({
            "propuesta_id": str(p.id), "hecho": hecho, "fuente": fuente,
            "cuando": p.revisado_at and p.revisado_at.astimezone(LA_PAZ).isoformat(),
            "confirmada": bool(conf), "sin_verificar": reciente and not conf,
        })  # fmt: skip
    # A reopening by the system (`reabrir` leaves `calidad` original; a person's edit validates):
    # the last one counts while the blockade is alive and no person has touched it since.
    reaperturas = {a.objeto_id: a for a in rastros if a.accion == "actualizar"}
    for eid, a in reaperturas.items():
        e = por_id[eid]
        if e.estado not in VIVOS or e.calidad == Calidad.validado:
            continue
        if (a.despues or {}).get("calidad") == Calidad.validado.value:
            continue  # a person reopened it
        nuevas = [
            f for f in (a.despues.get("fuentes") or []) if f not in (a.antes.get("fuentes") or [])
        ]
        fuente = (
            "abc" if any("abc.gob.bo" in str(f) for f in nuevas)
            else "prensa" if any(str(f).startswith("http") for f in nuevas) else None
        )  # fmt: skip
        out[e.id].append({
            "propuesta_id": None, "hecho": "reapertura", "fuente": fuente,
            "cuando": a.fecha.astimezone(LA_PAZ).isoformat(), "confirmada": False,
            "sin_verificar": a.fecha >= ahora_ - SIN_VERIFICAR,
        })  # fmt: skip
    return out


async def aplicado_por_sistema(session: AsyncSession, e: Evento, ahora_: datetime) -> list[dict]:
    return (await aplicado_por_sistema_lote(session, [e], ahora_))[e.id]


_SIN_VERIFICAR = ("registro", "reapertura")  # what makes the blockade itself "sin verificar"


def sin_verificar(sistema: list[dict]) -> bool:
    return any(x["sin_verificar"] and x["hecho"] in _SIN_VERIFICAR for x in sistema)


def dias_sin_novedad(e: Evento, ahora_: datetime) -> int | None:
    """Whole days since the last news of a live blockade (None when it is not live)."""
    if e.estado not in VIVOS or e.fusionado_en_id is not None:
        return None
    return (ahora_ - (e.novedad_at or e.created_at)).days


async def vistas(
    session: AsyncSession, eventos: list[Evento], hoy: date, *, con_fuentes: bool = False
) -> list[dict]:
    """`vista` of each blockade, with the system marks of all of them read at once."""
    sistema = await aplicado_por_sistema_lote(session, eventos, ahora())
    return [
        await vista(session, e, hoy, con_fuentes=con_fuentes, sistema=sistema[e.id])
        for e in eventos
    ]


async def vista(
    session: AsyncSession, e: Evento, hoy: date, *, con_fuentes: bool = False,
    sistema: list[dict] | None = None,
) -> dict:  # fmt: skip
    """`con_fuentes`: only for roles with `validar`; everyone else gets `fuentes: []` and no
    proposal ids to confirm or undo. `sistema`: the marks already read in bulk (`vistas`)."""
    caso = await session.get(Caso, e.caso_id) if e.caso_id else None
    org, sector, descripcion = (
        (await detalle_casos(session, {caso.id})).get(caso.id, (None,) * 3) if caso else (None,) * 3
    )
    notas, prensa = await notas_de(session, e.fuentes)
    # Without a point of its own the blockade sits on a point INSIDE its municipality (INE
    # geometry, rule 2), flagged approximate: never null on the map or the TV (B3-31, B3-65).
    propio = func.ST_X(Evento.geom).is_not(None)
    punto = func.coalesce(Evento.geom, func.ST_PointOnSurface(Municipio.geom))
    lon, lat, con_punto, muni, depto = (
        await session.execute(
            select(func.ST_X(punto), func.ST_Y(punto), propio, Municipio.nombre,
                   Municipio.departamento)
            .select_from(Evento)
            .outerjoin(Municipio, Municipio.codigo_ine == Evento.municipio_ine)
            .where(Evento.id == e.id)
        )
    ).one()  # fmt: skip
    manual = e.progresiva_km is not None
    ahora_ = ahora()
    if sistema is None:
        sistema = await aplicado_por_sistema(session, e, ahora_)
    quieto = dias_sin_novedad(e, ahora_)
    municipio = SimpleNamespace(nombre=muni, departamento=depto) if muni else None
    return {
        "id": str(e.id),
        "estado": e.estado.value,
        "inicio": e.inicio and e.inicio.astimezone(LA_PAZ).isoformat(),
        "fin": e.fin and e.fin.astimezone(LA_PAZ).isoformat(),
        "registrado": e.created_at.astimezone(LA_PAZ).isoformat(),
        "dias": texto_dias(e, hoy),
        # Rule 7 and rule 1: where it came from, and what the system applied that can be undone.
        "origen": e.origen.value,
        "calidad": e.calidad.value,
        "sin_verificar": sin_verificar(sistema),
        "sistema": sistema if con_fuentes else [],
        # B3-36: days without news once past the limit; the screen asks "is it still on?".
        "sin_novedad": (
            {"dias": quieto}
            if quieto is not None and quieto >= settings.bloqueo_sin_novedad_dias
            else None
        ),
        "caso": caso
        and {
            "id": str(caso.id),
            "codigo": caso.codigo,
            "titulo": caso.titulo,
            "organizacion": org,
            "sector": sector,
            "descripcion": descripcion,
        },
        "ubicacion": {
            "texto": ubicacion_texto(e, municipio),
            "municipio_ine": e.municipio_ine,
            "municipio": muni,
            "departamento": depto,
            "aproximado": lon is not None and not con_punto,
            "ruta": e.ruta,
            "km": float(e.progresiva_km if manual else e.km_tramo)
            if (manual or e.km_tramo is not None)
            else None,
            "km_manual": manual,
            "fuera_de_red": e.fuera_de_red,
            "lat": lat,
            "lon": lon,
        },
        "impacto": await impacto(session, e, hoy),
        "fuentes": (e.fuentes or []) if con_fuentes else [],
        "notas": [{k: v for k, v in n.items() if k != "imagen"} for n in notas],
        "imagen": next((n["imagen"] for n in notas if n["imagen"]), None),
        "sinopsis": prensa.get("sinopsis"),
        "organizacion": prensa.get("organizacion"),
        "confirmado_abc": e.confirmado_abc_at
        and e.confirmado_abc_at.astimezone(LA_PAZ).isoformat(),
    }


async def listar(session: AsyncSession, user: Usuario, levantados: bool) -> list[Evento]:
    estado = Evento.estado != EstadoEvento.levantado
    if levantados:  # plus those lifted in the last 30 days
        reciente = and_(Evento.estado == EstadoEvento.levantado, Evento.fin >= ahora() - LAPSO)
        estado = or_(estado, reciente)
    stmt = alcance(select(Evento), user).where(
        Evento.tipo_evento_id == TIPO, Evento.fusionado_en_id.is_(None), estado
    )
    return list((await session.scalars(stmt.order_by(Evento.inicio.desc().nullslast()))).all())


async def proponer_fusion(session: AsyncSession, e: Evento) -> Propuesta | None:
    """Same institution and route, both not lifted, ≤ 10 km apart, overlapping dates, and not two
    different cases: one `fusion_bloqueo` proposal naming the older blockade as survivor.

    Also (B3-32): a blockade with a point and one WITHOUT a point in the same municipality (the
    press never has a point) are the same fact typed twice."""
    if e.tipo_evento_id != TIPO or _lifted(e) or e.fusionado_en_id is not None:
        return None
    de_prensa = e.origen == Origen.ia and any(str(f).startswith("http") for f in e.fuentes or [])
    if e.geom is None and (e.municipio_ine is None or de_prensa):
        # Nothing to match by. And the press only registers a NEW blockade where one exists when
        # a person said "es un hecho distinto": no merge proposal against that.
        return None
    await session.flush()
    mio = select(Evento.geom).where(Evento.id == e.id).scalar_subquery()
    dist = func.ST_Distance(cast(Evento.geom, Geography), cast(mio, Geography))
    por_ruta = and_(
        Evento.ruta == e.ruta,
        Evento.fuera_de_red.is_(False),
        func.ST_DWithin(cast(Evento.geom, Geography), cast(mio, Geography), RADIO_FUSION_M),
    ) if e.ruta and not e.fuera_de_red else false()  # fmt: skip
    # One has a point and the other does not, same municipality: in either order of arrival.
    otro_punto = Evento.geom.is_not(None) if e.geom is None else Evento.geom.is_(None)
    sin_punto = (
        and_(otro_punto, Evento.municipio_ine == e.municipio_ine) if e.municipio_ine else false()
    )
    stmt = select(Evento, dist.label("d")).where(
        Evento.id != e.id,
        Evento.tipo_evento_id == TIPO,
        Evento.institucion_id == e.institucion_id,
        Evento.estado != EstadoEvento.levantado,
        Evento.fusionado_en_id.is_(None),
        or_(por_ruta, sin_punto),
    )
    if e.caso_id is not None:
        stmt = stmt.where(or_(Evento.caso_id.is_(None), Evento.caso_id == e.caso_id))
    if e.fin is not None:
        stmt = stmt.where(or_(Evento.inicio.is_(None), Evento.inicio <= e.fin))
    if e.inicio is not None:
        stmt = stmt.where(or_(Evento.fin.is_(None), Evento.fin >= e.inicio))
    fila = (
        await session.execute(stmt.order_by(dist.nulls_last(), Evento.inicio, Evento.id).limit(1))
    ).first()
    if fila is None:
        return None
    otro, metros = fila
    viejo, nuevo = sorted(
        (e, otro), key=lambda x: (x.inicio or x.created_at, str(x.id))
    )  # fmt: skip
    ya = await session.scalar(
        select(Propuesta.id).where(
            Propuesta.objeto_tipo == "fusion_bloqueo",
            Propuesta.objeto_id == viejo.id,
            Propuesta.contenido["fusionar_id"].astext == str(nuevo.id),
            Propuesta.estado.in_((EstadoPropuesta.pendiente, EstadoPropuesta.requiere_revision)),
        )
    )
    if ya is not None:
        return None
    if metros is None:  # the other one has no point: matched by municipality
        muni = await session.get(Municipio, e.municipio_ine)
        distancia = None
        resumen = f"Posible bloqueo duplicado en {muni.nombre}: uno con punto y otro sin punto"
        justificacion = (
            "Mismo municipio, uno de los dos sin punto en el mapa, y fechas que se cruzan."
        )
    else:
        distancia = round(metros / 1000, 1)
        resumen = f"Posible bloqueo duplicado en Ruta {e.ruta}, a {metros / 1000:.1f} km"
        justificacion = "Misma ruta, a menos de 10 km y con fechas que se cruzan."
    p = Propuesta(
        agente="bloqueos",
        objeto_tipo="fusion_bloqueo",
        objeto_id=viejo.id,
        estado=EstadoPropuesta.pendiente,
        contenido={
            "institucion_id": str(e.institucion_id),
            "sobrevive_id": str(viejo.id),
            "fusionar_id": str(nuevo.id),
            "distancia_km": distancia,
            "resumen": resumen,
        },
        justificacion=justificacion,
    )
    session.add(p)
    await session.flush()
    from app.services import aprobacion_automatica  # noqa: PLC0415  (cycle via propuestas)

    await aprobacion_automatica.intentar(session, p)
    return p


async def reabrir(
    session: AsyncSession, e: Evento, *, fuente: str | None = None,
    estado: EstadoEvento = EstadoEvento.activo, desde: datetime | None = None,
) -> bool:  # fmt: skip
    """Álvaro, 11/11/2026 (B3-28): a lifted blockade reported again (ABC, press or a person) is
    the SAME blockade, alive again, and it says so. The ORM change leaves before and after in
    `auditoria`; one `bloqueo_reanudado` notice goes out. False: it was not lifted.

    `desde`: when the report is from (a note's publication): news older than the lift is the
    blockade's past, not a resumption, and reopens nothing."""
    if not _lifted(e) or e.fusionado_en_id is not None or e.tipo_evento_id != TIPO:
        return False
    if desde is not None and e.fin is not None and desde <= e.fin:
        return False
    e.estado, e.fin = EstadoEvento(estado), None
    e.novedad_at, e.sigue_preguntado = ahora(), None
    # Rule 7: the system's reopening was seen by no person, whatever validated the lift before.
    e.calidad = Calidad.original
    if fuente and fuente not in (e.fuentes or []):
        e.fuentes = [*(e.fuentes or []), fuente]
    await session.flush()
    from app.services import aviso_bloqueos, riesgo_cola  # noqa: PLC0415  (cycle)

    # A source that comes and goes reopens it each time; it tells once a day.
    await aviso_bloqueos.avisar_reanudado(session, e, tope_diario=True)
    if e.caso_id is not None:
        riesgo_cola.marcar(session, e.caso_id)
    return True


async def responder_sigue(session: AsyncSession, e: Evento, sigue: bool) -> None:
    """The answer to "is the blockade still on?" (B3-36): yes restarts the count, no lifts it
    now. The system never lifts it by itself. No commit."""
    from app.models import Alerta  # noqa: PLC0415
    from app.models.alerta import TipoAlerta  # noqa: PLC0415

    if sigue:
        e.novedad_at, e.sigue_preguntado = ahora(), None
        e.calidad = Calidad.validado  # a person says it is on: also their go-ahead on a reopening
    else:
        from app.services.seguimiento import editar_evento  # noqa: PLC0415  (cycle)

        await editar_evento(session, e, {"estado": EstadoEvento.levantado})
    pregunta = await session.scalar(
        select(Alerta).where(
            Alerta.objeto_id == e.id, Alerta.tipo == TipoAlerta.bloqueo_sin_novedad
        )
    )
    if pregunta is not None:  # answered: the bell stops asking
        pregunta.leida_at = pregunta.leida_at or ahora()
    await session.flush()


class FusionInvalida(Exception):
    pass


async def aplicar_fusion(session: AsyncSession, p: Propuesta) -> None:
    """Approving: the older blockade absorbs the other one's sources; the other is only marked."""
    c = p.contenido
    ids = [uuid.UUID(c["sobrevive_id"]), uuid.UUID(c["fusionar_id"])]
    filas = {
        x.id: x
        for x in (
            await session.scalars(select(Evento).where(Evento.id.in_(ids)).with_for_update())
        ).all()
    }
    if (
        len(filas) != 2
        or any(x.fusionado_en_id for x in filas.values())
        or any(_lifted(x) for x in filas.values())
    ):
        raise FusionInvalida(
            "Uno de los bloqueos ya no existe, fue levantado o ya fue fusionado; "
            "rechace la propuesta."
        )
    sobrevive, otro = filas[ids[0]], filas[ids[1]]
    if sobrevive.caso_id and otro.caso_id and sobrevive.caso_id != otro.caso_id:
        raise FusionInvalida("Los bloqueos son de casos distintos; rechace la propuesta.")
    if sobrevive.caso_id is None:
        sobrevive.caso_id = otro.caso_id
    vistas = sobrevive.fuentes or []
    sobrevive.fuentes = vistas + [f for f in (otro.fuentes or []) if f not in vistas]
    # The survivor keeps the livelier state and the earlier start.
    orden = (EstadoEvento.activo, EstadoEvento.intermitente, EstadoEvento.anunciado)
    sobrevive.estado = min(sobrevive.estado, otro.estado, key=orden.index)
    inicios = [x.inicio for x in (sobrevive, otro) if x.inicio is not None]
    sobrevive.inicio = min(inicios) if inicios else None
    if sobrevive.geom is None and otro.geom is not None:  # the survivor learns the point
        sobrevive.geom = otro.geom
        for campo in ("ruta", "progresiva_km", "tramo_id", "tramo_texto", "km_tramo",
                      "sentido_confirmado", "fuera_de_red"):  # fmt: skip
            setattr(sobrevive, campo, getattr(otro, campo))
    if sobrevive.municipio_ine is None:
        sobrevive.municipio_ine = otro.municipio_ine
    sobrevive.novedad_at = ahora()
    otro.fusionado_en_id = sobrevive.id
    for seg in await session.scalars(select(Seguimiento).where(Seguimiento.evento_id == otro.id)):
        seg.evento_id = sobrevive.id  # ORM, so the audit hook records it


async def reubicar_bloqueos(session: AsyncSession) -> list[dict]:
    """After a network reload: re-snaps every open located blockade (typed-km and merged ones
    stay as they are). Returns those that moved over 1 km or fell off the network."""
    filas = (
        await session.execute(
            text(
                "SELECT id, ST_X(geom) AS lon, ST_Y(geom) AS lat FROM evento "
                "WHERE tipo_evento_id = :t AND estado <> 'levantado' AND geom IS NOT NULL "
                "AND progresiva_km IS NULL AND fusionado_en_id IS NULL "
                "ORDER BY id"
            ),
            {"t": TIPO},
        )
    ).all()
    out = []
    for f in filas:
        e = await session.get(Evento, f.id)
        antes = None if e.km_tramo is None else float(e.km_tramo)
        ya_fuera = e.fuera_de_red
        await ubicar_evento(session, e, f.lon, f.lat)
        despues = None if e.km_tramo is None else float(e.km_tramo)
        movio = antes is not None and despues is not None and abs(despues - antes) > 1
        if movio or (e.fuera_de_red and not ya_fuera):
            out.append(
                {"id": e.id, "ruta": e.ruta, "km_antes": antes, "km_despues": despues,
                 "fuera_de_red": e.fuera_de_red}
            )  # fmt: skip
    return out
