"""The authority's tabbed Hoy dashboard: blocks built on top of the 48 h urgencias list."""

from datetime import date, datetime, time, timedelta

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.agents.riesgo.rubrica import nivel_de
from app.api.deps import filtrar_casos
from app.core.dates import LA_PAZ
from app.core.memo import memo
from app.models import (
    Acuerdo,
    Caso,
    Compromiso,
    Demanda,
    Entidad,
    Evento,
    Municipio,
    Respuesta,
    Usuario,
)
from app.models.base import Rol
from app.models.evento import EstadoEvento
from app.services import bloqueos, cifras_diarias, compromisos, consultas, tablero, urgencias
from app.services.riesgo import riesgo_vigente_sql
from app.services.riesgo_caso import ALTOS

CACHE_S = 60
_ACTIVOS = consultas.EVENTO_EN_CURSO


def _prom(valores: list[float]) -> float | None:
    return round(sum(valores) / len(valores), 1) if valores else None


def _bloqueos_base(user: Usuario, *cols):
    """Non-merged pressure measures of any type in the user's scope, like the urgencias list."""
    return bloqueos.alcance(select(*cols), user).where(Evento.fusionado_en_id.is_(None))


async def _bloqueos(session: AsyncSession, user: Usuario, urg: dict, ahora: datetime) -> dict:
    hoy = ahora.astimezone(LA_PAZ).date()
    activos = [i for i in urg["items"] if i["tipo"] == "bloqueo_activo"]
    # One set for the figure, the cards and the phrase (B4-04): the agenda's announced
    # measures plus the rest of the week's.
    anunciados = [i for i in urg["items"] if i["tipo"] == "medida_anunciada"]
    anunciados += urg["anunciados_semana"]
    horas = [
        ((ahora - datetime.fromisoformat(i["desde"])).total_seconds() / 3600, i)
        for i in activos
        if i["desde"]
    ]
    personas = [i["afecta"]["personas"] for i in activos if i["afecta"]["personas"] is not None]
    proyectos = {p["nombre"]: p["monto"] or 0.0 for i in activos for p in i["afecta"]["proyectos"]}
    mas_largo = max(horas, key=lambda h: h[0], default=None)

    ayer_fin = datetime.combine(hoy - timedelta(days=1), time.max, LA_PAZ)
    activos_ayer = await session.scalar(
        _bloqueos_base(user, func.count(Evento.id)).where(
            Evento.estado != EstadoEvento.anunciado,
            # without a start hour, since it was registered: else it is a «+1» for ever (B4-05)
            func.coalesce(Evento.inicio, Evento.created_at) <= ayer_fin,
            (Evento.fin.is_(None)) | (Evento.fin >= ayer_fin),
            consultas.sin_caso_cerrado_sql(Evento.caso_id),
        )
    )
    lunes = datetime.combine(hoy - timedelta(days=hoy.weekday()), time.min, LA_PAZ)
    levantados = (
        await session.execute(
            _bloqueos_base(user, Evento.inicio, Evento.fin).where(
                Evento.estado == EstadoEvento.levantado, Evento.fin >= lunes
            )
        )
    ).all()
    duracion_lev = [(fin - ini).total_seconds() / 3600 for ini, fin in levantados if ini and fin]

    dep_col = func.coalesce(Municipio.departamento, "Sin departamento")
    filas = (
        await session.execute(
            bloqueos.alcance(
                select(
                    dep_col,
                    Evento.estado,
                    func.count(Evento.id),
                )
                .select_from(Evento)
                .outerjoin(Municipio, Municipio.codigo_ine == Evento.municipio_ine),
                user,
            )
            .where(
                # every active one, however old; the 30-day cut is for the lifted ones (B4-05)
                consultas.bloqueo_activo_sql()
                | (
                    Evento.fusionado_en_id.is_(None)
                    & (Evento.estado == EstadoEvento.levantado)
                    & (Evento.inicio >= ahora - timedelta(days=30))
                )
            )
            .group_by(dep_col, Evento.estado)
        )
    ).all()
    deps: dict[str, dict] = {}
    for dep, estado, n in filas:
        d = deps.setdefault(dep, {"departamento": dep, "activos": 0, "levantados": 0})
        d["levantados" if estado == EstadoEvento.levantado else "activos"] += n

    return {
        "activos": len(activos),
        "activos_ayer": activos_ayer or 0,
        "personas": sum(personas) if personas else None,
        "horas_promedio": _prom([h for h, _ in horas]),
        "mas_largo": (
            {"texto": mas_largo[1]["donde"]["texto"], "horas": round(mas_largo[0], 1)}
            if mas_largo
            else None
        ),
        "anunciados_7": len(anunciados),
        "levantados_semana": len(levantados),
        "levantados_horas_promedio": _prom(duracion_lev),
        "proyectos": len(proyectos),
        "proyectos_monto": float(sum(proyectos.values())),
        "por_departamento": sorted(
            deps.values(), key=lambda d: d["activos"] + d["levantados"], reverse=True
        ),
        "duraciones": [
            {
                "id": i["id"].split(":", 1)[1],
                "texto": i["donde"]["texto"],
                "desde": i["desde"],  # None: no start hour, listed last without a stopwatch
                "otro_ministerio": i["severidad"] == "otro",
            }
            for i in (
                *(i for _, i in sorted(horas, key=lambda h: h[0], reverse=True)),
                *(i for i in activos if not i["desde"]),
            )
        ],
    }


async def _casos(
    session: AsyncSession, user: Usuario, urg: dict, tab: dict, ahora: datetime
) -> dict:
    hoy = ahora.astimezone(LA_PAZ).date()
    alcance = filtrar_casos(select(Caso.id), user).scalar_subquery()
    activo = Caso.estado.not_in(("cerrado", "vigilancia"))
    lunes = datetime.combine(hoy - timedelta(days=hoy.weekday()), time.min, LA_PAZ)
    filas = (
        await session.execute(
            select(Caso.id, riesgo_vigente_sql(), tablero._FECHA_CASO).where(
                Caso.id.in_(alcance), activo
            )
        )
    ).all()
    # «New this week» by the date the weekly chart uses, and against the same days of the
    # week before: a whole week against one in course reads «baja» every Monday (B4-17).
    fecha, lunes_d = tablero._FECHA_CASO, lunes.date()
    nuevos = await session.scalar(
        select(func.count()).where(Caso.id.in_(alcance), fecha.between(lunes_d, hoy))
    )
    nuevos_ant = await session.scalar(
        select(func.count()).where(
            Caso.id.in_(alcance),
            fecha.between(lunes_d - timedelta(days=7), hoy - timedelta(days=7)),
        )
    )
    # shortcut: caso has no close date; updated_at is the last change
    cerrados = Caso.estado == "cerrado", Caso.updated_at >= ahora - timedelta(days=30)
    cerrados_30 = await session.scalar(select(func.count()).where(Caso.id.in_(alcance), *cerrados))
    con_acta = await session.scalar(
        select(func.count()).where(
            Caso.id.in_(alcance),
            *cerrados,
            select(Acuerdo.id).where(Acuerdo.caso_id == Caso.id).exists(),
        )
    )
    edades = [(hoy - f).days for _, _, f in filas]
    return {
        "activos": tab["indicadores"]["casos_activos"],
        "nuevos_semana": nuevos or 0,
        "nuevos_semana_anterior": nuevos_ant or 0,
        "en_conflicto": tab["indicadores"]["en_conflicto"],
        "riesgo_alto": sum(r is not None and nivel_de(float(r)) in ALTOS for _, r, _ in filas),
        "subieron_hoy": sum(i["tipo"] == "riesgo_subio" for i in urg["items"]),
        "riesgo_medio": tab["hoy"]["riesgo_medio"],
        "riesgo_medio_nivel": tab["hoy"]["riesgo_medio_nivel"],
        "riesgo_delta_7d": tab["hoy"]["riesgo_delta_7d"],
        "edad_promedio_dias": round(sum(edades) / len(edades)) if edades else None,
        "cerrados_30": cerrados_30 or 0,
        "cerrados_30_con_acta": con_acta or 0,
        "por_departamento": tab["riesgo_por_departamento"],
        "por_estado": tab["casos_por_estado"],
        "serie_semanal": tab["serie_semanal"],
    }


async def _respuestas(
    session: AsyncSession, user: Usuario, desde: datetime, hasta: datetime
) -> tuple[float | None, int | None]:
    """Mean days from assignment to response, and % of responses within the deadline."""
    alcance = filtrar_casos(select(Caso.id), user).scalar_subquery()
    cols = (Respuesta.created_at, Demanda.asignado_at, Demanda.plazo_interno, Demanda.plazo)
    ventana = Respuesta.created_at >= desde, Respuesta.created_at < hasta
    filas = (
        await session.execute(
            select(*cols)
            .join(Demanda, Demanda.id == Respuesta.demanda_id)
            .where(Demanda.caso_id.in_(alcance), *ventana)
        )
    ).all()
    filas += (
        await session.execute(
            select(
                Respuesta.created_at,
                Compromiso.asignado_at,
                Compromiso.plazo_interno,
                Compromiso.fecha_limite,
            )
            .join(Compromiso, Compromiso.id == Respuesta.compromiso_id)
            .join(Acuerdo, Acuerdo.id == Compromiso.acuerdo_id)
            .where(Acuerdo.caso_id.in_(alcance), *ventana)
        )
    ).all()
    filas = [f for f in filas if f[1] is not None]
    dias = _prom([(c - a).total_seconds() / 86400 for c, a, _, _ in filas])
    con_plazo = [(c, i or p) for c, _, i, p in filas if (i or p) is not None]
    en_plazo = sum(c.astimezone(LA_PAZ).date() <= lim for c, lim in con_plazo)
    return dias, round(100 * en_plazo / len(con_plazo)) if con_plazo else None


async def _plazos(
    session: AsyncSession, user: Usuario, urg: dict, tab: dict, ahora: datetime
) -> dict:
    hoy = ahora.astimezone(LA_PAZ).date()
    items = urg["items"]
    por_vencer = [i for i in items if i["tipo"].endswith("_por_vencer")]
    hoy_n = sum(i["banda"] == "ahora" for i in por_vencer)
    manana = sum(i["banda"] == "manana" for i in por_vencer)
    pasado = sum(i["banda"] == "pasado" for i in por_vencer)
    escalados = [i for i in items if i["tipo"] == "escalado_en_gabinete"]
    edades = [
        (ahora - datetime.fromisoformat((i["quien_lo_tiene"] or {}).get("desde") or i["cuando"]))
        for i in escalados
    ]
    todos = (await compromisos.listar(session, user, hoy))["items"]
    vencidos = sorted((i for i in todos if i["situacion"] == "vencido"), key=lambda i: i["plazo"])
    # Seven days are today and the next six, over the same items «vencen en 48 h» counts:
    # every open one, also the unfulfilled (B4-07).
    semana = [
        i["tipo"]
        for i in todos
        if i["situacion"] in ("por_vencer", "en_plazo")
        and i["plazo"]
        and hoy <= date.fromisoformat(i["plazo"]) < hoy + timedelta(days=7)
    ]
    # Bars from the very list the figure counts (B4-06): by unit id, the point without a unit
    # and the promises included, named as the Resumen tab names them.
    por_unidad: dict = {}
    for i in vencidos:
        clave = i["entidad"]["id"] if i["entidad"] else None
        por_unidad[clave] = por_unidad.get(clave, 0) + 1
    entidades = {
        str(e.id): e
        for e in await session.scalars(
            select(Entidad).where(Entidad.id.in_([k for k in por_unidad if k]))
        )
    }
    # shortcut: "a week ago" counts items still overdue today, ignoring those answered since
    hace_semana = (hoy - timedelta(days=7)).isoformat()
    dias, en_plazo = await _respuestas(session, user, ahora - timedelta(days=30), ahora)
    dias_ant, en_plazo_ant = await _respuestas(
        session, user, ahora - timedelta(days=60), ahora - timedelta(days=30)
    )
    return {
        "escalados_gabinete": await consultas.escalados_gabinete(session, user),
        "escalado_mas_viejo_dias": max((e.days for e in edades), default=None),
        "vencidos": len(vencidos),
        "vencidos_puntos": sum(i["tipo"] == "demanda" for i in vencidos),
        "vencidos_promesas": sum(i["tipo"] == "compromiso" for i in vencidos),
        "vencidos_delta_semana": len(vencidos) - sum(i["plazo"] < hace_semana for i in vencidos),
        "vencen_48h": hoy_n + manana + pasado,
        "vencen_hoy": hoy_n,
        "vencen_manana": manana,
        "vencen_pasado": pasado,
        "vencen_7": len(semana),
        "vencen_7_puntos": semana.count("demanda"),
        "vencen_7_promesas": semana.count("compromiso"),
        "dias_respuesta": dias,
        "dias_respuesta_mes_anterior": dias_ant,
        "en_plazo_pct": en_plazo,
        "en_plazo_pct_mes_anterior": en_plazo_ant,
        "por_unidad": sorted(
            (
                {"entidad": cifras_diarias._unidad(entidades.get(k)), "vencidos": n}
                for k, n in por_unidad.items()
            ),
            key=lambda e: (-e["vencidos"], e["entidad"]),
        ),
        "vencimientos_semanas": tab["vencimientos_semanas"],
        "vencidos_lista": [
            {
                "id": i["id"],
                "tipo": i["tipo"],
                "texto": i["texto"],
                "caso": i["caso"],
                "entidad": i["entidad"],
                "plazo": i["plazo"],
                "dias": (hoy - date.fromisoformat(i["plazo"])).days,
            }
            for i in vencidos[:8]
        ],
        "hoy": [i for i in por_vencer if i["banda"] == "ahora"],
        "manana": [i for i in items if i["banda"] == "manana"],
        "pasado": [i for i in items if i["banda"] == "pasado"],
    }


async def _armar(session: AsyncSession, user: Usuario, ahora: datetime) -> dict:
    urg = await urgencias.armar(session, user, ahora)
    tab = await tablero.tablero(session, user, None, 13)
    bloqueos_ = await _bloqueos(session, user, urg, ahora)
    casos = await _casos(session, user, urg, tab, ahora)
    plazos = await _plazos(session, user, urg, tab, ahora)
    return {
        "hasta": urg["hasta"],
        "frase": urg["frase"],
        "bloqueos": bloqueos_,
        "casos": casos,
        "plazos": plazos,
        "ayer": urg["ayer"],
        "observacion": urg["observacion"],
    }


async def armar(session: AsyncSession, user: Usuario, ahora: datetime) -> dict:
    hoy = ahora.astimezone(LA_PAZ).date()
    unidad = user.entidad_id if user.rol == Rol.entidad else None
    clave = ("dashboard_hoy", user.institucion_id, user.rol, unidad, hoy)
    return await memo(clave, CACHE_S, lambda: _armar(session, user, ahora))
