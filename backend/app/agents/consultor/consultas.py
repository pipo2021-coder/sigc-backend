"""Closed catalog of read-only queries for the consultor: the model picks a name and filters,
never SQL. Every query is scoped like the screens (filtrar_casos / bloqueos.alcance), and source
contacts only reach roles with `ver_contactos`. Nothing here writes."""

from datetime import date, datetime, time, timedelta

from sqlalchemy import and_, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.agents.consultor.schema import ESTADOS_CASO, Consulta
from app.agents.riesgo.rubrica import nivel_de
from app.api.deps import filtrar_casos, unidades_bajo
from app.core.dates import LA_PAZ, plazo_efectivo
from app.core.memo import memo
from app.core.texto import normalizar
from app.models import (
    Acuerdo,
    Cargo,
    Caso,
    CasoActor,
    Compromiso,
    Demanda,
    Entidad,
    Escalamiento,
    Evento,
    Municipio,
    Organizacion,
    Persona,
    Respuesta,
    RiesgoHistorial,
    Sector,
    Usuario,
)
from app.models.caso import RolActor
from app.models.evento import EstadoEvento
from app.services import bloqueos, compromisos, escalera, tablero, urgencias
from app.services.consultas import (
    bloqueo_activo_sql,
    caso_no_cerrado_sql,
    en_conflicto_sql,
    en_gabinete,
    literal_like,
    sin_caso_cerrado_sql,
    sin_tildes,
)
from app.services.estados import DEMANDA_ABIERTA
from app.services.riesgo import riesgo_vigente, riesgo_vigente_sql

MAX_FILAS = 15
POR_VENCER_DIAS = 2  # «por vencer» = the next 48 hours, like Hoy (urgencias)
_EV = EstadoEvento


def _iso(dt: datetime | None) -> str | None:
    return dt and dt.astimezone(LA_PAZ).isoformat()


def _r2(x) -> float | None:
    return None if x is None else round(float(x), 2)


def _cita_caso(id_, codigo) -> dict:
    return {"tipo": "caso", "id": str(id_), "codigo": codigo}


class Aviso(Exception):
    """A filter the catalogs cannot resolve (e.g. a repeated municipio name): the query returns
    no rows and this note, so the model asks instead of mixing places."""


def _resultado(
    c: Consulta, filas: list, cita=None, truncado: bool = False, total: int | None = None
) -> dict:
    """Caps the rows and cites only what is returned, once each. `total`: every matching row
    (B4-26: «15 de 40»); None when the cut hides it (only `truncado` is known)."""
    out = {"consulta": c.model_dump(mode="json"), "filas": filas[:MAX_FILAS], "citas": []}
    out["total"] = total if total is not None else (None if truncado else len(filas))
    for f in out["filas"]:
        x = cita(f) if cita else None
        if x and x not in out["citas"]:
            out["citas"].append(x)
    if truncado or len(filas) > MAX_FILAS:
        out["truncado"] = True
    return out


def _ventana(col, c: Consulta):
    """`desde`/`hasta` as La Paz days, both inclusive."""
    conds = []
    if c.desde:
        conds.append(col >= datetime.combine(c.desde, time.min, LA_PAZ))
    if c.hasta:
        conds.append(col < datetime.combine(c.hasta + timedelta(days=1), time.min, LA_PAZ))
    return conds


async def _lugar(session: AsyncSession, col, c: Consulta) -> list:
    """Place filters as INE codes. A municipio name repeated in several departments is never
    mixed: without `departamento` it raises Aviso (B4-26)."""
    conds = []
    if c.departamento:
        conds.append(
            col.in_(select(Municipio.codigo_ine).where(Municipio.departamento == c.departamento))
        )
    if c.municipio:
        stmt = select(Municipio.codigo_ine, Municipio.departamento).where(
            Municipio.nombre == c.municipio
        )
        if c.departamento:
            stmt = stmt.where(Municipio.departamento == c.departamento)
        filas = (await session.execute(stmt)).all()
        if len(deps := sorted({d for _, d in filas})) > 1:
            raise Aviso(
                f"Hay {len(deps)} municipios llamados {c.municipio} ({', '.join(deps)}): "
                "hace falta el departamento."
            )
        conds.append(col.in_([codigo for codigo, _ in filas]))
    return conds


def _del_sector(c: Consulta, col):
    """`col` (a case id column) kept to the cases of the sector, by its catalog name (B4-30)."""
    if not c.sector:
        return []
    sector = select(Sector.codigo).where(Sector.nombre == c.sector)
    return [col.in_(select(Caso.id).where(Caso.sector_id.in_(sector)))]


async def _unidades(session: AsyncSession, c: Consulta) -> set | None:
    """`unidad` resolved against the catalog of units (rule 4, B4-30): its exact name or sigla,
    with every unit below it. None without the filter; unknown or ambiguous raises Aviso."""
    if not c.unidad:
        return None
    buscado = normalizar(c.unidad.strip())
    filas = (await session.execute(select(Entidad.id, Entidad.nombre, Entidad.sigla))).all()
    hits = [i for i, n, sg in filas if buscado in (normalizar(n or ""), normalizar(sg or ""))]
    if not hits:
        raise Aviso(f"No conozco la unidad «{c.unidad}».")
    if len(hits) > 1:
        raise Aviso(f"Hay {len(hits)} unidades llamadas «{c.unidad}»: hace falta más detalle.")
    return set(await session.scalars(unidades_bajo(hits[0])))


async def _total(session: AsyncSession, stmt) -> int:
    return await session.scalar(select(func.count()).select_from(stmt.order_by(None).subquery()))


def _de_organizacion(c: Consulta):
    """Same matching as the organisations search: case- and accent-insensitive, literal."""
    patron = sin_tildes(literal_like(c.organizacion.strip()))
    return (
        select(CasoActor.caso_id)
        .join(Organizacion, Organizacion.id == CasoActor.organizacion_id)
        .where(
            CasoActor.rol == RolActor.demandante,
            or_(
                sin_tildes(Organizacion.nombre_normalizado).like(patron, escape="\\"),
                sin_tildes(func.coalesce(Organizacion.sigla, "")).like(patron, escape="\\"),
            ),
        )
    )


async def _munis(session: AsyncSession, codigos) -> dict:
    codigos = {x for x in codigos if x}
    if not codigos:
        return {}
    filas = await session.scalars(select(Municipio).where(Municipio.codigo_ine.in_(codigos)))
    return {m.codigo_ine: m for m in filas}


def _texto_cargo(cargo: Cargo | None) -> str | None:
    """Holder as plain text: never phones."""
    return cargo and " · ".join(x for x in (cargo.unidad, cargo.nombre, cargo.titular_nombre) if x)


async def _encargado(session: AsyncSession, objeto, caso: Caso, cache: dict) -> Cargo | None:
    """Same rule as urgencias: the first cargo of the ladder with a titular, else the first."""
    try:
        cadena = await escalera.encargados(session, objeto, caso.institucion_propietaria_id, cache)
    except ValueError:  # a loop in the cargo tree: no holder
        return None
    return next((x for x in cadena if x.titular_nombre), cadena[0] if cadena else None)


async def _primer_abierto(session: AsyncSession, caso_id) -> Demanda | None:
    abiertas = list(
        await session.scalars(
            select(Demanda).where(Demanda.caso_id == caso_id, Demanda.estado.in_(DEMANDA_ABIERTA))
        )
    )
    abiertas.sort(
        key=lambda d: (plazo_efectivo(d) is None, plazo_efectivo(d) or date.max, d.numero)
    )
    return abiertas[0] if abiertas else None


async def _bloqueos(session, user, c: Consulta, ahora: datetime) -> dict:
    anunciado = and_(
        Evento.estado == _EV.anunciado,
        Evento.fusionado_en_id.is_(None),
        sin_caso_cerrado_sql(Evento.caso_id),
    )
    if c.estado == "activo":  # the shared definition of every screen (B4-26, B4-10)
        cond = bloqueo_activo_sql()
    elif c.estado == "anunciado":
        cond = anunciado
    elif c.estado == "levantado":  # history: a closed case's lifted measures still happened
        cond = and_(Evento.estado == _EV.levantado, Evento.fusionado_en_id.is_(None))
    else:  # in course + announced, never of a closed case
        cond = or_(bloqueo_activo_sql(), anunciado)
    stmt = bloqueos.alcance(select(Evento), user).where(
        cond,
        *_ventana(Evento.inicio, c),
        *(await _lugar(session, Evento.municipio_ine, c)),
        *_del_sector(c, Evento.caso_id),
    )
    if c.organizacion:
        stmt = stmt.where(Evento.caso_id.in_(_de_organizacion(c)))
    total = await _total(session, stmt)
    eventos = list(
        await session.scalars(stmt.order_by(Evento.inicio.desc().nullslast()).limit(MAX_FILAS + 1))
    )
    casos = {
        k.id: k
        for k in await session.scalars(
            select(Caso).where(Caso.id.in_({e.caso_id for e in eventos}))
        )
    }
    detalle = await bloqueos.detalle_casos(session, set(casos))
    munis = await _munis(session, (e.municipio_ine for e in eventos))
    filas = []
    for e in eventos:
        k, m = casos.get(e.caso_id), munis.get(e.municipio_ine)
        # announced (future) blockades have no duration yet
        horas = (e.fin or ahora) - e.inicio if e.inicio and e.inicio <= ahora else None
        filas.append({
            "id": str(e.id),
            "codigo_caso": k and k.codigo,
            "titulo_caso": k and k.titulo,
            "donde": bloqueos.ubicacion_texto(e) or (m and m.nombre),
            "estado": e.estado.value,
            "inicio": _iso(e.inicio),
            "fin": _iso(e.fin),
            "horas": None if horas is None else _r2(horas.total_seconds() / 3600),
            "personas": e.personas_estimadas,
            "organizacion": detalle.get(e.caso_id, (None,))[0],
            "municipio": m and m.nombre,
            "municipio_ine": e.municipio_ine,
            "departamento": m and m.departamento,
        })  # fmt: skip
    return _resultado(
        c,
        filas,
        lambda f: {"tipo": "bloqueo", "id": f["id"], "codigo": f["codigo_caso"]},
        total=total,
    )


async def _casos(session, user, c: Consulta, ahora: datetime) -> dict:
    hoy = ahora.astimezone(LA_PAZ).date()
    stmt = filtrar_casos(select(Caso), user).where(
        *(await _lugar(session, Caso.municipio_ine, c)), *_del_sector(c, Caso.id)
    )
    if c.estado == "conflicto":  # state or a live conflict mark, like the panel (B4-26)
        stmt = stmt.where(en_conflicto_sql())
    elif c.estado in ESTADOS_CASO:
        stmt = stmt.where(Caso.estado == c.estado)
    if c.estado not in ("cerrado", "vigilancia"):  # asked explicitly: closed ones too
        stmt = stmt.where(Caso.estado.not_in(("cerrado", "vigilancia")))
    if c.codigo:
        stmt = stmt.where(Caso.codigo == c.codigo)
    if c.organizacion:
        stmt = stmt.where(Caso.id.in_(_de_organizacion(c)))
    orden = (riesgo_vigente_sql().desc().nullslast(), Caso.codigo)
    total = await _total(session, stmt)
    casos = list(await session.scalars(stmt.order_by(*orden).limit(MAX_FILAS + 1)))
    antes = dict(
        (
            await session.execute(
                select(RiesgoHistorial.caso_id, RiesgoHistorial.riesgo).where(
                    RiesgoHistorial.caso_id.in_([k.id for k in casos]),
                    RiesgoHistorial.fecha == hoy - timedelta(days=7),
                )
            )
        ).all()
    )
    munis, cache, filas = await _munis(session, (k.municipio_ine for k in casos)), {}, []
    for k in casos[:MAX_FILAS]:
        r, m, punto = (
            riesgo_vigente(k),
            munis.get(k.municipio_ine),
            await _primer_abierto(session, k.id),
        )
        filas.append({
            "id": str(k.id), "codigo": k.codigo, "titulo": k.titulo,
            "municipio": m and m.nombre, "municipio_ine": k.municipio_ine,
            "departamento": m and m.departamento, "estado": k.estado,
            "riesgo": _r2(r), "nivel": nivel_de(r) if r is not None else None,
            "delta_7d": _r2(r - antes[k.id]) if r is not None and k.id in antes else None,
            "lo_tiene": _texto_cargo(punto and await _encargado(session, punto, k, cache)),
        })  # fmt: skip
    cita = lambda f: _cita_caso(f["id"], f["codigo"])  # noqa: E731
    return _resultado(c, filas, cita, total=total)


async def _plazos(session, user, c: Consulta, ahora: datetime) -> dict:
    hoy = ahora.astimezone(LA_PAZ).date()
    estados = (c.estado,) if c.estado in ("vencido", "por_vencer") else ("vencido", "por_vencer")
    unidades = await _unidades(session, c)
    unidades = unidades and {str(x) for x in unidades}
    # a closed case's pendings are not urgent; a watched case's are (B4-26, B4-01)
    abiertos = {
        str(x)
        for x in await session.scalars(
            filtrar_casos(
                select(Caso.id).where(caso_no_cerrado_sql(), *_del_sector(c, Caso.id)), user
            )
        )
    }

    def situacion(i: dict) -> str | None:
        """Hoy's window (urgencias): overdue before today, «por vencer» within 48 hours."""
        if i["situacion"] in ("cerrado", "sin_plazo") or not i["plazo"]:
            return None
        plazo = date.fromisoformat(i["plazo"])
        if plazo < hoy:
            return "vencido"
        return "por_vencer" if plazo <= hoy + timedelta(days=POR_VENCER_DIAS) else None

    filas = []
    for i in (await compromisos.listar(session, user, hoy))["items"]:
        nombre = (i["entidad"] or {}).get("nombre")
        if (
            i["caso"]["id"] not in abiertos
            or situacion(i) not in estados
            or (unidades is not None and (i["entidad"] or {}).get("id") not in unidades)
            or (c.codigo and i["caso"]["codigo"] != c.codigo)
            or (c.desde and i["plazo"] < c.desde.isoformat())
            or (c.hasta and i["plazo"] > c.hasta.isoformat())
        ):
            continue
        filas.append({
            "id": i["id"], "tipo": i["tipo"], "texto": i["texto"], "plazo": i["plazo"],
            "situacion": situacion(i),
            "dias": (hoy - date.fromisoformat(i["plazo"])).days, "entidad": nombre,
            "caso_codigo": i["caso"]["codigo"], "caso_id": i["caso"]["id"],
            "caso_titulo": i["caso"]["titulo"],
        })  # fmt: skip
    return _resultado(c, filas, lambda f: _cita_caso(f["caso_id"], f["caso_codigo"]))


async def _tiempos_respuesta(session, user, c: Consulta, ahora: datetime) -> dict:
    """Same definition as the Hoy dashboard (dashboard_hoy._respuestas), per responsible unit."""
    unidades = await _unidades(session, c)
    alcance = filtrar_casos(select(Caso.id).where(*_del_sector(c, Caso.id)), user)
    desde = datetime.combine(c.desde, time.min, LA_PAZ) if c.desde else ahora - timedelta(days=30)
    hasta = datetime.combine(c.hasta + timedelta(days=1), time.min, LA_PAZ) if c.hasta else ahora
    ventana = Respuesta.created_at >= desde, Respuesta.created_at < hasta
    filas = []
    for obj, caso_col, extra in (
        (Demanda, Demanda.caso_id, ()),
        (Compromiso, Acuerdo.caso_id, ((Acuerdo, Acuerdo.id == Compromiso.acuerdo_id),)),
    ):
        stmt = select(Respuesta.created_at, obj, Entidad.nombre, Caso.id, Caso.codigo).join(
            obj, obj.id == (Respuesta.demanda_id if obj is Demanda else Respuesta.compromiso_id)
        )
        for tabla, on in extra:
            stmt = stmt.join(tabla, on)
        stmt = stmt.join(Caso, Caso.id == caso_col).outerjoin(
            Entidad, Entidad.id == obj.entidad_responsable_id
        )
        filas += (await session.execute(stmt.where(caso_col.in_(alcance), *ventana))).all()
    grupos: dict[str, list] = {}
    for creada, obj, nombre, caso_id, codigo in filas:
        if obj.asignado_at is None or (
            unidades is not None and obj.entidad_responsable_id not in unidades
        ):
            continue
        grupos.setdefault(nombre or "Sin unidad", []).append((creada, obj, (caso_id, codigo)))

    def _fila(entidad: str, resp: list) -> dict:
        dias = [(cr - o.asignado_at).total_seconds() / 86400 for cr, o, _ in resp]
        lims = [(cr, plazo_efectivo(o)) for cr, o, _ in resp if plazo_efectivo(o) is not None]
        ok = sum(cr.astimezone(LA_PAZ).date() <= lim for cr, lim in lims)
        casos = sorted({k for *_, k in resp}, key=lambda k: k[1])
        return {
            "entidad": entidad, "respuestas": len(resp),
            "dias_promedio": _r2(sum(dias) / len(dias)) if dias else None,
            "en_plazo_pct": _r2(100 * ok / len(lims)) if lims else None,
            # the cases behind the figure (B4-30), the first MAX_FILAS
            "casos": [_cita_caso(i, codigo) for i, codigo in casos[:MAX_FILAS]],
        }  # fmt: skip

    por_unidad = sorted((_fila(e, r) for e, r in grupos.items()), key=lambda f: -f["respuestas"])
    out = _resultado(c, [_fila("Total", [x for r in grupos.values() for x in r]), *por_unidad])
    out["citas"] = list({x["id"]: x for f in out["filas"] for x in f["casos"]}.values())
    return out


async def _escalamientos(session, user, c: Consulta, ahora: datetime) -> dict:
    """Open escalations of the visible, not closed cases, oldest first (design §5); the ones at
    Jefatura de Gabinete follow services/consultas.en_gabinete. Never decisions (removed 11/11)."""
    unidades = await _unidades(session, c)
    casos = filtrar_casos(
        select(Caso.id).where(
            caso_no_cerrado_sql(),
            *(await _lugar(session, Caso.municipio_ine, c)),
            *_del_sector(c, Caso.id),
        ),
        user,
    )
    if c.codigo:
        casos = casos.where(Caso.codigo == c.codigo)
    if c.organizacion:
        casos = casos.where(Caso.id.in_(_de_organizacion(c)))
    stmt = (
        select(Escalamiento, Caso, Cargo)
        .join(Caso, Caso.id == Escalamiento.caso_id)
        .outerjoin(Cargo, Cargo.id == Escalamiento.cargo_id)
        .where(
            Escalamiento.resuelto_at.is_(None),
            Escalamiento.caso_id.in_(casos),
            *_ventana(Escalamiento.iniciado_at, c),
        )
    )
    if unidades is not None:  # the unit that holds the escalated point or commitment
        stmt = stmt.where(
            or_(
                Escalamiento.entidad_id.in_(unidades),
                Escalamiento.objeto_id.in_(
                    select(Demanda.id).where(Demanda.entidad_responsable_id.in_(unidades))
                ),
                Escalamiento.objeto_id.in_(
                    select(Compromiso.id).where(Compromiso.entidad_responsable_id.in_(unidades))
                ),
            )
        )
    total = await _total(session, stmt)
    filas_db = (
        await session.execute(stmt.order_by(Escalamiento.iniciado_at).limit(MAX_FILAS))
    ).all()
    gabinete = set(
        await session.scalars(
            en_gabinete(select(Escalamiento.id)).where(
                Escalamiento.id.in_([x.id for x, *_ in filas_db])
            )
        )
    )
    filas = [
        {
            "id": str(x.id), "caso_id": str(k.id), "caso_codigo": k.codigo,
            "caso_titulo": k.titulo, "motivo": x.motivo.value, "objeto": x.objeto_tipo,
            "escalon": x.escalon, "ahora_en": _texto_cargo(cargo),
            "en_gabinete": x.id in gabinete, "desde": _iso(x.iniciado_at),
            "dias": (ahora - x.iniciado_at).days,
        }
        for x, k, cargo in filas_db
    ]  # fmt: skip
    return _resultado(c, filas, lambda f: _cita_caso(f["caso_id"], f["caso_codigo"]), total=total)


async def _caso(session, user, c: Consulta, ahora: datetime) -> dict:
    caso = c.codigo and await session.scalar(
        filtrar_casos(select(Caso), user).where(Caso.codigo == c.codigo)
    )
    if not caso:
        return _resultado(c, [])
    puntos = list(
        await session.scalars(
            select(Demanda).where(Demanda.caso_id == caso.id).order_by(Demanda.numero)
        )
    )
    respondidas = await urgencias.respondidos(session, puntos)  # the rule Hoy uses
    eventos = await session.scalars(
        bloqueos.alcance(select(Evento), user)
        .where(Evento.caso_id == caso.id, Evento.fusionado_en_id.is_(None))
        .order_by(Evento.inicio.desc().nullslast())
    )
    actores = await session.execute(
        select(CasoActor.rol, Organizacion.nombre_normalizado, Persona.nombre)
        .outerjoin(Organizacion, Organizacion.id == CasoActor.organizacion_id)
        .outerjoin(Persona, Persona.id == CasoActor.persona_id)
        .where(CasoActor.caso_id == caso.id)
    )
    cache, m = {}, (await _munis(session, [caso.municipio_ine])).get(caso.municipio_ine)
    abiertos = [d for d in puntos if d.estado in DEMANDA_ABIERTA]
    abiertos.sort(
        key=lambda d: (plazo_efectivo(d) is None, plazo_efectivo(d) or date.max, d.numero)
    )
    holders = {d.id: await _encargado(session, d, caso, cache) for d in abiertos}
    titular = holders.get(abiertos[0].id) if abiertos else None
    lo_tiene = titular and {
        "unidad": titular.unidad,
        "cargo": titular.nombre,
        "titular": titular.titular_nombre,
    }
    r = riesgo_vigente(caso)
    fila = {
        "id": str(caso.id), "codigo": caso.codigo, "titulo": caso.titulo, "estado": caso.estado,
        "fase": caso.fase, "municipio": m and m.nombre, "departamento": m and m.departamento,
        "riesgo": _r2(r), "nivel": nivel_de(r) if r is not None else None,
        "puntos": [
            {"numero": d.numero, "texto": d.texto, "estado": d.estado.value,
             "plazo": (p := plazo_efectivo(d)) and p.isoformat(), "respondido": d.id in respondidas,
             "lo_tiene": _texto_cargo(holders.get(d.id))}
            for d in puntos
        ],
        "eventos": [
            {"tipo": e.tipo_evento_id, "estado": e.estado.value, "inicio": _iso(e.inicio),
             "fin": _iso(e.fin), "donde": bloqueos.ubicacion_texto(e)}
            for e in eventos
        ][:MAX_FILAS],
        "actores": [{"rol": rol.value, "organizacion": o, "persona": p} for rol, o, p in actores],
        "lo_tiene": lo_tiene,
    }  # fmt: skip
    return _resultado(c, [fila], lambda f: _cita_caso(f["id"], f["codigo"]))


async def _ayer(session, user, c: Consulta, ahora: datetime) -> dict:
    items = (await tablero.actividad(session, user, MAX_FILAS + 1))["items"]
    filas = [i for i in items if datetime.fromisoformat(i["fecha"]) >= ahora - timedelta(hours=24)]
    return _resultado(
        c,
        filas,
        lambda f: f["caso"] and _cita_caso(f["caso"]["id"], f["caso"]["codigo"]),
        truncado=len(filas) > MAX_FILAS,
    )


_CATALOGO = {
    "bloqueos": _bloqueos,
    "casos": _casos,
    "plazos": _plazos,
    "tiempos_respuesta": _tiempos_respuesta,
    "caso": _caso,
    "ayer": _ayer,
    "escalamientos": _escalamientos,
}


async def ejecutar(session: AsyncSession, user: Usuario, c: Consulta, ahora: datetime) -> dict:
    try:
        return await _CATALOGO[c.nombre](session, user, c, ahora)
    except Aviso as e:
        return _resultado(c, []) | {"aviso": str(e)}


async def _catalogos(session: AsyncSession) -> dict:
    deps = await session.scalars(
        select(Municipio.departamento).distinct().order_by(Municipio.departamento)
    )
    munis = await session.scalars(select(Municipio.nombre).distinct().order_by(Municipio.nombre))
    sectores = await session.scalars(select(Sector.nombre).order_by(Sector.orden, Sector.nombre))
    return {"departamentos": list(deps), "municipios": list(munis), "sectores": list(sectores)}


async def contexto_catalogos(session: AsyncSession) -> dict:
    """Closed lists the Plan validators check `departamento`/`municipio`/`sector` against."""
    return await memo(("consultor_catalogos",), 3600, lambda: _catalogos(session))
