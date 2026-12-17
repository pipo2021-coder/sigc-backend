import logging
import math
import time
import uuid
from datetime import UTC, date, datetime, timedelta

from fastapi import HTTPException
from fastapi.exceptions import RequestValidationError
from pydantic import ValidationError
from sqlalchemy import cast, func, or_, select, tuple_
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from app.api.casos import _arbol_aplicado, _arbol_visible
from app.api.deps import filtrar_casos
from app.core.config import settings
from app.core.dates import LA_PAZ
from app.core.memo import memo
from app.models import (
    Acuerdo,
    Auditoria,
    Caso,
    CasoActor,
    Compromiso,
    Entidad,
    Evento,
    Municipio,
    Organizacion,
    Propuesta,
    Sala,
    Seguimiento,
    Usuario,
)
from app.models.aprendizaje import Etiqueta, FuenteEtiqueta
from app.models.base import Calidad, Rol
from app.models.catalogs import Ministerio
from app.models.medios import FuenteMedio, Noticia
from app.models.propuesta import EstadoPropuesta
from app.schemas.sala import EstadoSala
from app.services import abc, bloqueos, compromisos, consultas, medios, reversion, tablero
from app.services.estados import COMPROMISO_VENCIBLE

log = logging.getLogger(__name__)
CACHE_BLOQUEOS_S = 20
ANILLO_GRADOS = 0.03
_CACHE: dict[tuple[uuid.UUID, Rol, uuid.UUID | None], tuple[float, list]] = {}

ESTADO_DEFAULT: dict = {
    "seleccion": None,
    "mapa": {
        "centro": None,
        "zoom": None,
        "capas": ["departamentos", "red_vial_fundamental", "municipios"],
        "propias": ["bloqueos"],
        "filtros": {
            "tipos": ["pliego", "acuerdo", "conflicto"],
            "estado": "",
            "fase": "",
            "sector": "",
            "departamento": "",
        },
        "popup": None,
        "tramos": [],
    },
    "tv2": {"modo": "feed", "noticia_id": None, "desde": None, "desplazamiento": 0},
    "tv3": {"modo": "auto", "caso_id": None, "departamento": None},
    "pantallas": {"1": "mapa", "2": "tablero", "3": "plazos"},
}


def tramo_de(texto: str | None) -> str | None:
    """'Ruta 4 · tramo A – B (DEPTO)' → 'A – B (DEPTO)': between which points of the road."""
    if not texto:
        return None
    return texto.split(" · tramo ", 1)[1] if " · tramo " in texto else texto


def _salida(fila: Sala | None) -> dict:
    return {
        "estado": fila.estado if fila else ESTADO_DEFAULT,
        "actualizado_at": fila.actualizado_at.isoformat() if fila else None,
        "sondeo_ms": settings.sala_sondeo_ms,
        # The real server clock (never the simulated one): the control stamps `tv2.desde` with it
        # and the TV counts the 120 s with it, so a box with a wrong clock changes nothing (B4-63).
        "ahora": datetime.now(UTC).isoformat(),
    }


async def leer(session: AsyncSession, institucion_id: uuid.UUID | None) -> dict:
    fila = await session.get(Sala, institucion_id) if institucion_id else None
    return _salida(fila)


async def escribir(session: AsyncSession, user: Usuario, estado: EstadoSala) -> dict:
    if user.institucion_id is None:
        raise HTTPException(409, "El usuario no tiene institución.")
    datos = estado.model_dump(mode="json")
    # Atomic upsert: a first concurrent PUT cannot raise IntegrityError.
    stmt = insert(Sala).values(
        institucion_id=user.institucion_id, estado=datos, actualizado_por=user.id
    )
    await session.execute(
        stmt.on_conflict_do_update(
            index_elements=[Sala.institucion_id],
            set_={"estado": datos, "actualizado_at": func.now(), "actualizado_por": user.id},
        )
    )
    await session.commit()
    return _salida(await session.get(Sala, user.institucion_id, populate_existing=True))


async def parchar(session: AsyncSession, user: Usuario, parche: dict) -> dict:
    """Writes only the keys it is given (B4-65): top-level keys, inside `mapa`, `tv2`, `tv3` and
    `pantallas` only the sub-keys sent, and inside `mapa.filtros` only the filters sent. The row
    lock makes read-merge-write atomic, so a control page with an old copy of the state cannot
    undo what somebody else just changed."""
    if user.institucion_id is None:
        raise HTTPException(409, "El usuario no tiene institución.")
    await session.execute(
        insert(Sala)
        .values(institucion_id=user.institucion_id, estado=ESTADO_DEFAULT, actualizado_por=user.id)
        .on_conflict_do_nothing(index_elements=[Sala.institucion_id])
    )
    fila = await session.scalar(
        select(Sala).where(Sala.institucion_id == user.institucion_id).with_for_update()
    )
    nuevo = {**ESTADO_DEFAULT, **fila.estado}
    for clave, valor in parche.items():
        if clave not in ESTADO_DEFAULT:
            await session.rollback()
            raise HTTPException(422, f"Clave desconocida: {clave}")
        base = ESTADO_DEFAULT[clave]
        if isinstance(base, dict) and isinstance(valor, dict):
            # a row stored before a newer field existed lacks it: merge over the default too
            actual = {**base, **(fila.estado.get(clave) or {})}
            if clave == "mapa" and isinstance(valor.get("filtros"), dict):
                # the filters are a map of their own: key by key, or two people filtering at
                # once lose each other's choice (lists and the popup stay whole)
                valor = {**valor, "filtros": {**(actual.get("filtros") or {}), **valor["filtros"]}}
            valor = {**actual, **valor}
        nuevo[clave] = valor
    try:
        datos = EstadoSala.model_validate(nuevo).model_dump(mode="json")
    except ValidationError as e:
        await session.rollback()
        raise RequestValidationError(e.errors(include_context=False, include_url=False)) from None
    # clock_timestamp: `now()` is the start of the transaction, and of two overlapping writes
    # the one that commits last could carry the earlier time (the pages drop "older" reads)
    fila.estado, fila.actualizado_at, fila.actualizado_por = datos, func.clock_timestamp(), user.id
    await session.commit()
    return _salida(await session.get(Sala, user.institucion_id, populate_existing=True))


def _hora_la_paz(valor) -> str | None:
    """A publication time as La Paz wall clock (B4-54): the TVs print the hour as it is written,
    and the press stores it in UTC."""
    if isinstance(valor, str):
        try:
            valor = datetime.fromisoformat(valor)
        except ValueError:
            return valor
    if not isinstance(valor, datetime):
        return None
    return (valor if valor.tzinfo else valor.replace(tzinfo=UTC)).astimezone(LA_PAZ).isoformat()


async def _pendientes(session: AsyncSession, institucion_id: uuid.UUID, agente: str, objeto: str):
    return list(
        await session.scalars(
            select(Propuesta)
            .where(
                Propuesta.agente == agente,
                Propuesta.objeto_tipo == objeto,
                Propuesta.estado.in_(
                    (EstadoPropuesta.pendiente, EstadoPropuesta.requiere_revision)
                ),
                Propuesta.contenido["institucion_id"].astext == str(institucion_id),
            )
            .order_by(Propuesta.created_at, Propuesta.id)
        )
    )


SIN_VERIFICAR = timedelta(hours=24)  # decision 4: no correction in this long counts as verified


async def _no_verificadas(
    session: AsyncSession, institucion_id: uuid.UUID, ahora: datetime
) -> tuple[set[uuid.UUID], set[str]]:
    """Press and ABC facts the system applied in the last 24 h that no analyst confirmed: (their
    proposal ids, ids of the events they created)."""
    confirmada = (
        select(Etiqueta.id)
        .where(
            Etiqueta.propuesta_id == Propuesta.id,
            Etiqueta.correcta,
            Etiqueta.fuente == FuenteEtiqueta.analista,
        )
        .exists()
    )
    ids = set(
        await session.scalars(
            select(Propuesta.id).where(
                tuple_(Propuesta.agente, Propuesta.objeto_tipo).in_(
                    [(medios.AGENTE, medios.OBJETO), (abc.AGENTE, abc.OBJETO_BLOQUEO)]
                ),
                Propuesta.estado == EstadoPropuesta.aprobada,
                Propuesta.aprobada_por_sistema,
                Propuesta.revisado_at >= ahora - SIN_VERIFICAR,
                Propuesta.contenido["institucion_id"].astext == str(institucion_id),
                ~confirmada,
            )
        )
    )
    if not ids:
        return set(), set()
    marca = aliased(Auditoria)
    escritas = select(
        cast(func.jsonb_array_elements_text(marca.despues["auditoria"]), PG_UUID(as_uuid=True))
    ).where(
        marca.objeto_tipo == "propuesta",
        marca.accion == reversion.MARCA,
        marca.objeto_id.in_([str(i) for i in ids]),
    )
    eventos = set(
        await session.scalars(
            select(Auditoria.objeto_id).where(
                Auditoria.id.in_(escritas),
                Auditoria.objeto_tipo == "evento",
                Auditoria.accion == "crear",
            )
        )
    )
    return ids, eventos


def _sin_verificar(p: Propuesta, no_verificadas: set[uuid.UUID]) -> bool:
    """A card's mark: still waiting, or applied by the system and not yet verified."""
    if p.estado in (EstadoPropuesta.pendiente, EstadoPropuesta.requiere_revision):
        return True
    return p.id in no_verificadas


def _por_sistema(e) -> bool:
    """B4-66: the system registered (or reopened) this blockade and no person confirmed, corrected
    or edited it since. Unlike `sin_verificar` it does not expire: after 24 h the wall still
    cannot say that the ministry approved it.

    Every event a person makes or confirms is `validado` (`seguimiento._MANUAL`, `confirmar`,
    an edit); what the system applies goes back to `original` (`_sin_validar`, `reabrir`). So the
    quality mark covers every path, also a blockade read from a CÓDICE document, which has no
    press or ABC proposal behind it (review of 12/11/2026)."""
    return e.calidad != Calidad.validado


def _desde(p: Propuesta, ev: dict) -> str | None:
    # the detection time is stored in UTC and the TV prints the hour as written (B4-54)
    return ev.get("inicio") or _hora_la_paz(p.created_at)


VIDA_FUERA = timedelta(hours=72)  # nobody validates another ministry's blockade: this is its expiry
VIDA_PENDIENTE = timedelta(
    hours=72
)  # B4-53 (ruling of 12/11/2026): then pending press leaves the wall


def _fuera(p: Propuesta) -> bool:
    return p.contenido.get("fuera_competencia") is True


def _publicada(p: Propuesta) -> datetime | None:
    """Most recent note's publication (None: no note carries a date)."""
    fechas = []
    notas = p.contenido.get("notas")
    for n in notas if isinstance(notas, list) else []:  # a malformed proposal has no notes
        try:
            f = datetime.fromisoformat(n["publicada_at"])
            fechas.append(f if f.tzinfo else f.replace(tzinfo=p.created_at.tzinfo))
        except (KeyError, TypeError, ValueError):
            continue
    return max(fechas, default=None)


def _ultima_nota_at(p: Propuesta) -> datetime:
    """Most recent note's publication, else the proposal's creation."""
    return _publicada(p) or p.created_at


def _ultimo_movimiento(p: Propuesta) -> datetime:
    """When the fact last moved: its detection or its newest note, whichever is later."""
    return max(p.created_at, _ultima_nota_at(p))


def _en_pared(p: Propuesta, ahora: datetime) -> bool:
    """B4-53: old news never reaches the TVs as a live blockade, and a fact still waiting for a
    person leaves them 72 h after its last movement.

    The age is measured here with the press module's own cap (`bloqueos.estado_por_frescura`),
    not read from `retenida_por`: that mark is only written after an attempt to apply, so a fact
    that never went through one (automatic approval off, another ministry's, an earlier one)
    has none (review of 12/11/2026)."""
    if p.estado not in (EstadoPropuesta.pendiente, EstadoPropuesta.requiere_revision):
        return True
    ev = p.contenido.get("evento")
    estado = (ev.get("estado") if isinstance(ev, dict) else None) or "activo"
    if bloqueos.estado_por_frescura(estado, _publicada(p), ahora) is None:
        return False
    return ahora - _ultimo_movimiento(p) < VIDA_PENDIENTE


async def _nombres_ministerios(session: AsyncSession) -> dict[str, str]:
    return dict((await session.execute(select(Ministerio.codigo, Ministerio.nombre))).all())


def _con_municipio(p: Propuesta) -> bool:
    try:
        return bool(p.contenido["evento"]["municipio_ine"])
    except (KeyError, TypeError):
        return False


async def _imagenes(session: AsyncSession, ids) -> dict[str, str | None]:
    """noticia id -> press image, in one query (never from the proposal's content)."""
    validos = set()
    for i in ids:
        try:
            validos.add(uuid.UUID(str(i)))
        except ValueError:
            continue
    if not validos:
        return {}
    filas = await session.execute(
        select(Noticia.id, Noticia.imagen_url).where(Noticia.id.in_(validos))
    )
    return {str(i): url for i, url in filas}


_CLAVES_NOTA = ("noticia_id", "medio", "titulo", "url", "publicada_at")


def _nota_resumen(n: dict) -> dict:
    return {"noticia_id": n.get("noticia_id"), "medio": n.get("fuente"),
            "titulo": n.get("titulo"), "url": n.get("url"),
            "publicada_at": _hora_la_paz(n.get("publicada_at"))}  # fmt: skip


def _recientes(notas: list) -> list:
    return sorted(notas, key=lambda n: n.get("publicada_at") or "", reverse=True)


async def bloqueos_sala(session: AsyncSession, user: Usuario, hoy: date, ahora: datetime) -> list:
    """Blockades from three origins, without waiting for validation (read only)."""
    inst = user.institucion_id
    if inst is None:
        return []
    # `listar` scopes entidad users by their unit
    clave = (inst, user.rol, user.entidad_id if user.rol == Rol.entidad else None)
    hit = _CACHE.get(clave)
    if hit and time.monotonic() - hit[0] < CACHE_BLOQUEOS_S:
        return hit[1]
    nombres = dict((await session.execute(select(Municipio.codigo_ine, Municipio.nombre))).all())
    out: list[dict] = []
    corte = ahora - timedelta(hours=24)
    _, eventos_nv = await _no_verificadas(session, inst, ahora)
    recientes = [
        e for e in await bloqueos.listar(session, user, levantados=True)
        if e.fin is None or e.fin >= corte
    ]  # fmt: skip
    # B4-01: what belongs to a closed case left everything urgent, the wall included.
    abiertos = set(
        await session.scalars(
            select(Evento.id).where(
                Evento.id.in_([e.id for e in recientes]),
                consultas.sin_caso_cerrado_sql(Evento.caso_id),
            )
        )
    )
    recientes = [e for e in recientes if e.id in abiertos]
    # the system marks of all of them in one read (the TVs poll this)
    for e, v in zip(recientes, await bloqueos.vistas(session, recientes, hoy), strict=True):
        u, notas = v["ubicacion"], v["notas"]
        out.append({
            # lat/lon null only without point AND municipality: counted, never drawn (B3-31)
            "origen": "registrado", "id": v["id"], "lat": u["lat"], "lon": u["lon"],
            "aproximado": u["aproximado"], "estado": v["estado"], "desde": v["inicio"],
            "titulo": u["texto"] or "Bloqueo sin lugar registrado", "ruta": u["ruta"],
            "km": u["km"],
            "tramo": tramo_de(e.tramo_texto),
            "municipio": nombres.get(e.municipio_ine),
            "fuente": {"tipo": "abc" if e.confirmado_abc_at else "manual",
                       "medio": notas[0]["medio"] if notas else None,
                       "noticia_id": notas[0]["noticia_id"] if notas else None,
                       "notas": len(notas)},
            "caso": v["caso"], "impacto": v["impacto"],
            # A blockade approved from the press keeps its notes, photo and synopsis
            "organizacion": v["organizacion"], "cita": notas[0]["cita"] if notas else None,
            "imagen": v["imagen"], "sinopsis": v["sinopsis"],
            "notas": [
                {**{k: n[k] for k in _CLAVES_NOTA}, "publicada_at": _hora_la_paz(n["publicada_at"])}
                for n in notas
            ],
            "sin_verificar": v["id"] in eventos_nv,
            "por_sistema": _por_sistema(e),
        })  # fmt: skip
    # A proposal has no case yet: the entity role has no scope over it.
    pend_abc = (
        []
        if user.rol == Rol.entidad
        else await _pendientes(session, inst, abc.AGENTE, abc.OBJETO_BLOQUEO)
    )
    for p in pend_abc:
        try:
            ev = p.contenido.get("evento") or {}
            if ev.get("lat") is None or ev.get("lon") is None:
                continue
            out.append({
                "origen": "abc", "id": str(p.id), "lat": ev["lat"], "lon": ev["lon"],
                "aproximado": False, "estado": ev.get("estado"), "desde": _desde(p, ev),
                "titulo": p.contenido.get("resumen"), "ruta": ev.get("ruta"), "km": None,
                "tramo": p.contenido.get("tramo"),
                "municipio": nombres.get(ev.get("municipio_ine")),
                "fuente": {"tipo": "abc", "medio": None, "noticia_id": None, "notas": 0},
                "caso": None, "impacto": None,
                "organizacion": None, "cita": None, "imagen": None, "sinopsis": None,
                "notas": [], "sin_verificar": True, "por_sistema": False,
            })  # fmt: skip
        except (AttributeError, KeyError, TypeError):
            log.warning("sala_propuesta_malformada", extra={"propuesta_id": str(p.id)})
    props = [
        p for p in ([] if user.rol == Rol.entidad else await _pendientes(
            session, inst, medios.AGENTE, medios.OBJETO))
        if _con_municipio(p)
        # B4-64: the map is of road blockades; a march the press reports stays a card on TV 2
        and p.contenido["evento"].get("tipo_evento") == bloqueos.TIPO
        and _en_pared(p, ahora)
        and (not _fuera(p) or ahora - _ultima_nota_at(p) < VIDA_FUERA)
    ]  # fmt: skip
    ministerios = await _nombres_ministerios(session)
    centros = {
        r[0]: (r[1], r[2])
        for r in await session.execute(
            select(
                Municipio.codigo_ine,
                # always inside the municipality; a centroid can fall in the neighbour (B3-65)
                func.ST_X(func.ST_PointOnSurface(Municipio.geom)),
                func.ST_Y(func.ST_PointOnSurface(Municipio.geom)),
            ).where(
                Municipio.codigo_ine.in_({p.contenido["evento"]["municipio_ine"] for p in props}),
                Municipio.geom.is_not(None),
            )
        )
    }
    por_mun: dict[str, list[Propuesta]] = {}
    for p in props:
        if (ine := p.contenido["evento"]["municipio_ine"]) in centros:
            por_mun.setdefault(ine, []).append(p)
    for ine, grupo in por_mun.items():
        lon0, lat0 = centros[ine]
        for k, p in enumerate(grupo):
            try:
                ev, notas = p.contenido["evento"], p.contenido.get("notas") or []
                lon, lat = lon0, lat0
                if len(grupo) > 1:  # ring so stacked points stay clickable
                    ang = k * 2 * math.pi / len(grupo)
                    lon, lat = (
                        lon0 + ANILLO_GRADOS * math.cos(ang),
                        lat0 + ANILLO_GRADOS * math.sin(ang),
                    )
                recientes = _recientes(notas)
                ultima = recientes[0] if recientes else {}
                out.append({
                    "origen": "medios", "id": str(p.id), "lat": lat, "lon": lon,
                    "aproximado": True, "estado": ev.get("estado"), "desde": _desde(p, ev),
                    "titulo": ev.get("resumen"), "ruta": None, "km": None, "tramo": None,
                    "municipio": nombres.get(ine),
                    "fuente": {"tipo": "medios", "medio": ultima.get("fuente"),
                               "noticia_id": ultima.get("noticia_id"), "notas": len(notas)},
                    "caso": None, "impacto": None,
                    "fuera_competencia": _fuera(p),
                    "ministerio": ministerios.get(p.contenido.get("ministerio")),
                    "organizacion": ev.get("organizacion"), "cita": ultima.get("cita"),
                    "imagen": None, "sinopsis": None,
                    "notas": [_nota_resumen(n) for n in recientes], "sin_verificar": True,
                    "por_sistema": False,
                })  # fmt: skip
            except (AttributeError, KeyError, TypeError, ValueError):
                log.warning("sala_propuesta_malformada", extra={"propuesta_id": str(p.id)})
    imgs = await _imagenes(
        session, {n["noticia_id"] for b in out for n in b["notas"][:1] if n["noticia_id"]}
    )
    for b in out:
        if b["notas"]:
            b["imagen"] = imgs.get(b["notas"][0]["noticia_id"])
    de_casos = {uuid.UUID(b["caso"]["id"]) for b in out if b["caso"]}
    detalle = await bloqueos.detalle_casos(session, de_casos)
    estados = dict(
        (await session.execute(select(Caso.id, Caso.estado).where(Caso.id.in_(de_casos)))).all()
    )
    for b in out:
        if b["caso"]:
            org, sector, desc = detalle.get(uuid.UUID(b["caso"]["id"]), (None, None, None))
            # `estado`: TV 2 words its label from it (a case under watch is not "caso activo")
            b["caso"] = {**b["caso"], "organizacion": org, "sector": sector, "descripcion": desc,
                         "estado": estados.get(uuid.UUID(b["caso"]["id"]))}  # fmt: skip
            b["organizacion"] = org
    _CACHE[clave] = (time.monotonic(), out)
    return out


async def cifras_sala(session: AsyncSession, user: Usuario) -> dict:
    """The wall's figures that other screens show too, read from the same functions: the same
    words give the same number in Hoy, the dashboard and the TVs (B4-10, B4-56)."""
    if user.institucion_id is None:
        return {"bloqueos_activos": 0, "compromisos_vencidos": 0}
    unidad = user.entidad_id if user.rol == Rol.entidad else None
    clave = ("sala_cifras", user.institucion_id, user.rol, unidad)
    return await memo(clave, CACHE_BLOQUEOS_S, lambda: _cifras(session, user))


async def _cifras(session: AsyncSession, user: Usuario) -> dict:
    # shortcut: the whole dashboard runs for one indicator (memoised there, shared with `_plazos`)
    indicadores = (await tablero.tablero(session, user, None, 4))["indicadores"]
    return {
        "bloqueos_activos": await consultas.bloqueos_activos(session, user),
        "compromisos_vencidos": indicadores["compromisos_vencidos"],
    }


_VISIBLES = (
    EstadoPropuesta.pendiente,
    EstadoPropuesta.requiere_revision,
    EstadoPropuesta.aprobada,
    EstadoPropuesta.corregida,
)


async def tarjetas_medios(session: AsyncSession, user: Usuario, ahora: datetime) -> list[dict]:
    """One card per media fact (proposal) that moved in the last 24 h, newest first (read only).

    B4-55: a fact moves when it is detected and every time a note joins it, so one that keeps
    getting notes stays on TV 2 and climbs, instead of leaving 24 h after its first note."""
    if user.institucion_id is None or user.rol == Rol.entidad:
        return []
    # every TV and control page asks for this every 30 s: one computation per 20 s, as /bloqueos
    unidad = user.entidad_id if user.rol == Rol.entidad else None
    clave = ("sala_noticias", user.institucion_id, user.rol, unidad)
    return await memo(clave, CACHE_BLOQUEOS_S, lambda: _tarjetas(session, user, ahora))


async def _tarjetas(session: AsyncSession, user: Usuario, ahora: datetime) -> list[dict]:
    corte = ahora - timedelta(hours=24)
    # Candidates: detected this week, or older with a stored note of the last 24 h (a long
    # blockade keeps taking notes for weeks); the exact cut is `_ultimo_movimiento`, below.
    con_nota_reciente = select(Noticia.evento_propuesta_id).where(
        Noticia.publicada_at >= corte, Noticia.evento_propuesta_id.is_not(None)
    )
    candidatas = await session.scalars(
        select(Propuesta)
        .where(
            Propuesta.agente == medios.AGENTE,
            Propuesta.objeto_tipo == medios.OBJETO,
            or_(
                Propuesta.created_at >= ahora - timedelta(days=7),
                Propuesta.id.in_(con_nota_reciente),
            ),
            Propuesta.estado.in_(_VISIBLES),
            Propuesta.contenido["institucion_id"].astext == str(user.institucion_id),
        )
        .order_by(Propuesta.created_at.desc())
        .limit(500)  # a cap on what is read; 50 cards leave
    )
    props = sorted(
        (
            p
            for p in candidatas
            if isinstance(p.contenido.get("evento"), dict)
            and _ultimo_movimiento(p) >= corte
            and _en_pared(p, ahora)
        ),
        key=lambda p: (_ultimo_movimiento(p), str(p.id)),
        reverse=True,
    )[:50]
    con_geom = set(
        await session.scalars(
            select(Municipio.codigo_ine).where(
                Municipio.codigo_ine.in_(
                    {p.contenido["evento"].get("municipio_ine") for p in props} - {None}
                ),
                Municipio.geom.is_not(None),
            )
        )
    )
    out: list[dict] = []
    ministerios = await _nombres_ministerios(session)
    no_verificadas, _ = await _no_verificadas(session, user.institucion_id, ahora)
    for p in props:
        try:
            ev = p.contenido["evento"]
            notas = _recientes(p.contenido.get("notas") or [])
            ultima = notas[0] if notas else {}
            out.append({
                "propuesta_id": str(p.id),
                "titulo": ultima.get("titulo") or ev.get("resumen"),
                "medio": ultima.get("fuente"),
                "publicada_at": _hora_la_paz(ultima.get("publicada_at")),
                "lugar": ev.get("lugar_texto"), "tipo_evento": ev.get("tipo_evento"),
                "estado": ev.get("estado"),
                "notas": [
                    {"noticia_id": n.get("noticia_id"), "medio": n.get("fuente"),
                     "titulo": n.get("titulo"),
                     "publicada_at": _hora_la_paz(n.get("publicada_at"))}
                    for n in notas
                ],
                # B4-64: only road blockades are points of the room's map
                "en_mapa": ev.get("tipo_evento") == bloqueos.TIPO
                and (
                    ev.get("municipio_ine") in con_geom
                    or p.estado in (EstadoPropuesta.aprobada, EstadoPropuesta.corregida)
                ),
                "fuera_competencia": _fuera(p),
                "ministerio": ministerios.get(p.contenido.get("ministerio")),
                "organizacion": ev.get("organizacion"), "imagen": None,
                "sin_verificar": _sin_verificar(p, no_verificadas),
            })  # fmt: skip
        except (AttributeError, KeyError, TypeError):
            log.warning("sala_propuesta_malformada", extra={"propuesta_id": str(p.id)})
    imgs = await _imagenes(session, {c["notas"][0]["noticia_id"] for c in out if c["notas"]})
    for c in out:
        if c["notas"]:
            c["imagen"] = imgs.get(c["notas"][0]["noticia_id"])
    return out


async def nota(session: AsyncSession, user: Usuario, noticia_id: uuid.UUID) -> dict | None:
    """Reader view of one stored note, only if its fact belongs to the user's institution."""
    if user.institucion_id is None or user.rol == Rol.entidad:
        return None
    fila = (
        await session.execute(
            select(Noticia, FuenteMedio.nombre, Propuesta)
            .join(FuenteMedio, FuenteMedio.id == Noticia.fuente_id)
            .join(Propuesta, Propuesta.id == Noticia.evento_propuesta_id)
            .where(
                Noticia.id == noticia_id,
                Propuesta.contenido["institucion_id"].astext == str(user.institucion_id),
            )
        )
    ).first()
    if fila is None:
        return None
    n, medio, p = fila
    c = p.contenido if isinstance(p.contenido, dict) else {}
    cita = next(
        (x.get("cita") for x in c.get("notas") or [] if x.get("noticia_id") == str(n.id)), None
    )
    return {
        "noticia_id": str(n.id), "titulo": n.titulo, "medio": medio, "url": n.url,
        "publicada_at": _hora_la_paz(n.publicada_at), "cuerpo": n.cuerpo or None, "cita": cita,
        "resumen": (c.get("evento") or {}).get("resumen"),
        "organizacion": (c.get("evento") or {}).get("organizacion"), "imagen": n.imagen_url,
    }  # fmt: skip


async def ficha_sala(session: AsyncSession, user: Usuario, caso_id: uuid.UUID, hoy: date):
    """Reduced case sheet for the TV: no actors, sources or people (rule 3)."""
    caso = await session.scalar(filtrar_casos(select(Caso).where(Caso.id == caso_id), user))
    if caso is None:
        return None
    municipio = caso.municipio_ine and await session.scalar(
        select(Municipio.nombre).where(Municipio.codigo_ine == caso.municipio_ine)
    )
    organizacion = await session.scalar(
        select(Organizacion.nombre_normalizado)
        .join(CasoActor, CasoActor.organizacion_id == Organizacion.id)
        .where(CasoActor.caso_id == caso.id)
        .order_by(CasoActor.rol, Organizacion.nombre_normalizado)
        .limit(1)
    )
    seguimientos = await session.scalars(
        select(Seguimiento)
        .where(Seguimiento.caso_id == caso.id)
        .order_by(Seguimiento.fecha.desc().nulls_last(), Seguimiento.created_at.desc())
        .limit(6)
    )
    plazo = func.coalesce(Compromiso.plazo_interno, Compromiso.fecha_limite)  # as Hoy and TV 3
    vencidos = await session.execute(
        select(Compromiso.texto, plazo.label("plazo"), Entidad.nombre)
        .join(Acuerdo, Acuerdo.id == Compromiso.acuerdo_id)
        .outerjoin(Entidad, Entidad.id == Compromiso.entidad_responsable_id)
        .where(
            Acuerdo.caso_id == caso.id,
            plazo < hoy,
            Compromiso.estado.in_(COMPROMISO_VENCIBLE),
            # ruling 1: nothing of a closed case is overdue, also when it stays pinned on TV 3
            consultas.sin_caso_cerrado_sql(Acuerdo.caso_id),
        )
        .order_by(plazo)
    )
    return {
        "id": str(caso.id), "codigo": caso.codigo, "titulo": caso.titulo, "fase": caso.fase,
        "estado": caso.estado, "municipio": municipio, "organizacion": organizacion,
        "seguimientos": [
            {"fecha": x.fecha and x.fecha.isoformat(), "situacion": x.situacion,
             "fase": x.fase}
            for x in seguimientos
        ],
        "compromisos_vencidos": [
            {"texto": t, "fecha_limite": f.isoformat(), "entidad": e} for t, f, e in vencidos
        ],
        "arbol_causas": _arbol_visible(caso.arbol_causas, user),
        # B4-66: the AI wrote it and nobody reviewed it: the wall marks it like the case sheet does
        "arbol_por_sistema": (await _arbol_aplicado(session, caso, user))[
            "arbol_aplicado_por_sistema"
        ],
    }  # fmt: skip


ACTIVIDAD_MAX = (
    40  # entries of the last 24 h on the agenda's ticker (B4-69: it cut at the newest 12)
)
AGENDA_DIAS = 6  # today and the next five: TV 3 has one column per day after the overdue one
CACHE_PLAZOS_S = 30
_POR_DIA = 5  # cards a day column can hold; the rest is "+N más"
_POR_VENCIDOS = 3
_CAMPOS_RIESGO = ("codigo", "titulo", "municipio", "riesgo_nivel", "delta_7d", "motivo")


def _tarjeta(i: dict, hoy: date) -> dict:
    return {
        "tipo": i["tipo"],
        "texto": i["texto"],
        "plazo": i["plazo"],
        "dias": (hoy - date.fromisoformat(i["plazo"])).days,
        "entidad": i["entidad"]["nombre"] if i["entidad"] else None,
        "caso": {"codigo": i["caso"]["codigo"], "titulo": i["caso"]["titulo"]},
    }


async def plazos_sala(session: AsyncSession, user: Usuario, hoy: date, ahora: datetime) -> dict:
    """TV 3 agenda: overdue items, the next days' deadlines, top risk and the last 24 h."""
    unidad = user.entidad_id if user.rol == Rol.entidad else None
    clave = ("plazos", user.institucion_id, user.rol, unidad, hoy)
    return await memo(clave, CACHE_PLAZOS_S, lambda: _plazos(session, user, hoy, ahora))


async def _actividad_24h(session: AsyncSession, user: Usuario, ahora: datetime) -> list[dict]:
    corte = ahora - timedelta(hours=24)
    act = [
        a
        for a in (await tablero.actividad(session, user, ACTIVIDAD_MAX))["items"]
        if datetime.fromisoformat(a["fecha"]) >= corte
    ]
    ids = {uuid.UUID(a["caso"]["id"]) for a in act}
    titulos = (
        dict((await session.execute(select(Caso.id, Caso.titulo).where(Caso.id.in_(ids)))).all())
        if ids
        else {}
    )
    return [
        {
            "tipo": a["tipo"],
            "fecha": a["fecha"],
            "texto": a["texto"],
            "caso": {
                "codigo": a["caso"]["codigo"],
                "titulo": titulos.get(uuid.UUID(a["caso"]["id"])),
            },
        }
        for a in act
    ]


async def _plazos(session: AsyncSession, user: Usuario, hoy: date, ahora: datetime) -> dict:
    fechas = [(hoy + timedelta(days=d)).isoformat() for d in range(AGENDA_DIAS)]
    por_dia: dict[str, list] = {f: [] for f in fechas}
    vencidos, riesgo, actividad = [], [], []
    if user.institucion_id is not None:
        items = (await compromisos.listar(session, user, hoy))["items"]
        vencidos = sorted(
            (i for i in items if i["situacion"] == "vencido"), key=lambda i: i["plazo"]
        )
        for i in items:
            if i["situacion"] in ("por_vencer", "en_plazo") and i["plazo"] in por_dia:
                por_dia[i["plazo"]].append(i)
        # shortcut: the whole dashboard runs for its top-risk list (memoised 30 s per institution);
        # split top_riesgo out of tablero.tablero if this endpoint ever shows up as slow.
        riesgo = (await tablero.tablero(session, user, None, 4))["top_riesgo"][:3]
        actividad = await _actividad_24h(session, user, ahora)
    return {
        "hoy": hoy.isoformat(),
        "vencidos": {
            "total": len(vencidos),
            "items": [_tarjeta(i, hoy) for i in vencidos[:_POR_VENCIDOS]],
        },
        "dias": [
            {"fecha": f, "total": len(v), "items": [_tarjeta(i, hoy) for i in v[:_POR_DIA]]}
            for f, v in por_dia.items()
        ],
        "riesgo": [{k: r[k] for k in _CAMPOS_RIESGO} for r in riesgo],
        "actividad": actividad,
    }
