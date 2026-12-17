"""Figures of the report's first page (the one-page dashboard) and their daily photo.

Same sources as the summary and /hoy, so both add up: pending and overdue come from
`compromisos.listar`, the 48 h window and the blockades from the /hoy list, the viceministerio
from the escalation ladder (`escalera.encargados`, which already sends a unit under tuición to
its tutor). The photo is a Core upsert, like `semaforo_municipio`: derived data, not audited.
"""

import uuid
from collections import Counter, defaultdict
from datetime import date, datetime, timedelta

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.agents.riesgo.rubrica import nivel_de
from app.api.deps import filtrar_casos
from app.core.texto import normalizar
from app.models import Caso, CifraDiaria, Compromiso, Demanda, Entidad, Escalamiento, Respuesta
from app.models.cargo import TOPE, Cargo, NivelCargo
from app.services import compromisos, escalera, reporte_partes
from app.services.consultas import (
    caso_activo_sql,
    caso_no_cerrado_sql,
    escalados_gabinete,
)
from app.services.riesgo import riesgo_vigente
from app.services.riesgo_caso import ALTOS

DESPACHO = "Despacho y Gabinete"
SIN_VICE = "Sin viceministerio"
SIN_LUGAR = "Lugar sin registrar"
_MENORES = {"de", "del", "y", "e", "la", "las", "los", "el", "en", "a"}
SEMANAS_CRECIMIENTO = 4  # weekly photos needed before the growth line replaces "since yesterday"
# Short names for the page; the official one (cargo.unidad) goes in its footnote.
_CORTOS = (
    ("agropecuario", "Desarrollo Agropecuario"),
    ("hidrica", "Agua y Riego"),
    ("riego", "Agua y Riego"),
    ("medio ambiente", "Medio Ambiente"),
    ("industrializacion", "Industrialización"),
    ("comercio", "Comercio y Usuarios"),
    ("turismo", "Turismo"),
    ("micro", "Micro y Pequeña Empresa"),
)
_PREFIJOS = ("direccion general de ", "direccion de ", "unidad de ")


def corto(oficial: str) -> str:
    n = normalizar(oficial)
    for clave, nombre in _CORTOS:
        if clave in n:
            return nombre
    resto = oficial.split(" DE ", 1)[-1] if n.startswith("viceministerio") else oficial
    return resto.capitalize()


def _unidad(e: Entidad | None) -> str:
    if e is None:
        return "Sin unidad asignada"
    if e.bajo_tuicion and e.sigla:
        return e.sigla
    nombre = e.nombre.strip()
    n = normalizar(nombre)
    for p in _PREFIJOS:
        if n.startswith(p):
            nombre = nombre[len(p) :]
            break
    return nombre.capitalize()


async def _vice(session, obj, inst, memo: dict) -> tuple[str, str]:
    """(short, official) name of who holds `obj` at viceministerio level."""
    try:
        cadena = await escalera.encargados(session, obj, inst, memo)
    except ValueError:  # a cycle in the cargo tree is a data error, not a reason to drop the page
        cadena = []
    vice = next((c for c in cadena if c.nivel == NivelCargo.viceministerio), None)
    if vice is not None:
        oficial = vice.unidad or vice.nombre
        return corto(oficial), oficial
    return (DESPACHO, DESPACHO) if cadena else (SIN_VICE, SIN_VICE)


def bloqueos_por_departamento(items: list[dict]) -> list[dict]:
    """Active blockades of the /hoy list by department, the way the report's list groups them."""
    con, sin = Counter(), Counter()
    for it in items:
        if it["tipo"] != "bloqueo_activo":
            continue
        if it.get("caso"):
            con[(it.get("donde") or {}).get("departamento") or SIN_LUGAR] += 1
        else:
            sin[reporte_partes._carretera(it)[0]] += 1
    deptos = sorted(set(con) | set(sin), key=lambda d: (d == SIN_LUGAR, -(con[d] + sin[d]), d))
    return [{"departamento": d, "con_caso": con[d], "sin_caso": sin[d]} for d in deptos]


async def _escalamientos(session, user, inst, memo, objetos) -> tuple[list[dict], int]:
    filas = (
        await session.execute(
            select(Escalamiento, Cargo.nivel)
            .outerjoin(Cargo, Cargo.id == Escalamiento.cargo_id)
            .where(
                Escalamiento.resuelto_at.is_(None),
                # every case but a closed one, like «Escalados a Gabinete»: under watch stays
                Escalamiento.caso_id.in_(
                    filtrar_casos(
                        select(Caso.id).where(caso_no_cerrado_sql()), user
                    ).scalar_subquery()
                ),
            )
        )
    ).all()
    por_vice: dict[str, Counter] = defaultdict(Counter)
    prensa = 0
    for esc, nivel in filas:
        obj = None
        if esc.objeto_tipo in ("demanda", "compromiso"):
            obj = objetos.get(esc.objeto_id) or await session.get(
                Demanda if esc.objeto_tipo == "demanda" else Compromiso, esc.objeto_id
            )
        elif esc.objeto_tipo == "respuesta":
            r = await session.get(Respuesta, esc.objeto_id)
            if r is not None:
                obj = (
                    await session.get(Demanda, r.demanda_id)
                    if r.demanda_id
                    else (
                        await session.get(Compromiso, r.compromiso_id) if r.compromiso_id else None
                    )
                )
        if obj is None:  # a press note (evento_medios) has no unit: it goes straight to Gabinete
            prensa += 1
            continue
        escalon = (
            "gabinete"  # climbed there (cargo_id stays below) or starts there: consultas
            if esc.tope_desde is not None or nivel in TOPE
            else "viceministerio"
            if nivel == NivelCargo.viceministerio
            else "direccion"  # no cargo yet = the unit's own liaisons, first rung
        )
        por_vice[(await _vice(session, obj, inst, memo))[0]][escalon] += 1
    filas_ = [
        {
            "corto": v,
            "direccion": c["direccion"],
            "viceministerio": c["viceministerio"],
            "gabinete": c["gabinete"],
        }
        for v, c in por_vice.items()
    ]
    filas_.sort(
        key=lambda f: (
            f["corto"] in (DESPACHO, SIN_VICE),
            -(f["direccion"] + f["viceministerio"] + f["gabinete"]),
            f["corto"],
        )
    )
    return filas_, prensa


def _retraso(g: dict) -> dict:
    """Replace the group's overdue-days list by its longest and average delay (None if none)."""
    d = g.pop("_d")
    g["retraso_max"] = max(d) if d else None
    g["retraso_prom"] = round(sum(d) / len(d)) if d else None
    return g


async def calcular(session: AsyncSession, user, lista: dict, hoy: date) -> dict:
    """The dashboard figures for `user`'s institution; `lista` is the /hoy list of the report."""
    inst = user.institucion_id
    memo: dict = {}
    vices: dict[str, dict] = {}
    # by unit id, like the Plazos tab: two units that read the same are two bars (review 11)
    por_unidad: Counter = Counter()
    unidad_vice: dict = {}
    unidad_nombre: dict = {}
    objetos: dict[uuid.UUID, Demanda | Compromiso] = {}
    limite = hoy + timedelta(days=2)
    for i in (await compromisos.listar(session, user, hoy))["items"]:
        if i["situacion"] == "cerrado":
            continue
        obj = await session.get(
            Demanda if i["tipo"] == "demanda" else Compromiso, uuid.UUID(i["id"])
        )
        objetos[obj.id] = obj
        nombre, oficial = await _vice(session, obj, inst, memo)
        v = vices.setdefault(
            nombre,
            {
                "corto": nombre,
                "nombre": oficial,
                "pendientes": 0,
                "vencidos": 0,
                "vencen_48h": 0,
                "tuicion": {},
                "propios": {"pendientes": 0, "vencidos": 0, "_d": []},
                "_d": [],
            },
        )
        vencido = i["situacion"] == "vencido"
        atraso = (hoy - date.fromisoformat(i["plazo"])).days if vencido and i["plazo"] else None
        # the /hoy window: plazo today, tomorrow or the day after (urgencias._armar)
        en_48 = not vencido and i["plazo"] and date.fromisoformat(i["plazo"]) <= limite
        ent = (
            await session.get(Entidad, obj.entidad_responsable_id)
            if obj.entidad_responsable_id
            else None
        )
        v["pendientes"] += 1
        v["vencidos"] += vencido
        v["vencen_48h"] += bool(en_48)
        if ent is not None and ent.bajo_tuicion:
            t = v["tuicion"].setdefault(
                ent.sigla or ent.nombre, {"pendientes": 0, "vencidos": 0, "_d": []}
            )
        else:
            t = v["propios"]
        t["pendientes"] += 1
        t["vencidos"] += vencido
        if atraso is not None:
            v["_d"].append(atraso)
            t["_d"].append(atraso)
        if vencido:
            u = ent.id if ent is not None else None
            por_unidad[u] += 1
            unidad_vice[u], unidad_nombre[u] = nombre, _unidad(ent)
    filas = sorted(
        vices.values(),
        key=lambda v: (v["corto"] in (DESPACHO, SIN_VICE), -v["pendientes"], v["corto"]),
    )
    for v in filas:
        v["tuicion"] = [
            {"entidad": k, **_retraso(x)}
            for k, x in sorted(
                v["tuicion"].items(),
                key=lambda kv: (-kv[1]["vencidos"], -kv[1]["pendientes"], kv[0]),
            )
        ]
        _retraso(v["propios"])
        _retraso(v)
    escal, prensa = await _escalamientos(session, user, inst, memo, objetos)
    bloq = bloqueos_por_departamento(lista["items"])
    activos = (
        await session.scalars(filtrar_casos(select(Caso).where(caso_activo_sql()), user))
    ).all()
    riesgo_alto = sum(
        1 for c in activos if (r := riesgo_vigente(c)) is not None and nivel_de(r) in ALTOS
    )
    return {
        "fecha": hoy.isoformat(),
        "viceministerios": filas,
        "vencidos_por_unidad": [
            {"unidad": unidad_nombre[u], "vencidos": n, "viceministerio": unidad_vice[u]}
            for u, n in sorted(por_unidad.items(), key=lambda kv: (-kv[1], unidad_nombre[kv[0]]))
        ],
        "escalamientos": escal,
        "escalamientos_prensa": prensa,
        "bloqueos": bloq,
        "totales": {
            "pendientes": sum(v["pendientes"] for v in filas),
            "vencidos": sum(v["vencidos"] for v in filas),
            "vencen_48h": sum(v["vencen_48h"] for v in filas),
            # cases, not escalations: the same figure as on /hoy
            "gabinete": await escalados_gabinete(session, user),
            "escalamientos": prensa
            + sum(e["direccion"] + e["viceministerio"] + e["gabinete"] for e in escal),
            "bloqueos": sum(b["con_caso"] + b["sin_caso"] for b in bloq),
            "riesgo_alto": riesgo_alto,
        },
    }


def variacion(hoy: dict, ayer: dict | None) -> dict | None:
    """Change against yesterday's photo; None when there is no photo to compare with."""
    if ayer is None:
        return None
    previo = {v["corto"]: v for v in ayer["viceministerios"]}
    return {
        "viceministerios": {
            v["corto"]: {
                k: v[k] - (previo.get(v["corto"]) or {}).get(k, 0)
                for k in ("pendientes", "vencidos")
            }
            for v in hoy["viceministerios"]
        },
        "totales": {k: n - ayer["totales"].get(k, 0) for k, n in hoy["totales"].items()},
    }


def crecimiento(c: dict, historia: list, hoy: date) -> dict | None:
    """Weekly pending of the 4 biggest viceministerios over the last 8 weeks, once the photos
    cover 4 weeks; None before (the page shows the change since yesterday instead)."""
    fotos = dict(historia)
    if not fotos or (hoy - min(fotos)).days < 7 * SEMANAS_CRECIMIENTO:
        return None
    dias = [d for d in (hoy - timedelta(days=7 * k) for k in range(7, -1, -1)) if d in fotos]
    if len(dias) <= SEMANAS_CRECIMIENTO:
        return None

    def pendientes(foto: dict, corto: str) -> int:
        return next((x["pendientes"] for x in foto["viceministerios"] if x["corto"] == corto), 0)

    return {
        "fechas": [d.isoformat() for d in dias],
        "series": [
            {"corto": v["corto"], "valores": [pendientes(fotos[d], v["corto"]) for d in dias]}
            for v in c["viceministerios"][:4]
        ],
    }


# ---- conclusions as titles: the report's page 1 and the /hoy Resumen tab say the same ----


def _todos(n: int, nombre: str, quien: str) -> str:
    """«1 de los 1 vencidos» is not Spanish (B4-22): one, or all of them, read as such."""
    if n == 1:
        return f"El único {nombre} es de {quien}"
    return f"Todos los {nombre}s ({n}) son de {quien}"


def _escal(n: int) -> str:
    return f"{n} escalamiento" if n == 1 else f"{n} escalamientos"


def titulo_pendientes(c: dict) -> str:
    t, vs = c["totales"], c["viceministerios"]
    if not vs:
        return "No hay puntos ni promesas sin responder"
    if not t["vencidos"]:
        top = vs[0]
        if top["pendientes"] == t["pendientes"]:
            return _todos(t["pendientes"], "pendiente", top["corto"])
        return f"{top['corto']} concentra {top['pendientes']} de los {t['pendientes']} pendientes"
    top = max(vs, key=lambda v: v["vencidos"])
    if top["vencidos"] == t["vencidos"]:
        return _todos(t["vencidos"], "vencido", top["corto"])
    return f"{top['corto']} tiene {top['vencidos']} de los {t['vencidos']} vencidos"


def nota_tuicion(v: dict) -> str | None:
    if not v["tuicion"]:
        return None
    venc = [f"{t['entidad']} {t['vencidos']}" for t in v["tuicion"] if t["vencidos"]]
    if venc:
        propios = v["propios"]["vencidos"]
        return f"Vencidos: {' · '.join(venc)} (bajo tuición) · propios {propios}"
    n = sum(t["pendientes"] for t in v["tuicion"])
    partes = [f"{t['entidad']} {t['pendientes']}" for t in v["tuicion"][:3]]
    if len(v["tuicion"]) > 3:
        partes.append(f"{len(v['tuicion']) - 3} más")
    return f"Bajo tuición {n} de {v['pendientes']}: {' · '.join(partes)}"


def titulo_escal(c: dict) -> str:
    filas = c["escalamientos"]
    if filas:
        # The highest rung first: Gabinete was not looked at, and a lone escalation there read
        # «tiene 0 escalamientos en dirección» (B4-08).
        top = max(filas, key=lambda f: (f["gabinete"], f["viceministerio"], f["direccion"]))
        if top["gabinete"]:
            return f"{top['corto']} tiene {_escal(top['gabinete'])} en Jefatura de Gabinete"
        if top["viceministerio"]:
            return f"{top['corto']} ya tiene {_escal(top['viceministerio'])} en el Viceministerio"
        return f"{top['corto']} tiene {_escal(top['direccion'])} en dirección"
    if c["escalamientos_prensa"] == 1:
        return "El escalamiento vigente viene de una nota de prensa"
    if c["escalamientos_prensa"]:
        return f"Los {c['escalamientos_prensa']} escalamientos vienen de notas de prensa"
    return "No hay escalamientos vigentes"


def titulo_unidades(c: dict) -> str:
    u = c["vencidos_por_unidad"]
    if not u:
        return "Ninguna unidad tiene puntos vencidos"
    total = c["totales"]["vencidos"]
    if u[0]["vencidos"] == total:
        return _todos(total, "vencido", u[0]["unidad"])
    return f"{u[0]['unidad']} acumula {u[0]['vencidos']} de los {total} vencidos"


def titulo_bloqueos(c: dict) -> str:
    total = c["totales"]["bloqueos"]
    if not total:
        return "Sin bloqueos activos"
    b = [
        (x["departamento"], x["con_caso"] + x["sin_caso"])
        for x in c["bloqueos"]
        if x["departamento"] != SIN_LUGAR
    ]
    if b and b[0][1] == total:
        if total == 1:
            return f"El único bloqueo está en {b[0][0]}"
        return f"Los {total} bloqueos están en {b[0][0]}"
    if len(b) >= 2 and b[0][1] == b[1][1]:
        return f"{b[0][0]} y {b[1][0]} concentran {b[0][1] + b[1][1]} de los {total} bloqueos"
    if b:
        return f"{b[0][0]} tiene {b[0][1]} de los {total} bloqueos"
    if total == 1:
        return "El bloqueo no tiene lugar registrado"
    return f"Los {total} bloqueos no tienen lugar registrado"


def titulo_crecimiento(cr: dict) -> str:
    x = cr["series"][0]
    vals, semanas = x["valores"], len(cr["fechas"]) - 1
    return f"{x['corto']} pasó de {vals[0]} a {vals[-1]} pendientes en {semanas} semanas"


def titulo_cambio(var: dict) -> str:
    cambios = [(abs(d["vencidos"]), k, d["vencidos"]) for k, d in var["viceministerios"].items()]
    n, quien, signo = max(cambios, default=(0, None, 0))
    if n:
        vencidos = "vencido" if n == 1 else "vencidos"
        return f"{quien} {'sumó' if signo > 0 else 'bajó'} {n} {vencidos} desde ayer"
    return "Los vencidos no cambiaron desde ayer"


def oficial(nombre: str) -> str:
    """'VICEMINISTERIO DE DESARROLLO …' -> 'Viceministerio de Desarrollo …' for the footnote."""
    palabras = nombre.lower().split()
    return " ".join(
        p if (i and p in _MENORES) else p[:1].upper() + p[1:] for i, p in enumerate(palabras)
    )


def pie(vs: list[dict], desde_ayer: bool = False) -> str:
    """`desde_ayer`: the page compares with yesterday's photo, so it says which one (B4-21)."""
    propios = [v for v in vs if v["corto"] not in (DESPACHO, SIN_VICE)]
    nombres = "; ".join(f"{v['corto']}: {oficial(v['nombre'])}" for v in propios)
    return (
        f"{nombres}. {DESPACHO}: unidades que dependen del Despacho Ministerial. "
        "Las entidades bajo tuición cuentan en su viceministerio tutor. "
        "Las barras de escalamientos cuentan puntos; «Escalados a Gabinete» cuenta casos."
        + (" «Desde ayer» compara con la foto de ayer a las 06:40." if desde_ayer else "")
    )


def textos(c: dict, var: dict | None, cr: dict | None) -> dict:
    return {
        "pendientes": titulo_pendientes(c),
        "escalamientos": titulo_escal(c),
        "unidades": titulo_unidades(c),
        "bloqueos": titulo_bloqueos(c),
        "crecimiento": titulo_crecimiento(cr) if cr else None,
        "cambio": titulo_cambio(var) if var else None,
        "notas": {v["corto"]: n for v in c["viceministerios"] if (n := nota_tuicion(v))},
        "pie": pie(c["viceministerios"], var is not None),
    }


async def tablero(session: AsyncSession, user, lista: dict, hoy: date) -> dict:
    """The one source of the dashboard: the report's page 1 and the /hoy Resumen tab read this."""
    c = await calcular(session, user, lista, hoy)
    inst = user.institucion_id
    ayer = await foto(session, inst, hoy - timedelta(days=1))
    fotos = await historia(session, inst, hoy - timedelta(weeks=8))
    fotos = [*[(f, x) for f, x in fotos if f != hoy], (hoy, c)]  # today's live figures
    return {
        "fecha": hoy.isoformat(),
        "cifras": c,
        "variacion": (var := variacion(c, ayer)),
        "crecimiento": (cr := crecimiento(c, fotos, hoy)),
        "textos": textos(c, var, cr),
    }


async def foto(session: AsyncSession, institucion_id: uuid.UUID, fecha: date) -> dict | None:
    return await session.scalar(
        select(CifraDiaria.cifras).where(
            CifraDiaria.institucion_id == institucion_id, CifraDiaria.fecha == fecha
        )
    )


async def historia(session: AsyncSession, institucion_id: uuid.UUID, desde: date) -> list:
    """(fecha, cifras) photos since `desde`, oldest first (the growth chart)."""
    return (
        await session.execute(
            select(CifraDiaria.fecha, CifraDiaria.cifras)
            .where(CifraDiaria.institucion_id == institucion_id, CifraDiaria.fecha >= desde)
            .order_by(CifraDiaria.fecha)
        )
    ).all()


async def guardar(session: AsyncSession, fecha: date, ahora: datetime) -> int:
    """Rewrites today's photo of every institution with an active case (idempotent)."""
    from app.agents.recomendador.agent import lector  # noqa: PLC0415  (agents import services)
    from app.services import urgencias  # noqa: PLC0415  (urgencias imports this package)

    instituciones = (
        await session.scalars(
            select(Caso.institucion_propietaria_id).where(caso_activo_sql()).distinct()
        )
    ).all()
    for inst in instituciones:
        user = lector(inst)
        cifras = await calcular(session, user, await urgencias.armar(session, user, ahora), fecha)
        stmt = insert(CifraDiaria).values(fecha=fecha, institucion_id=inst, cifras=cifras)
        await session.execute(
            stmt.on_conflict_do_update(
                index_elements=["fecha", "institucion_id"], set_={"cifras": stmt.excluded.cifras}
            )
        )
    await session.commit()
    return len(instituciones)
