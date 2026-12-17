"""The single list of what bursts or expires in the next 48 hours, for one institution."""

import hashlib
import logging
import uuid
from datetime import date, datetime, time, timedelta

from sqlalchemy import and_, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.agents.riesgo.rubrica import nivel_de
from app.api.deps import filtrar_casos
from app.core.config import settings
from app.core.dates import LA_PAZ, plazo_efectivo
from app.core.memo import memo
from app.models import (
    Acuerdo,
    Cargo,
    Caso,
    CasoActor,
    Compromiso,
    Demanda,
    Escalamiento,
    Evento,
    Municipio,
    Organizacion,
    Persona,
    Proyecto,
    RecomendacionCaso,
    Respuesta,
    RiesgoHistorial,
    Seguimiento,
    Usuario,
)
from app.models.base import Calidad, Origen, Rol
from app.models.caso import RolActor
from app.models.demanda import EstadoCompromiso, EstadoDemanda
from app.models.evento import EstadoEvento, TipoDialogo
from app.services import bloqueos, compromisos, consultas, parecidos, respuestas
from app.services.estados import DEMANDA_VENCIBLE
from app.services.riesgo import riesgo_vigente
from app.services.riesgo_caso import ALTOS

CACHE_S = 60
VENTANA = timedelta(hours=48)
OBSERVACION_DIAS = 7
VE_CONTACTOS = (Rol.autoridad, Rol.analista, Rol.admin)
_ACTIVOS = consultas.EVENTO_EN_CURSO
_SEVERIDAD = {"rojo": 0, "naranja": 1, "otro": 2}
_PLAZOS = {"hoy": " (hoy)", "48 h": " (en 48 h)", "esta semana": " (esta semana)"}
_NUMEROS = ["cero", "un", "dos", "tres", "cuatro", "cinco", "seis", "siete", "ocho", "nueve"]

log = logging.getLogger("sigc.services.urgencias")


def _dt(valor) -> datetime:
    if isinstance(valor, datetime):
        return valor
    return datetime.combine(valor, time.min, LA_PAZ)


def _iso(valor) -> str | None:
    return valor.isoformat() if valor else None


def _n(cantidad: int, singular: str, plural: str, fem: bool = False) -> str:
    palabra = _NUMEROS[cantidad] if cantidad < len(_NUMEROS) else str(cantidad)
    if cantidad == 1 and fem:
        palabra = "una"
    return f"{palabra} {singular if cantidad == 1 else plural}"


def banda_de(item: dict, ahora: datetime) -> str:
    """Band of the 48 h line an item belongs to."""
    tipo = item["tipo"]
    if tipo in ("bloqueo_activo", "riesgo_subio", "escalado_en_gabinete"):
        return "ahora"
    if tipo == "medida_anunciada":
        # Its date passed and nobody said whether it started: the question is for now (B4-13).
        return "ahora" if datetime.fromisoformat(item["cuando"]) < ahora else "luego"
    cuando = item["cuando"]
    cuando = date.fromisoformat(cuando[:10])
    dias = (cuando - ahora.astimezone(LA_PAZ).date()).days
    if tipo.endswith("_vencido") or dias < 0:
        return "vencido"
    return ("ahora", "manana", "pasado")[min(dias, 2)]


def tenencia(objeto: Demanda | Compromiso | None, escalamiento: Escalamiento | None) -> dict:
    """Since when the holder has it: the escalation reaching the top, else the assignment."""
    if escalamiento is not None and escalamiento.tope_desde is not None:
        return {"desde": _iso(escalamiento.tope_desde)}
    return {"desde": _iso(getattr(objeto, "asignado_at", None))}


def frase(
    items: list[dict], observacion: list[dict], gabinete: int = 0, anunciadas_semana: int = 0
) -> str:
    """`gabinete`: consultas.escalados_gabinete, the figure the tablero and the report show.
    `anunciadas_semana`: the week's announced measures outside the 48 h agenda, so the phrase
    counts what the «anunciados en 7 días» figure counts (B4-04)."""
    bloqueos_ = [i for i in items if i["tipo"] == "bloqueo_activo"]
    resto = [i for i in items if i not in bloqueos_]
    b = len(bloqueos_)
    if b:
        munis = {
            (i["donde"] or {}).get("municipio") or (i["caso"] or {}).get("municipio")
            for i in bloqueos_
        }
        munis.discard(None)
        donde = f" en {munis.copy().pop()}" if b == 1 and len(munis) == 1 else ""
        b_txt = f"{_n(b, 'bloqueo', 'bloqueos')}{donde}"
        txt = f"Hoy hay {b_txt}."
    else:
        txt = "Hoy no hay bloqueos activos."
    if not resto and not gabinete and not anunciadas_semana:
        return txt + (
            " Nada más urge en 48 horas."
            if b
            else " Nada vence ni estalla en las próximas 48 horas."
        )
    tipos = [i["tipo"] for i in resto]
    anun = sum(i["tipo"] == "medida_anunciada" for i in resto) + anunciadas_semana
    riesgo = sum(i["tipo"] == "riesgo_subio" for i in resto)
    partes = []
    p, k = tipos.count("punto_vencido"), tipos.count("compromiso_vencido")
    if p or k:  # a point is not a promise (B4-16): each by its name
        adjetivo = "vencidos" if p and k else "vencido" if p == 1 else "vencidos" if p else None
        adjetivo = adjetivo or ("vencida" if k == 1 else "vencidas")
        partes.append(f"{_puntos_y_promesas(p, k)} {adjetivo}")
    p, k = tipos.count("punto_por_vencer"), tipos.count("compromiso_por_vencer")
    if p or k:
        verbo = "vence" if p + k == 1 else "vencen"
        partes.append(f"{_puntos_y_promesas(p, k)} {verbo} en 48 horas")
    if anun:
        partes.append(_n(anun, "medida anunciada", "medidas anunciadas", fem=True))
    if riesgo:
        partes.append(f"el riesgo subió en {_n(riesgo, 'caso', 'casos')}")
    if gabinete:
        partes.append(f"{_n(gabinete, 'caso escalado', 'casos escalados')} a Jefatura de Gabinete")
    return f"{txt} Además: {', '.join(partes)}."


def _puntos_y_promesas(puntos: int, promesas: int) -> str:
    partes = [_n(puntos, "punto", "puntos")] if puntos else []
    if promesas:
        partes.append(_n(promesas, "promesa", "promesas", fem=True))
    return " y ".join(partes)


def _otro_ministerio(e: Evento) -> bool:
    return any(isinstance(f, dict) and f.get("ministerio") for f in (e.fuentes or []))


def _texto_plazo(plazo: date, hoy: date) -> str:
    dias = (plazo - hoy).days
    if dias < 0:
        return f"venció hace {_n(-dias, 'día', 'días')}"
    return ("vence hoy", "vence mañana", "vence pasado mañana")[dias]


def _crudo_evento(e: Evento, lat, lon, tipo: str, cuando) -> dict:
    return {
        "tipo": tipo,
        "obj": e.id,
        "evento": e,
        "latlon": (lat, lon),
        "caso_id": e.caso_id,
        "cuando": cuando,
        "severidad": "otro" if _otro_ministerio(e) else "rojo",
    }


# shortcut: per-item lookups (cargo chain, impact) run one by one; the list is a few dozen rows.
# Batch them if the 48 h window ever holds hundreds of items.
async def _armar(session: AsyncSession, user: Usuario, ahora: datetime) -> dict:
    hoy = ahora.astimezone(LA_PAZ).date()
    corte = ahora + VENTANA
    inst = user.institucion_id
    casos_ids = set()
    crudos: list[dict] = []  # items before enrichment, with the objects they came from

    # events
    filas_ev = (
        await session.execute(
            bloqueos.alcance(
                select(Evento, func.ST_Y(Evento.geom), func.ST_X(Evento.geom)), user
            ).where(
                # The shared definitions (closed cases and merged duplicates already out), so
                # the cards are exactly what «bloqueos activos» and «anunciadas» count; plus the
                # announced ones without a date, which go to «esta semana».
                or_(
                    consultas.bloqueo_activo_sql(),
                    consultas.anunciada_sql(ahora),
                    and_(
                        Evento.estado == EstadoEvento.anunciado,
                        Evento.inicio.is_(None),
                        Evento.fusionado_en_id.is_(None),
                        consultas.sin_caso_cerrado_sql(Evento.caso_id),
                    ),
                )
            )
        )
    ).all()
    con_activo = {e.caso_id for e, _, _ in filas_ev if e.estado in _ACTIVOS and e.caso_id}
    observacion_crudo: list[tuple] = []
    siguiente: dict = {}  # per case with an active measure: its next announced one after the cut
    semana: list[tuple] = []  # every announced measure after the cut, within the week
    for e, lat, lon in filas_ev:
        if e.estado in _ACTIVOS:
            tipo, cuando = "bloqueo_activo", e.inicio or ahora
        elif e.inicio is None:
            observacion_crudo.append((e.caso_id, "Medida anunciada sin fecha"))
            continue
        elif ahora <= e.inicio <= corte:
            tipo, cuando = "medida_anunciada", e.inicio
        elif e.inicio < ahora:
            # Its date passed (up to a week ago, by the query) and nobody said whether it
            # started: it stays in Hoy with the question, instead of dropping out (B3-38).
            tipo, cuando = "medida_anunciada", e.inicio
        else:  # after the cut, within the week
            semana.append((e, lat, lon))
            previo = siguiente.get(e.caso_id)
            if e.caso_id in con_activo and (previo is None or e.inicio < previo[0].inicio):
                siguiente[e.caso_id] = (e, lat, lon)
            continue
        crudos.append(_crudo_evento(e, lat, lon, tipo, cuando))
    for e, lat, lon in siguiente.values():
        crudos.append(_crudo_evento(e, lat, lon, "medida_anunciada", e.inicio))
    # The rest of the week's announced measures: not in the 48 h agenda, listed apart (B4-04).
    en_agenda = {id(fila[0]) for fila in siguiente.values()}
    crudos_semana = [
        _crudo_evento(e, lat, lon, "medida_anunciada", e.inicio)
        for e, lat, lon in sorted(semana, key=lambda f: f[0].inicio)
        if id(e) not in en_agenda
    ]

    # demands and commitments
    objetos: dict[str, Demanda | Compromiso] = {}
    if inst is not None:
        for i in (await compromisos.listar(session, user, hoy))["items"]:
            if i["situacion"] in ("cerrado", "sin_plazo") or not i["plazo"]:
                continue
            plazo = date.fromisoformat(i["plazo"])
            if plazo > hoy + timedelta(days=2):
                if plazo <= hoy + timedelta(days=OBSERVACION_DIAS):
                    observacion_crudo.append((uuid.UUID(i["caso"]["id"]), "plazo", i))
                continue
            clase = Demanda if i["tipo"] == "demanda" else Compromiso
            obj = await session.get(clase, uuid.UUID(i["id"]))
            objetos[i["id"]] = obj
            base = "punto" if i["tipo"] == "demanda" else "compromiso"
            vencido = plazo < hoy
            crudos.append(
                {
                    "tipo": f"{base}_{'vencido' if vencido else 'por_vencer'}",
                    "obj": obj.id,
                    "objeto": obj,
                    "caso_id": uuid.UUID(i["caso"]["id"]),
                    "cuando": plazo,
                    "plazo": plazo,
                    "severidad": "rojo" if vencido else "naranja",
                }
            )

    # escalations at the top of the ladder: the ones consultas.escalados_gabinete counts
    # (every case but a closed one: under watch stays)
    activos = filtrar_casos(select(Caso.id).where(consultas.caso_no_cerrado_sql()), user)
    topes = list(
        await session.scalars(
            consultas.en_gabinete(select(Escalamiento)).where(
                Escalamiento.caso_id.in_(activos.scalar_subquery())
            )
        )
    )
    for esc in topes:
        if esc.objeto_tipo in ("demanda", "compromiso"):
            clase = Demanda if esc.objeto_tipo == "demanda" else Compromiso
            if (obj := await session.get(clase, esc.objeto_id)) is not None:
                objetos[str(obj.id)] = obj
        crudos.append(
            {
                "tipo": "escalado_en_gabinete",
                "obj": esc.id,
                "esc": esc,
                "caso_id": esc.caso_id,
                "cuando": esc.tope_desde or esc.iniciado_at,  # a default start never climbs
                "severidad": "rojo",
            }
        )

    # risk that rose to high since yesterday
    subio = (
        await session.execute(
            filtrar_casos(
                select(Caso, RiesgoHistorial.riesgo)
                .join(
                    RiesgoHistorial,
                    (RiesgoHistorial.caso_id == Caso.id)
                    & (RiesgoHistorial.fecha == hoy - timedelta(days=1)),
                )
                .where(consultas.caso_no_cerrado_sql()),
                user,
            )
        )
    ).all()
    for caso, antes in subio:
        vigente = riesgo_vigente(caso)  # the snapshot stores the effective risk too
        if vigente is not None and nivel_de(vigente) in ALTOS and nivel_de(antes) not in ALTOS:
            crudos.append(
                {
                    "tipo": "riesgo_subio",
                    "obj": caso.id,
                    "caso_id": caso.id,
                    # Since today's snapshot: one date all day, not the hour of the request.
                    "cuando": datetime.combine(hoy, time.min, LA_PAZ),
                    "nivel": nivel_de(vigente),
                    "severidad": "naranja",
                }
            )

    casos_ids = {c["caso_id"] for c in (*crudos, *crudos_semana) if c["caso_id"]}
    casos_ids |= {o[0] for o in observacion_crudo if o[0]}
    ctx = await _contexto(session, casos_ids, list(objetos.values()))
    items = [await _enriquecer(session, user, c, ctx, hoy, ahora, objetos) for c in crudos]
    items.sort(key=lambda i: (_SEVERIDAD[i["severidad"]], _dt(i["_cuando"])))
    for i in items:
        del i["_cuando"]
    observacion = await _observacion(session, user, observacion_crudo, ctx)
    anunciados_semana = [
        await _enriquecer(session, user, c, ctx, hoy, ahora, objetos) for c in crudos_semana
    ]
    for i in anunciados_semana:
        del i["_cuando"]
    gabinete = await consultas.escalados_gabinete(session, user)
    return {
        "hasta": corte.isoformat(),
        "frase": frase(items, observacion, gabinete, len(anunciados_semana)),
        "items": items,
        "anunciados_semana": anunciados_semana,
        "observacion": observacion,
        "ayer": await _ayer(session, user, hoy, ahora),
    }


async def armar(session: AsyncSession, user: Usuario, ahora: datetime) -> dict:
    hoy = ahora.astimezone(LA_PAZ).date()
    unidad = user.entidad_id if user.rol == Rol.entidad else None
    clave = ("urgente", user.institucion_id, user.rol, unidad, hoy)
    return await memo(clave, CACHE_S, lambda: _armar(session, user, ahora))


def _respondido(o: Demanda | Compromiso, respuestas_: list[Respuesta]) -> bool:
    """Answered, by the rule that moves the case (respuestas.recalcular_estado, R5): closed by
    an answer, or a reply of the unit that holds it now, since it was assigned, not judged to
    fall short. Any other row of `respuesta` is not «respondió» (B4-14)."""
    if o.estado in (EstadoDemanda.atendida, EstadoDemanda.cumplida, EstadoCompromiso.cumplido):
        return True
    for r in respuestas_:
        ev = r.evaluacion or {}
        if ev.get("resultado") not in (None, "satisface"):
            continue
        if ev.get("convertida"):
            return True
        if r.entidad_id == o.entidad_responsable_id and (
            o.asignado_at is None or (r.fecha is not None and respuestas._valida(r, o.asignado_at))
        ):
            return True
    return False


async def respondidos(session: AsyncSession, objetos: list) -> set:
    """Ids of the points and promises that count as answered: the one rule of Hoy, the report
    and the consultor (`_respondido`)."""
    todos = {o.id: o for o in objetos}
    por_objeto: dict = {}
    for r in await session.scalars(
        select(Respuesta).where(
            or_(Respuesta.demanda_id.in_(todos), Respuesta.compromiso_id.in_(todos))
        )
    ):
        por_objeto.setdefault(r.demanda_id or r.compromiso_id, []).append(r)
    return {i for i, o in todos.items() if _respondido(o, por_objeto.get(i, []))}


async def _contexto(session: AsyncSession, casos_ids: set, objs: list) -> dict:
    """Everything per case the items need, loaded in bulk."""
    if not casos_ids:
        return {"casos": {}, "munis": {}, "demandas": {}, "respondidas": set(), "actores": {},
                "dialogo": {}, "cadenas": {}, "rec": {}, "compromisos": {}}  # fmt: skip
    casos = {c.id: c for c in await session.scalars(select(Caso).where(Caso.id.in_(casos_ids)))}
    codigos = {c.municipio_ine for c in casos.values() if c.municipio_ine}
    codigos |= set(
        await session.scalars(
            select(Evento.municipio_ine).where(
                Evento.caso_id.in_(casos_ids), Evento.municipio_ine.is_not(None)
            )
        )
    )
    munis = {
        m.codigo_ine: m
        for m in await session.scalars(select(Municipio).where(Municipio.codigo_ine.in_(codigos)))
    }
    demandas: dict = {}
    for d in await session.scalars(
        select(Demanda).where(Demanda.caso_id.in_(casos_ids)).order_by(Demanda.numero)
    ):
        demandas.setdefault(d.caso_id, []).append(d)
    respondidas = await respondidos(session, [*(d for ds in demandas.values() for d in ds), *objs])
    actores: dict = {}
    filas = await session.execute(
        select(CasoActor.caso_id, Organizacion, Persona)
        .outerjoin(Organizacion, Organizacion.id == CasoActor.organizacion_id)
        .outerjoin(Persona, Persona.id == CasoActor.persona_id)
        .where(CasoActor.caso_id.in_(casos_ids), CasoActor.rol == RolActor.demandante)
    )
    for caso_id, org, persona in filas:
        a = actores.setdefault(caso_id, {"org": None, "persona": None})
        a["org"] = a["org"] or org
        a["persona"] = a["persona"] or persona
    dialogo: dict = {}
    segs = await session.scalars(
        select(Seguimiento)
        .where(Seguimiento.caso_id.in_(casos_ids), Seguimiento.tipo_dialogo.is_not(None))
        .order_by(Seguimiento.fecha, Seguimiento.created_at)
    )
    for s in segs:
        d = dialogo.setdefault(
            s.caso_id, {"mesa": False, "ultimo_contacto": None, "ultima_reunion": None}
        )
        if s.tipo_dialogo == TipoDialogo.mesa_instalada:
            d["mesa"] = True
        elif s.tipo_dialogo == TipoDialogo.mesa_rota:
            d["mesa"] = False
        if s.tipo_dialogo in (TipoDialogo.contacto, TipoDialogo.reunion) and s.fecha:
            d["ultimo_contacto"] = s.fecha.isoformat()
        if s.tipo_dialogo == TipoDialogo.reunion and s.fecha:
            d["ultima_reunion"] = s.fecha.isoformat()
    rec = {  # the recommender's cache, one query for every listed case
        r.caso_id: r
        for r in await session.scalars(
            select(RecomendacionCaso).where(RecomendacionCaso.caso_id.in_(casos_ids))
        )
    }
    compromisos: dict = {}  # only of the cases with cached texts: their signature needs them
    if rec:
        for k, caso_id in await session.execute(
            select(Compromiso, Acuerdo.caso_id)
            .join(Acuerdo, Acuerdo.id == Compromiso.acuerdo_id)
            .where(Acuerdo.caso_id.in_(list(rec)))
        ):
            compromisos.setdefault(caso_id, []).append(k)
    return {"casos": casos, "munis": munis, "demandas": demandas, "respondidas": respondidas,
            "actores": actores, "dialogo": dialogo, "cadenas": {}, "rec": rec,
            "compromisos": compromisos}  # fmt: skip


def _caso_dict(caso: Caso | None, ctx: dict) -> dict | None:
    if caso is None:
        return None
    m = ctx["munis"].get(caso.municipio_ine)
    vigente = riesgo_vigente(caso)
    nivel = nivel_de(vigente) if vigente is not None else None
    return {
        "id": str(caso.id),
        "codigo": caso.codigo,
        "titulo": caso.titulo,
        "municipio": m.nombre if m else None,
        "departamento": m.departamento if m else None,
        "riesgo_nivel": nivel,
    }


async def _quien_lo_tiene(session, user, objeto, esc, caso, ctx, objetos_caso) -> dict | None:
    """Holder of the point: its first responsible cargo, since when, and whether it answered."""
    from app.services import escalera  # noqa: PLC0415

    cargo: Cargo | None = None
    antes = None
    try:
        if esc is not None and esc.cargo_id:
            cargo = await session.get(Cargo, esc.cargo_id)
            if objeto is not None:
                cadena = await escalera.encargados(
                    session, objeto, caso.institucion_propietaria_id, ctx["cadenas"]
                )
                antes = cadena[0].nombre if cadena and cadena[0].id != esc.cargo_id else None
        elif objeto is not None:
            cadena = await escalera.encargados(
                session, objeto, caso.institucion_propietaria_id, ctx["cadenas"]
            )
            cargo = next((x for x in cadena if x.titular_nombre), cadena[0] if cadena else None)
    except ValueError:  # a loop in the cargo tree: keep a known top cargo, else no holder
        log.warning("urgencias: ciclo en la cadena de cargos del caso %s", caso.id)
        antes = None
    if cargo is None:
        return None
    ve = user.rol in VE_CONTACTOS
    return {
        "cargo_id": str(cargo.id),
        "unidad": cargo.unidad,
        "cargo": cargo.nombre,
        "titular": cargo.titular_nombre,
        "interno": cargo.interno if ve else None,
        "celular": cargo.celular if ve else None,
        **tenencia(objeto, esc),
        "respondio": objeto is not None and objeto.id in ctx["respondidas"],
        "antes": antes,
    }


async def _afecta(session: AsyncSession, e: Evento, lat, lon, hoy: date) -> dict:
    imp = await bloqueos.impacto(session, e, hoy)
    ubicado = e.municipio_ine is not None or lat is not None
    ids = [uuid.UUID(p["id"]) for p in imp["proyectos"]]
    montos = (
        dict((await session.execute(
            select(Proyecto.id, Proyecto.inversion_total).where(Proyecto.id.in_(ids))
        )).all())
        if ids
        else {}
    )  # fmt: skip
    return {
        # punto: within 5 km of the point; municipio: the whole municipality; None: not measured
        "base": imp["base"],
        "personas": e.personas_estimadas,
        "escuelas": imp["educacion_total"] if ubicado else None,
        "servicios": [s["nombre"] for s in imp["salud"]],
        "desvio_km": None,
        "proyectos": [
            {
                "nombre": p["nombre"],
                "monto": float(montos[uuid.UUID(p["id"])])
                if montos.get(uuid.UUID(p["id"]))
                else None,
                "avance": p["avance_fisico"],
            }
            for p in imp["proyectos"]
        ],
    }


async def _enriquecer(session, user, c: dict, ctx: dict, hoy, ahora, objetos) -> dict:
    caso = ctx["casos"].get(c["caso_id"]) if c["caso_id"] else None
    e: Evento | None = c.get("evento")
    objeto, esc = c.get("objeto"), c.get("esc")
    if esc is not None and esc.objeto_tipo in ("demanda", "compromiso"):
        objeto = objetos.get(str(esc.objeto_id))
    tema = objeto  # the point or promise the item is about; below, the holder may borrow one
    if objeto is None and caso is not None:  # event or risk: the case's most urgent open point
        abiertas = [d for d in ctx["demandas"].get(caso.id, []) if d.estado in DEMANDA_VENCIBLE]
        abiertas.sort(key=lambda d: (plazo_efectivo(d) is None, plazo_efectivo(d) or date.max))
        objeto = abiertas[0] if abiertas else None

    cuando = c["cuando"]
    item = {
        "id": f"{c['tipo']}:{c['obj']}",
        "tipo": c["tipo"],
        "severidad": c["severidad"],
        "cuando": cuando.isoformat(),
        "_cuando": cuando,
        "caso": _caso_dict(caso, ctx),
        "donde": None,
        # Since when, for the card: None when unknown (a blockade without a start hour).
        "desde": _iso(cuando) if esc is not None else None,
        "motivo": _motivo(c),
        "objeto": {
            "tipo": "demanda" if isinstance(tema, Demanda) else "compromiso",
            "numero": getattr(tema, "numero", None),
            "texto": tema.texto,
        }
        if tema is not None
        else None,
        # Rule 7 on events; `ia`: created by the AI (press) and validated by nobody yet.
        "origen": e.origen.value if e else None,
        "calidad": e.calidad.value if e else None,
        "ia": e is not None and e.origen == Origen.ia and e.calidad != Calidad.validado,
        "quien_pide": None,
        "que_piden": None,
        "quien_lo_tiene": None,
        "plazo": None,
        "dialogo": None,
        "afecta": None,
        "que_hacemos": None,
        "boton": None,
        "textos": None,
        "enlace": f"/casos/{caso.id}" if caso else None,
    }
    item["banda"] = banda_de(item, ahora)
    ine = (e.municipio_ine if e else None) or (caso.municipio_ine if caso else None)
    if ine and ine not in ctx["munis"]:  # a blockade without a case: its place is not in the bulk
        ctx["munis"][ine] = await session.get(Municipio, ine)
    m = ctx["munis"].get(ine)
    if e is not None:
        lat, lon = c["latlon"]
        item["donde"] = {
            "texto": bloqueos.ubicacion_texto(e, m),
            "municipio": m.nombre if m else None,
            "departamento": m.departamento if m else None,
            "lat": lat,
            "lon": lon,
        }
        item["desde"] = _iso(e.inicio)
        item["afecta"] = await _afecta(session, e, lat, lon, hoy)
        if e.estado == EstadoEvento.anunciado:
            horas = int((e.inicio - ahora).total_seconds() // 3600)
            texto = (
                f"anunciado: en {horas} h" if horas < 48 else f"anunciado: en {horas // 24} días"
            )
            if e.inicio < ahora:  # same words as the blockades list (bloqueos.texto_dias)
                texto = f"anunciado ({e.inicio.astimezone(LA_PAZ):%d/%m}): ¿empezó?"
            item["plazo"] = {"fecha": e.inicio.isoformat(), "texto": texto}
    elif m is not None:
        item["donde"] = {"texto": m.nombre, "municipio": m.nombre, "departamento": m.departamento,
                         "lat": None, "lon": None}  # fmt: skip
    if "plazo" in c:
        item["plazo"] = {"fecha": c["plazo"].isoformat(), "texto": _texto_plazo(c["plazo"], hoy)}
    if caso is not None:
        a = ctx["actores"].get(caso.id)
        if a:
            org, persona = a["org"], a["persona"]
            personas = max(
                (x.personas_estimadas for x in [e] if x and x.personas_estimadas), default=None
            )
            item["quien_pide"] = {
                "organizacion": org.nombre_normalizado if org else None,
                "sigla": org.sigla if org else None,
                "personas": personas,
                "dirigente": persona.nombre if persona else None,
            }
        ds = ctx["demandas"].get(caso.id, [])
        item["que_piden"] = {
            "puntos": [d.texto for d in ds],
            "respondidos": sum(d.id in ctx["respondidas"] for d in ds),
            "respondido": [d.id in ctx["respondidas"] for d in ds],  # parallel to puntos
            "total": len(ds),
        }
        item["dialogo"] = ctx["dialogo"].get(
            caso.id, {"mesa": False, "ultimo_contacto": None, "ultima_reunion": None}
        )
        item["quien_lo_tiene"] = await _quien_lo_tiene(session, user, objeto, esc, caso, ctx, None)
        _textos(item, caso, ctx)
    return item


_NIVEL = {"alto": "Alto", "critico": "Crítico"}


def _motivo(c: dict) -> str | None:
    """Why the item is listed, when its place in the list does not say it (B4-12)."""
    if c["tipo"] == "riesgo_subio":
        return f"El riesgo subió a {_NIVEL[c['nivel']]}"
    if c["tipo"] == "escalado_en_gabinete":
        return "Escalado a Jefatura de Gabinete"
    return None


def _recomienda(contenido: dict) -> str | None:
    """The recommender's first action and its deadline; None while the recommender is off."""
    recs = contenido.get("recomendaciones") or []
    if not settings.recomendador_activo or not recs:
        return None
    plazo = _PLAZOS.get(recs[0].get("plazo_sugerido"), "")  # v2 rows may lack plazo_sugerido
    return f"{recs[0]['accion']}{plazo}"


def firma_caso(caso: Caso, demandas, compromisos=()) -> str:
    """What an analyst corrects and Hoy would otherwise repeat from the recommender's cache:
    title, description, sector and the text, unit and state of each point and each promise. The
    recommender stores it with its row; a row whose signature no longer matches is not shown
    (B4-03)."""

    def una(x) -> str:
        return f"{x.id}:{x.texto}:{x.entidad_responsable_id}:{getattr(x.estado, 'value', x.estado)}"

    partes = [caso.titulo or "", caso.descripcion or "", caso.sector_id or ""]
    partes += [una(d) for d in sorted(demandas, key=lambda d: d.numero)]
    partes += [una(k) for k in sorted(compromisos, key=lambda k: str(k.id))]
    return hashlib.sha256("|".join(partes).encode()).hexdigest()


def _textos(item: dict, caso: Caso, ctx: dict) -> None:
    """Plain-language texts from the recommender's cache; without it, or with the recommender
    off (B4-02), the case's own words. `ia` marks the texts nobody reviewed (ruling 6)."""
    rec = ctx["rec"].get(caso.id) if settings.recomendador_activo else None
    contenido = rec.contenido if rec else None
    # Rows written before the signature existed have none: they stay until the next run.
    firma = (contenido or {}).get("firma_caso")
    actual = firma and firma_caso(
        caso, ctx["demandas"].get(caso.id, []), ctx["compromisos"].get(caso.id, [])
    )
    if firma and firma != actual:
        contenido = None  # the case was corrected since: its own words until it is regenerated
    if contenido:
        t = contenido["textos"]
        item["textos"] = {**t, "que_viene": (contenido.get("que_viene") or {}).get("texto")}
        item["textos"]["ia"] = True
        item["textos"]["boton"] = "Ver caso"  # the authority decides nothing here
        item["textos"]["recomienda"] = _recomienda(contenido)
        item["que_hacemos"] = t["que_hacemos"]
        item["boton"] = {"verbo": "Ver caso", "accion": "ver"}
        return
    item["textos"] = {
        "titulo": caso.titulo,
        # A deadline card names what expires; the others, every point of the case (B4-11).
        "que_piden": (item["objeto"] or {}).get("texto") or "; ".join(item["que_piden"]["puntos"]),
        "que_hacemos": None,
        "boton": "Ver caso",
        "recomienda": None,
        "ia": False,
    }
    item["boton"] = {"verbo": "Ver caso", "accion": "ver"}


async def _observacion(session, user, crudo: list[tuple], ctx: dict) -> list[dict]:
    """One row per case and reason (B4-15): its deadlines of the week together, with the date
    of the first; `fecha` is None only for what has none."""
    salida, plazos = [], {}
    for fila in dict.fromkeys(f for f in crudo if len(f) == 2):
        caso = ctx["casos"].get(fila[0]) if fila[0] else None
        salida.append({"caso": _caso_dict(caso, ctx), "motivo": fila[1], "fecha": None})
    for caso_id, _, i in (f for f in crudo if len(f) == 3):
        plazos.setdefault(caso_id, []).append(i["plazo"])
    for caso_id, fechas in plazos.items():
        caso = ctx["casos"].get(caso_id)
        if caso is None or not await parecidos.antecedentes(session, caso, user, 1):
            continue
        primero = date.fromisoformat(min(fechas))
        cuantos = _n(len(fechas), "plazo", "plazos").capitalize()
        cual = f"el {primero:%d/%m}" if len(fechas) == 1 else f"el primero el {primero:%d/%m}"
        motivo = f"{cuantos} esta semana, {cual}; la organización ya llegó a medidas de hecho antes"
        salida.append({"caso": _caso_dict(caso, ctx), "motivo": motivo, "fecha": min(fechas)})
    return salida


async def _ayer(session: AsyncSession, user: Usuario, hoy: date, ahora: datetime) -> list[str]:
    visibles = filtrar_casos(select(Caso.id), user).scalar_subquery()
    desde = ahora - timedelta(hours=24)
    frases = []

    def de_su_unidad(clase):  # the unit that holds the item, or a reply the analyst converted
        return or_(
            Respuesta.entidad_id.is_not_distinct_from(clase.entidad_responsable_id),
            respuestas._convertida_sql(),
        )

    por_demanda = await session.execute(
        select(Caso.id, Caso.titulo)
        .join(Demanda, Demanda.caso_id == Caso.id)
        .join(Respuesta, Respuesta.demanda_id == Demanda.id)
        .where(Caso.id.in_(visibles), Respuesta.created_at >= desde, de_su_unidad(Demanda))
    )
    por_compromiso = await session.execute(
        select(Caso.id, Caso.titulo)
        .join(Acuerdo, Acuerdo.caso_id == Caso.id)
        .join(Compromiso, Compromiso.acuerdo_id == Acuerdo.id)
        .join(Respuesta, Respuesta.compromiso_id == Compromiso.id)
        .where(Caso.id.in_(visibles), Respuesta.created_at >= desde, de_su_unidad(Compromiso))
    )
    # One line per case: a document that answers three points is one piece of news (B4-14).
    respondidos = dict([*por_demanda, *por_compromiso])
    frases += [f"Respondió una unidad en «{t}»" for t in respondidos.values()]
    actas = await session.scalars(
        select(Caso.titulo)
        .join(Acuerdo, Acuerdo.caso_id == Caso.id)
        .where(Caso.id.in_(visibles), Acuerdo.fecha_firma == hoy - timedelta(days=1))
    )
    frases += [f"Se firmó un acta en «{t}»" for t in actas]
    reuniones = await session.scalars(
        select(Caso.titulo)
        .join(Seguimiento, Seguimiento.caso_id == Caso.id)
        .where(
            Caso.id.in_(visibles),
            Seguimiento.tipo_dialogo == TipoDialogo.reunion,
            Seguimiento.fecha == hoy - timedelta(days=1),
        )
    )
    frases += [f"Hubo una reunión en «{t}»" for t in reuniones]
    return frases
