"""Dashboard aggregates (sprint 4, enriched in 8b). Every figure is scoped by filtrar_casos
(project rule) and, when asked, by the case's departamento."""

from datetime import date, datetime, time, timedelta

from sqlalchemy import (
    Date,
    Numeric,
    String,
    Uuid,
    and_,
    case,
    cast,
    func,
    literal_column,
    or_,
    select,
    union_all,
)
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from app.api.alertas import _detalle, _objeto
from app.api.deps import filtrar_casos, unidades_bajo
from app.api.propuestas import filtro_bandeja
from app.core.dates import LA_PAZ, ahora, hoy_la_paz
from app.core.permissions import puede
from app.models import (
    Acuerdo,
    Alerta,
    Cargo,
    Caso,
    CasoDocumento,
    Compromiso,
    Demanda,
    Documento,
    Entidad,
    Escalamiento,
    Evento,
    Fase,
    Municipio,
    Propuesta,
    Proyecto,
    Respuesta,
    RiesgoHistorial,
    Seguimiento,
    TipoEvento,
    Usuario,
)
from app.models.alerta import TipoAlerta
from app.models.base import Rol
from app.models.cargo import TOPE, NivelCargo
from app.models.demanda import EstadoCompromiso, EstadoDemanda
from app.models.escalamiento import Aviso
from app.models.evento import EstadoEvento
from app.models.propuesta import EstadoPropuesta
from app.services import bloqueos, consultas, escalamiento, palancas
from app.services.consultas import en_conflicto_sql, validar_catalogo
from app.services.estados import COMPROMISO_VENCIBLE, DEMANDA_VENCIBLE
from app.services.prisma import atrasado, presente
from app.services.propuestas import LOTE_TIPOS
from app.services.riesgo import nivel_de, nivel_vigente, riesgo_vigente_sql

_REVISABLE = (EstadoPropuesta.pendiente, EstadoPropuesta.requiere_revision)
_TIPOS = ("pliego", "acuerdo", "conflicto")
_NIVELES = ("direccion", "viceministerio", "gabinete")
_SEMANAS_PROYECCION = 4
_PUNTOS_PROYECCION = 12

# A case's date for series and period filters: its start, else its creation day in La Paz.
_FECHA_CASO = func.coalesce(
    Caso.fecha_inicio, cast(func.timezone("America/La_Paz", Caso.created_at), Date)
)


def _lunes(d: date) -> date:
    return d - timedelta(days=d.weekday())


def _semana(col):
    return cast(func.date_trunc(literal_column("'week'"), col), Date)


def proyectar(puntos: list[tuple[int, float]], desde: int) -> list[float]:
    """Least-squares line over (x, y) points, evaluated at the next weeks, clamped to 0..1."""
    if len(puntos) < _SEMANAS_PROYECCION:
        return []
    puntos = puntos[-_PUNTOS_PROYECCION:]
    n = len(puntos)
    mx, my = sum(x for x, _ in puntos) / n, sum(y for _, y in puntos) / n
    sxx = sum((x - mx) ** 2 for x, _ in puntos)
    pendiente = sum((x - mx) * (y - my) for x, y in puntos) / sxx
    return [
        round(min(1.0, max(0.0, my + pendiente * (desde + k - mx))), 3)
        for k in range(1, _SEMANAS_PROYECCION + 1)
    ]


async def _alcance(session: AsyncSession, user: Usuario, departamento: str | None):
    """Subquery of the case ids the user may see (rule 8), narrowed to a departamento."""
    if departamento is not None:
        await validar_catalogo(session, "departamento", Municipio.departamento, departamento)
    alcance = filtrar_casos(select(Caso.id), user)
    if departamento is not None:
        alcance = alcance.join(Municipio, Municipio.codigo_ine == Caso.municipio_ine).where(
            Municipio.departamento == departamento
        )
    return alcance.scalar_subquery()


def _medidas(user: Usuario, departamento: str | None, *cols):
    """Pressure measures the user may see (rule 8: `bloqueos.alcance`, with or without a case),
    narrowed to a departamento: where the measure is or, if it has no place, where its case is."""
    stmt = bloqueos.alcance(select(*cols), user)
    if departamento is not None:
        caso, lugar, lugar_caso = aliased(Caso), aliased(Municipio), aliased(Municipio)
        stmt = (
            stmt.outerjoin(lugar, lugar.codigo_ine == Evento.municipio_ine)
            .outerjoin(caso, caso.id == Evento.caso_id)
            .outerjoin(lugar_caso, lugar_caso.codigo_ine == caso.municipio_ine)
            .where(func.coalesce(lugar.departamento, lugar_caso.departamento) == departamento)
        )
    return stmt


def _propias(user: Usuario):
    """Subquery of the unit ids an enlace answers for (his unit and below); None for the rest.
    Ruling of 12/11/2026 (B4-33, B4-46): in a shared case an enlace counts only his own points
    and escalations, as on his Compromisos list."""
    return unidades_bajo(user.entidad_id) if user.rol == Rol.entidad else None


def _de_unidad(col, propias) -> list:
    return [] if propias is None else [col.in_(propias)]


def _esc_propio(propias) -> list:
    """Escalations of points (or of answers to points) assigned to `propias`."""
    if propias is None:
        return []
    demandas = select(Demanda.id).where(Demanda.entidad_responsable_id.in_(propias))
    compromisos = select(Compromiso.id).where(Compromiso.entidad_responsable_id.in_(propias))
    respuestas = select(Respuesta.id).where(
        or_(Respuesta.demanda_id.in_(demandas), Respuesta.compromiso_id.in_(compromisos))
    )
    return [
        or_(
            and_(Escalamiento.objeto_tipo == "demanda", Escalamiento.objeto_id.in_(demandas)),
            and_(Escalamiento.objeto_tipo == "compromiso", Escalamiento.objeto_id.in_(compromisos)),
            and_(Escalamiento.objeto_tipo == "respuesta", Escalamiento.objeto_id.in_(respuestas)),
        )
    ]


def _lugar(municipio: str | None, ruta: str | None) -> str:
    """Where an event was: the municipio, with its road; the road alone when there is none.
    `ruta` is free text: a bare number («4») or already worded («Ruta 4»)."""
    via = ruta and (ruta if ruta.lower().startswith("ruta") else f"Ruta {ruta}")
    if municipio:
        return f" en {municipio}" + (f" ({via})" if via else "")
    return f" en {via}" if via else ""


def _texto_caso(tipo, origen) -> str:
    if tipo.value == "pliego" and origen.value == "codice":
        return "Pliego recibido por CÓDICE"
    if tipo.value == "conflicto" and origen.value == "manual":
        return "Conflicto registrado a mano"
    return f"{tipo.value.capitalize()} registrado"


async def actividad(
    session: AsyncSession, user: Usuario, limit: int = 8, departamento: str | None = None
) -> dict:
    """Latest entries across sources: one small ORDER BY ... LIMIT query each, merged here."""
    casos = await _alcance(session, user, departamento)
    cod = Caso.codigo
    dem_c = aliased(Demanda)
    tope = aliased(Cargo)
    consultas = [
        (
            "caso_nuevo",
            select(Caso.created_at, Caso.id, cod, Caso.tipo_origen, Caso.origen)
            .where(Caso.id.in_(casos))
            .order_by(Caso.created_at.desc()),
            lambda r: _texto_caso(r[3], r[4]),
        ),
        (
            "documento",
            select(CasoDocumento.created_at, Caso.id, cod, Documento.tipo)
            .join(Caso, Caso.id == CasoDocumento.caso_id)
            .join(Documento, Documento.id == CasoDocumento.documento_id)
            .where(Caso.id.in_(casos), Documento.tipo.in_(("pliego", "acta")))
            .order_by(CasoDocumento.created_at.desc()),
            lambda r: "Acta subida al caso" if r[3] == "acta" else "Pliego subido al caso",
        ),
        (
            "respuesta",
            select(Respuesta.created_at, Caso.id, cod, func.coalesce(Demanda.numero, dem_c.numero))
            .select_from(Respuesta)
            .outerjoin(Demanda, Demanda.id == Respuesta.demanda_id)
            .outerjoin(Compromiso, Compromiso.id == Respuesta.compromiso_id)
            .outerjoin(Acuerdo, Acuerdo.id == Compromiso.acuerdo_id)
            .outerjoin(dem_c, dem_c.id == Compromiso.demanda_id)
            .join(Caso, Caso.id == func.coalesce(Demanda.caso_id, Acuerdo.caso_id))
            .where(Caso.id.in_(casos))
            .order_by(Respuesta.created_at.desc()),
            lambda r: "Respuesta recibida" + (f" (punto {r[3]})" if r[3] else ""),
        ),
        (
            "evento",
            select(
                Evento.created_at, Caso.id, cod, TipoEvento.nombre, Evento.ruta, Municipio.nombre
            )
            .join(Caso, Caso.id == Evento.caso_id)
            .join(TipoEvento, TipoEvento.codigo == Evento.tipo_evento_id)
            .outerjoin(Municipio, Municipio.codigo_ine == Evento.municipio_ine)
            .where(Caso.id.in_(casos))
            .order_by(Evento.created_at.desc()),
            lambda r: f"{r[3]} registrado" + _lugar(r[5], r[4]),
        ),
        (
            "escalamiento",
            # At the top `cargo_id` stays the responsible one: the cargo reached is `avisados[-1]`.
            select(
                Escalamiento.ultimo_aviso_at,
                Caso.id,
                cod,
                case(
                    (
                        Escalamiento.tope_desde.is_not(None),
                        func.coalesce(tope.nombre, Cargo.nombre),
                    ),
                    else_=Cargo.nombre,
                ),
            )
            .join(Caso, Caso.id == Escalamiento.caso_id)
            .join(Cargo, Cargo.id == Escalamiento.cargo_id)
            .outerjoin(tope, tope.id == cast(Escalamiento.avisados[-1].astext, Uuid))
            .where(
                Caso.id.in_(casos),
                or_(Escalamiento.escalon > 0, Escalamiento.tope_desde.is_not(None)),
                Escalamiento.ultimo_aviso_at.is_not(None),
                *_esc_propio(_propias(user)),
            )
            .order_by(Escalamiento.ultimo_aviso_at.desc()),
            lambda r: f"Escalamiento subió a {r[3]}",
        ),
        (
            "compromiso_cumplido",
            # Compromiso has no number of its own: N is the point (demanda) it answers.
            select(Compromiso.updated_at, Caso.id, cod, dem_c.numero)
            .join(Acuerdo, Acuerdo.id == Compromiso.acuerdo_id)
            .join(Caso, Caso.id == Acuerdo.caso_id)
            .outerjoin(dem_c, dem_c.id == Compromiso.demanda_id)
            .where(Caso.id.in_(casos), Compromiso.estado == EstadoCompromiso.cumplido)
            .order_by(Compromiso.updated_at.desc()),
            lambda r: "Compromiso" + (f" {r[3]}" if r[3] else "") + " cumplido",
        ),
    ]
    filas = []
    for tipo, stmt, texto in consultas:
        for r in (await session.execute(stmt.limit(limit))).all():
            filas.append((r[0], tipo, r[1], r[2], texto(r)))
    filas.sort(key=lambda f: f[0], reverse=True)
    return {
        "items": [
            {"tipo": t, "fecha": f.isoformat(), "caso": {"id": str(i), "codigo": c}, "texto": x}
            for f, t, i, c, x in filas[:limit]
        ]
    }


async def _caso_de(session: AsyncSession, a: Alerta) -> dict | None:
    caso = (await _objeto(session, a))["caso"]
    return caso and {"id": caso["id"], "codigo": caso["codigo"]}


async def tablero(
    session: AsyncSession, user: Usuario, departamento: str | None = None, semanas: int = 13
) -> dict:
    hoy = hoy_la_paz()
    casos = await _alcance(session, user, departamento)
    activos = (Caso.id.in_(casos)) & Caso.estado.not_in(("cerrado", "vigilancia"))
    # Ruling of 12/11/2026 (B4-01): what is pending in a closed case is in no overdue, upcoming
    # or escalation figure; what is pending in a case under watch stays.
    vivos = (
        select(Caso.id).where(Caso.id.in_(casos), consultas.caso_no_cerrado_sql()).scalar_subquery()
    )
    propias = _propias(user)
    de_d = _de_unidad(Demanda.entidad_responsable_id, propias)
    de_c = _de_unidad(Compromiso.entidad_responsable_id, propias)

    indicadores = {
        "casos_activos": await session.scalar(select(func.count()).where(activos)),
        "en_vigilancia": await session.scalar(
            select(func.count()).where(Caso.id.in_(casos), Caso.estado == "vigilancia")
        ),
        "demandas_vencidas": await session.scalar(
            select(func.count()).where(
                Demanda.caso_id.in_(vivos),
                Demanda.estado.in_(DEMANDA_VENCIBLE),
                func.coalesce(Demanda.plazo_interno, Demanda.plazo) < hoy,
                *de_d,
            )
        ),
        "compromisos_vencidos": await session.scalar(
            select(func.count())
            .select_from(Compromiso)
            .join(Acuerdo, Acuerdo.id == Compromiso.acuerdo_id)
            .where(
                Acuerdo.caso_id.in_(vivos),
                Compromiso.estado.in_(COMPROMISO_VENCIBLE),
                func.coalesce(Compromiso.plazo_interno, Compromiso.fecha_limite) < hoy,
                *de_c,
            )
        ),
        "pendientes_validacion": (
            await session.scalar(
                select(func.count()).where(
                    *await filtro_bandeja(session, user),
                    Propuesta.estado.in_(_REVISABLE),
                )
            )
            if puede(user.rol, "validar")
            else None
        ),
        # What "Aprobar seleccionadas" can take; the rest is decided one by one.
        "pendientes_lote": (
            await session.scalar(
                select(func.count()).where(
                    *await filtro_bandeja(session, user, LOTE_TIPOS),
                    Propuesta.estado == EstadoPropuesta.pendiente,
                )
            )
            if puede(user.rol, "validar")
            else None
        ),
    }

    por_tipo = await session.execute(
        select(Caso.tipo_origen, func.count()).where(activos).group_by(Caso.tipo_origen)
    )

    riesgo = riesgo_vigente_sql()
    dep = func.coalesce(Municipio.departamento, "Sin departamento").label("dep")
    promedio = func.round(func.avg(riesgo).cast(Numeric), 2)
    departamentos = await session.execute(
        select(dep, func.count(), promedio)
        .select_from(Caso)
        .outerjoin(Municipio, Municipio.codigo_ine == Caso.municipio_ine)
        .where(activos)
        .group_by(dep)
        .order_by(promedio.desc().nulls_last())
    )

    # «Cumplimiento por entidad»: cumplidos + en curso + vencidos = total (review round).
    # - A point counts while it awaits an answer (en curso or vencido) and once fulfilled. A
    #   rejected one is in no column; an answered one counts by its open fulfilment commitments.
    # - A commitment counts while open, so the overdue ones of a row are the two overdue figures
    #   of its unit. Fulfilled, only an agreement's counts: a fulfilment one ends in its point
    #   turning `cumplida`, which is what counts then.
    # - Nothing pending of a closed case (B4-01); what was fulfilled there stays fulfilled.
    plazo_d = func.coalesce(Demanda.plazo_interno, Demanda.plazo)
    plazo_c = func.coalesce(Compromiso.plazo_interno, Compromiso.fecha_limite)
    d_abierta = Demanda.estado.in_(DEMANDA_VENCIBLE) & Demanda.caso_id.in_(vivos)
    d_cumplida = Demanda.estado == EstadoDemanda.cumplida
    c_abierto = Compromiso.estado.in_(COMPROMISO_VENCIBLE) & Acuerdo.caso_id.in_(vivos)
    c_cumplido = (Compromiso.estado == EstadoCompromiso.cumplido) & Acuerdo.es_cumplimiento.is_(
        False
    )
    puntos = union_all(
        select(
            Demanda.entidad_responsable_id.label("entidad"),
            d_cumplida.label("cumplido"),
            (d_abierta & (plazo_d < hoy)).label("vencido"),
        ).where(
            Demanda.caso_id.in_(casos),
            Demanda.entidad_responsable_id.is_not(None),
            or_(d_cumplida, d_abierta),
        ),
        select(Compromiso.entidad_responsable_id, c_cumplido, c_abierto & (plazo_c < hoy))
        .join(Acuerdo, Acuerdo.id == Compromiso.acuerdo_id)
        .where(
            Acuerdo.caso_id.in_(casos),
            Compromiso.entidad_responsable_id.is_not(None),
            or_(c_cumplido, c_abierto),
        ),
    ).subquery()
    propios = _de_unidad(puntos.c.entidad, propias)
    cumplimiento = await session.execute(
        select(
            Entidad.nombre,
            func.count(),
            func.count().filter(puntos.c.cumplido),
            func.count().filter(puntos.c.vencido),
        )
        .join(Entidad, Entidad.id == puntos.c.entidad)
        .where(*propios)
        .group_by(Entidad.nombre)
        .order_by(func.count().filter(puntos.c.vencido).desc(), Entidad.nombre)
    )

    alertas = [
        Alerta.destinatarios.contains([{"usuario_id": str(user.id)}]),
        Alerta.tipo != TipoAlerta.borrador_revisado,  # a unit's draft never shows here (spec)
    ]
    if departamento is not None:  # only alerts about that departamento's cases or their points
        de_demanda = select(Demanda.id).where(Demanda.caso_id.in_(casos))
        de_compromiso = (
            select(Compromiso.id)
            .join(Acuerdo, Acuerdo.id == Compromiso.acuerdo_id)
            .where(Acuerdo.caso_id.in_(casos))
        )
        # a blockade of one of those cases, or a loose one placed there (never an enlace's)
        suelto = and_(
            Evento.caso_id.is_(None),
            Evento.institucion_id == user.institucion_id,
            Municipio.departamento == departamento,
            user.rol != Rol.entidad,
        )
        de_evento = (
            select(Evento.id)
            .outerjoin(Municipio, Municipio.codigo_ine == Evento.municipio_ine)
            .where(or_(Evento.caso_id.in_(casos), suelto))
        )
        de_propuesta = select(Propuesta.id).where(
            or_(
                Propuesta.objeto_id.in_(casos),
                Propuesta.contenido["caso_id"].astext.in_(
                    select(cast(Caso.id, String)).where(Caso.id.in_(casos))
                ),
            )
        )
        alertas.append(
            or_(
                *(
                    and_(Alerta.objeto_tipo == tipo, Alerta.objeto_id.in_(ids))
                    for tipo, ids in (
                        ("caso", casos),
                        ("demanda", de_demanda),
                        ("compromiso", de_compromiso),
                        ("evento", de_evento),
                        ("aviso", select(Aviso.id).where(Aviso.caso_id.in_(casos))),
                        (
                            "seguimiento",
                            select(Seguimiento.id).where(Seguimiento.caso_id.in_(casos)),
                        ),
                        ("propuesta", de_propuesta),
                    )
                )
            )
        )
    recientes = await session.scalars(
        select(Alerta).where(*alertas).order_by(Alerta.created_at.desc()).limit(10)
    )
    nuevo = await _nuevo(session, user, casos, vivos, activos, hoy, semanas, departamento, propias)
    indicadores.update(nuevo.pop("indicadores"))
    return {
        "indicadores": indicadores,
        "casos_por_tipo": {t.value: n for t, n in por_tipo.all()},
        "riesgo_por_departamento": [
            {
                "departamento": d,
                "casos": n,
                "riesgo": float(r) if r is not None else None,
                "riesgo_nivel": nivel_de(r),
            }
            for d, n, r in departamentos.all()
        ],
        "cumplimiento_por_entidad": [
            {"entidad": e, "total": t, "cumplidos": c, "en_curso": t - c - v, "vencidos": v}
            for e, t, c, v in cumplimiento.all()
        ],
        "alertas_recientes": [
            {
                "id": str(a.id),
                "tipo": a.tipo.value,
                "objeto_tipo": a.objeto_tipo,
                "created_at": a.created_at.isoformat(),
                "caso": await _caso_de(session, a),
                "cargo": (await _detalle(session, a, user, {})).get("cargo"),
            }
            for a in recientes
        ],
        **nuevo,
    }


async def _nuevo(session, user, casos, vivos, activos, hoy, semanas, departamento, propias) -> dict:
    """Sprint 8b blocks: today, next 7 days, weekly series, projection, breakdowns, top risk."""
    ini_hoy = datetime.combine(hoy, time.min, tzinfo=LA_PAZ)
    ahora_ = ahora()
    lunes = _lunes(hoy)
    # «En 7 días» is today and the six days after, as on Hoy (B4-07): deadlines and climbs.
    en_7 = hoy + timedelta(days=6)
    riesgo = riesgo_vigente_sql()

    # --- today
    # "Today" is about arrival (created_at), not the case's own date: a pliego dated last week
    # that CÓDICE delivered this morning is new today.
    nuevos = (
        await session.execute(
            select(Caso.tipo_origen, func.count(), func.count().filter(Caso.origen == "codice"))
            .where(Caso.id.in_(casos), Caso.created_at >= ini_hoy)
            .group_by(Caso.tipo_origen)
        )
    ).all()
    casos_nuevos = {t: 0 for t in _TIPOS}
    pliegos_codice = 0
    for tipo, n, codice in nuevos:
        casos_nuevos[tipo.value] = n
        if tipo.value == "pliego":
            pliegos_codice = codice
    # «This week» by the date the weekly chart uses (its last bar), as Hoy does (B4-17).
    casos_semana = await session.scalar(
        select(func.count()).where(Caso.id.in_(casos), _FECHA_CASO.between(lunes, hoy))
    )
    # «Bloqueo activo» is the shared definition (ruling of 12/11/2026, B4-10): the same number as
    # Hoy and the TVs. Today's count is of the same measures, by the day they were registered.
    medidas = _medidas(user, departamento, func.count(Evento.id))
    bloqueos_activos = await session.scalar(medidas.where(consultas.bloqueo_activo_sql()))
    bloqueos_hoy = await session.scalar(
        medidas.where(
            Evento.created_at >= ini_hoy,
            Evento.estado != EstadoEvento.anunciado,
            Evento.fusionado_en_id.is_(None),
            consultas.sin_caso_cerrado_sql(Evento.caso_id),
        )
    )
    caso_de_respuesta = func.coalesce(Demanda.caso_id, Acuerdo.caso_id)
    respuestas = await session.scalar(
        select(func.count())
        .select_from(Respuesta)
        .outerjoin(Demanda, Demanda.id == Respuesta.demanda_id)
        .outerjoin(Compromiso, Compromiso.id == Respuesta.compromiso_id)
        .outerjoin(Acuerdo, Acuerdo.id == Compromiso.acuerdo_id)
        .where(caso_de_respuesta.in_(casos), Respuesta.created_at >= ini_hoy)
    )
    medio = await session.scalar(select(func.avg(riesgo)).where(activos))
    # The change in the week compares the same cases: those active today that had a level 7 days
    # ago. A case that came in since is in today's average and in no comparison.
    medio_mismos, previo = (
        await session.execute(
            select(func.avg(riesgo), func.avg(RiesgoHistorial.riesgo))
            .select_from(Caso)
            .join(RiesgoHistorial, RiesgoHistorial.caso_id == Caso.id)
            .where(activos, riesgo.is_not(None), RiesgoHistorial.fecha == hoy - timedelta(days=7))
        )
    ).one()
    en_conflicto = await session.scalar(select(func.count()).where(activos, en_conflicto_sql()))

    # --- plazos: open demandas / compromisos by effective deadline
    plazo_d = func.coalesce(Demanda.plazo_interno, Demanda.plazo)
    plazo_c = func.coalesce(Compromiso.plazo_interno, Compromiso.fecha_limite)
    de_d = _de_unidad(Demanda.entidad_responsable_id, propias)
    de_c = _de_unidad(Compromiso.entidad_responsable_id, propias)
    esc_propio = _esc_propio(propias)
    # What can come due is what can be overdue: the same state sets as the «vencidas» figures.
    d_abiertas = (Demanda.caso_id.in_(vivos), Demanda.estado.in_(DEMANDA_VENCIBLE), *de_d)
    c_abiertos = (Acuerdo.caso_id.in_(vivos), Compromiso.estado.in_(COMPROMISO_VENCIBLE), *de_c)
    desde_c = (
        select(func.count())
        .select_from(Compromiso)
        .join(Acuerdo, Acuerdo.id == Compromiso.acuerdo_id)
    )
    demandas_7 = await session.scalar(
        select(func.count()).where(*d_abiertas, plazo_d.between(hoy, en_7))
    )
    compromisos_7 = await session.scalar(desde_c.where(*c_abiertos, plazo_c.between(hoy, en_7)))
    compromisos_abiertos = await session.scalar(desde_c.where(*c_abiertos))
    # The first week starts today: what expired since Monday is already in «vencidas».
    fin_venc = lunes + timedelta(weeks=5)
    venc: dict[date, list[int]] = {lunes + timedelta(weeks=i): [0, 0] for i in range(5)}
    for k, plazo, extra, desde in (
        (0, plazo_d, d_abiertas, select(_semana(plazo_d), func.count())),
        (
            1,
            plazo_c,
            c_abiertos,
            select(_semana(plazo_c), func.count())
            .select_from(Compromiso)
            .join(Acuerdo, Acuerdo.id == Compromiso.acuerdo_id),
        ),
    ):
        filas = await session.execute(
            desde.where(*extra, plazo >= hoy, plazo < fin_venc).group_by(_semana(plazo))
        )
        for semana, n in filas.all():
            venc[semana][k] = n

    # --- escalations (open ones only; the next climb comes from escalamiento.proximo)
    # At the top `cargo_id` stays at the responsible cargo: `tope_desde` is what marks "gabinete";
    # one that starts at a top cargo is there too (`consultas.en_gabinete`, Hoy's rule), so the
    # three bars always add up to the figure (B4-38).
    nivel_esc = case(
        (
            or_(Escalamiento.tope_desde.is_not(None), Cargo.nivel.in_(TOPE)),
            NivelCargo.gabinete.value,
        ),
        # The entity rung (no cargo yet) sits below the tutor vice, with the direcciones.
        (Escalamiento.cargo_id.is_(None), NivelCargo.direccion.value),
        else_=cast(Cargo.nivel, String),
    )
    por_nivel, casos_por_nivel = {}, {}
    for nivel, n, n_casos in await session.execute(
        select(nivel_esc, func.count(), func.count(Escalamiento.caso_id.distinct()))
        .select_from(Escalamiento)
        .outerjoin(Cargo, Cargo.id == Escalamiento.cargo_id)
        .where(Escalamiento.caso_id.in_(vivos), Escalamiento.resuelto_at.is_(None), *esc_propio)
        .group_by(nivel_esc)
    ):
        por_nivel[nivel], casos_por_nivel[nivel] = n, n_casos
    abiertos = (
        await session.execute(
            select(Escalamiento, Caso.codigo)
            .join(Caso, Caso.id == Escalamiento.caso_id)
            .where(Escalamiento.caso_id.in_(vivos), Escalamiento.resuelto_at.is_(None), *esc_propio)
        )
    ).all()
    suben = []
    al_vice = 0
    escaleras: dict = {}  # ladders shared by start cargo: one walk, not one per escalation
    for esc, codigo in abiertos:
        dia, cargo = await escalamiento.proximo_cargo(session, esc, escaleras)
        if dia is not None and hoy <= dia <= en_7:
            suben.append(
                {"caso_id": str(esc.caso_id), "codigo": codigo, "dia": dia, "cargo": cargo.nombre}
            )
            al_vice += cargo.nivel == NivelCargo.viceministerio
    suben.sort(key=lambda s: (s["dia"], s["codigo"]))
    for s in suben:
        s["dia"] = s["dia"].isoformat()
    # «Medidas anunciadas» is the shared definition (`consultas.anunciada_sql`): the number Hoy
    # gives, with how many of them have their date behind and nobody said whether they started.
    anunciados, anunciados_pasadas = (
        await session.execute(
            _medidas(
                user,
                departamento,
                func.count(Evento.id),
                func.count(Evento.id).filter(Evento.inicio < ahora_),
            ).where(consultas.anunciada_sql(ahora_))
        )
    ).one()

    # --- weekly series (+ projection)
    primera = lunes - timedelta(weeks=semanas - 1)
    por_semana: dict[date, dict] = {
        primera + timedelta(weeks=i): {
            "pliego": 0,
            "acuerdo": 0,
            "conflicto": 0,
            "riesgo_medio": None,
        }
        for i in range(semanas)
    }
    filas = await session.execute(
        select(_semana(_FECHA_CASO), Caso.tipo_origen, func.count())
        .where(Caso.id.in_(casos), _FECHA_CASO.between(primera, hoy))
        .group_by(_semana(_FECHA_CASO), Caso.tipo_origen)
    )
    for semana, tipo, n in filas.all():
        por_semana[semana][tipo.value] = n
    filas = await session.execute(
        select(_semana(RiesgoHistorial.fecha), func.avg(RiesgoHistorial.riesgo))
        .where(RiesgoHistorial.caso_id.in_(casos), RiesgoHistorial.fecha >= primera)
        .group_by(_semana(RiesgoHistorial.fecha))
    )
    for semana, media in filas.all():
        if semana in por_semana:
            por_semana[semana]["riesgo_medio"] = round(float(media), 3)
    puntos = [
        (i, f["riesgo_medio"])
        for i, f in enumerate(por_semana.values())
        if f["riesgo_medio"] is not None
    ]
    proyeccion = [
        {
            "semana": (lunes + timedelta(weeks=k)).isoformat(),
            "riesgo_medio": v,
            "riesgo_medio_nivel": nivel_de(v),
        }
        for k, v in enumerate(proyectar(puntos, semanas - 1), 1)
    ]

    # --- breakdowns
    por_estado = await session.execute(
        select(Caso.estado, func.count()).where(Caso.id.in_(casos)).group_by(Caso.estado)
    )
    sector = func.coalesce(Caso.sector_id, "otro")
    por_sector = await session.execute(
        select(sector, func.count())
        .where(activos)
        .group_by(sector)
        .order_by(func.count().desc(), sector)
    )

    # --- top risk
    top = (
        await session.execute(
            select(Caso, riesgo, Municipio.nombre, Fase.nombre)
            .outerjoin(Municipio, Municipio.codigo_ine == Caso.municipio_ine)
            .outerjoin(Fase, Fase.codigo == Caso.fase)
            .where(activos, riesgo.is_not(None))
            .order_by(riesgo.desc(), Caso.codigo)
            .limit(6)
        )
    ).all()
    ids = [c.id for c, *_ in top]
    n_bloqueos = dict(
        (
            await session.execute(
                select(Evento.caso_id, func.count())
                .where(Evento.caso_id.in_(ids), consultas.bloqueo_activo_sql())
                .group_by(Evento.caso_id)
            )
        ).all()
    )
    vencidos: dict = {}
    for caso_col, desde in (
        (Demanda.caso_id, select(Demanda.caso_id, func.count()).where(
            Demanda.caso_id.in_(ids), Demanda.estado.in_(DEMANDA_VENCIBLE), plazo_d < hoy,
            *de_d)),
        (Acuerdo.caso_id, select(Acuerdo.caso_id, func.count()).select_from(Compromiso).join(
            Acuerdo, Acuerdo.id == Compromiso.acuerdo_id).where(
            Acuerdo.caso_id.in_(ids), Compromiso.estado.in_(COMPROMISO_VENCIBLE), plazo_c < hoy,
            *de_c)),
    ):  # fmt: skip
        for cid, n in (await session.execute(desde.group_by(caso_col))).all():
            vencidos[cid] = vencidos.get(cid, 0) + n
    escalado = dict(
        (
            await session.execute(
                select(Escalamiento.caso_id, func.coalesce(Cargo.nombre, Entidad.nombre))
                .outerjoin(Cargo, Cargo.id == Escalamiento.cargo_id)
                .outerjoin(Entidad, Entidad.id == Escalamiento.entidad_id)
                .where(
                    Escalamiento.caso_id.in_(ids), Escalamiento.resuelto_at.is_(None), *esc_propio
                )
                .order_by(Escalamiento.iniciado_at)
            )
        ).all()
    )
    hace_7 = dict(
        (
            await session.execute(
                select(RiesgoHistorial.caso_id, RiesgoHistorial.riesgo).where(
                    RiesgoHistorial.caso_id.in_(ids),
                    RiesgoHistorial.fecha == hoy - timedelta(days=7),
                )
            )
        ).all()
    )

    def motivo(c: Caso, fase: str | None) -> str:
        if n_bloqueos.get(c.id):
            n = n_bloqueos[c.id]
            return f"{n} bloqueo activo" if n == 1 else f"{n} bloqueos activos"
        if vencidos.get(c.id):
            n = vencidos[c.id]
            return f"{n} punto vencido" if n == 1 else f"{n} puntos vencidos"
        if c.id in escalado:
            return f"Escalado a {escalado[c.id]}"
        if fase:
            return f"Fase {fase}"
        return "Riesgo manual" if c.riesgo_manual is not None else "Riesgo calculado"

    inversion = await _inversion(session, user, hoy, departamento)

    return {
        "indicadores": {
            "casos_semana": casos_semana,
            "nuevos_hoy": sum(casos_nuevos.values()),
            "en_conflicto": en_conflicto,
            "bloqueos_activos": bloqueos_activos,
            "demandas_vencen_7": demandas_7,
            "compromisos_seguimiento": compromisos_abiertos,
            "escalamientos_abiertos": len(abiertos),
            "escalamientos_suben_7": len(suben),
        },
        "hoy": {
            "fecha": hoy.isoformat(),
            "casos_nuevos": casos_nuevos,
            "pliegos_codice": pliegos_codice,
            "bloqueos": bloqueos_hoy,
            "respuestas": respuestas,
            "riesgo_medio": None if medio is None else round(float(medio), 3),
            "riesgo_medio_nivel": nivel_de(medio),
            "riesgo_delta_7d": (
                None if previo is None else round(float(medio_mismos) - float(previo), 3)
            ),
        },
        "proximos_7": {
            "demandas": demandas_7,
            "compromisos": compromisos_7,
            "escalamientos_suben": len(suben),
            "al_viceministerio": al_vice,
            "eventos_anunciados": anunciados,
            "eventos_anunciados_pasadas": anunciados_pasadas,
        },
        "serie_semanal": [
            {"semana": s.isoformat(), **f, "riesgo_medio_nivel": nivel_de(f["riesgo_medio"])}
            for s, f in por_semana.items()
        ],
        "proyeccion": proyeccion,
        "vencimientos_semanas": [
            {
                "desde": max(s, hoy).isoformat(),
                "hasta": (s + timedelta(days=6)).isoformat(),
                "demandas": d,
                "compromisos": c,
            }
            for s, (d, c) in venc.items()
        ],
        "casos_por_estado": dict(por_estado.all()),
        "casos_por_sector": [{"sector": s, "n": n} for s, n in por_sector.all()],
        "escalamientos_por_nivel": {n: por_nivel.get(n, 0) for n in _NIVELES},
        # in how many cases those points are: Gabinete's is Hoy's «Escalados a Gabinete»
        "escalamientos_casos_por_nivel": {n: casos_por_nivel.get(n, 0) for n in _NIVELES},
        "suben_7": suben,
        "top_riesgo": [
            {
                "id": str(c.id),
                "codigo": c.codigo,
                "titulo": c.titulo,
                "municipio": mun,
                "estado": c.estado,
                "riesgo": round(float(r), 3),
                "riesgo_nivel": nivel_vigente(c),
                "delta_7d": round(float(r) - hace_7[c.id], 3) if c.id in hace_7 else None,
                "motivo": motivo(c, fase),
            }
            for c, r, mun, fase in top
        ],
        "inversion": inversion,
    }


async def _inversion(session, user, hoy: date, departamento: str | None) -> dict:
    """PRISMA projects are not case-scoped (as in /api/proyectos); only the departamento filters."""
    cond = [presente()]
    if departamento is not None:
        cond.append(func.coalesce(Municipio.departamento, Proyecto.departamento) == departamento)
    paralizado = Proyecto.estado == "paralizado"
    fila = (
        await session.execute(
            select(
                func.count().filter(func.coalesce(atrasado(hoy), False)),
                func.count().filter(Proyecto.estado == "ejecucion"),
                func.count().filter(paralizado),
                func.coalesce(func.sum(Proyecto.inversion_total).filter(paralizado), 0),
            )
            .select_from(Proyecto)
            .outerjoin(Municipio, Municipio.codigo_ine == Proyecto.municipio_ine)
            .where(*cond)
        )
    ).one()
    pal = await palancas.resumen(session, user, departamento=departamento)
    return {
        "fuera_de_plazo": fila[0],
        "en_ejecucion": fila[1],
        "paralizadas": fila[2],
        "inversion_paralizada": float(fila[3]),
        "palancas": pal["palancas"],
        "casos_con_palanca": pal["casos"],
        "afines": pal["afines"],
    }
