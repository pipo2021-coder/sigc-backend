"""The one-page daily board: one JSON for the PDF, the Hoy tab and TV 2.

Everything is read from the services that already feed Hoy and the room (same numbers, same
institution scope); nothing is recomputed here and no contact data leaves it (rule 3)."""

from datetime import datetime, timedelta

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.agents.llm import quitar_contactos, quitar_contactos_de
from app.agents.riesgo.rubrica import NIVELES
from app.api.deps import filtrar_casos
from app.core.dates import LA_PAZ
from app.core.memo import memo
from app.models import Caso, Entidad, Evento, Municipio, Propuesta, Usuario
from app.models.base import Rol
from app.services import compromisos, consultas, sala, urgencias
from app.services.riesgo import nivel_de, riesgo_vigente

CACHE_S = 60
DEPARTAMENTOS = (
    "La Paz", "Santa Cruz", "Cochabamba", "Oruro", "Potosí",
    "Chuquisaca", "Tarija", "Beni", "Pando",
)  # fmt: skip
MAX_CASOS, MAX_BLOQUEOS, MAX_VENCE, MAX_PRENSA, MAX_ACTORES = 5, 6, 6, 4, 5
_ETIQUETA = {
    "bloqueo_activo": "Bloqueo activo",
    "medida_anunciada": "Medida anunciada",
    "punto_vencido": "Punto vencido",
    "punto_por_vencer": "Punto por vencer",
    "compromiso_vencido": "Compromiso vencido",
    "compromiso_por_vencer": "Compromiso por vencer",
    "escalado_en_gabinete": "Escalado a Jefatura de Gabinete",
    "riesgo_subio": "El riesgo subió",
}


def _caso_min(c: dict | None) -> dict | None:
    return {"id": c["id"], "codigo": c["codigo"]} if c else None


def _porque(item: dict) -> str:
    """The reason Hoy gives for the case: its own motive, else what the item is and its deadline."""
    if item.get("motivo"):
        return item["motivo"]
    plazo = (item.get("plazo") or {}).get("texto")
    return " · ".join(x for x in (_ETIQUETA.get(item["tipo"]), plazo) if x)


def _caso_del_dia(items: list[dict]) -> dict:
    """The first case of the list, told from its own items (the ones Hoy shows)."""
    caso = items[0]["caso"]
    qp = next((i["que_piden"] for i in items if i.get("que_piden")), None) or {}
    puntos, resp = qp.get("puntos") or [], qp.get("respondido") or []
    hechos = [p for p, r in zip(puntos, resp, strict=False) if r]
    texto = next((i["textos"] for i in items if i.get("textos")), None) or {}
    comp = next((i for i in items if i["tipo"].startswith("compromiso_") and i.get("objeto")), None)
    return {
        "id": caso["id"],
        "codigo": caso["codigo"],
        "titulo": caso["titulo"],
        "que_piden": "; ".join(puntos) or texto.get("que_piden"),
        "que_se_respondio": "; ".join(hechos) or "Sin respuestas todavía",
        "compromiso_pendiente": comp
        and " · ".join(
            x for x in (comp["objeto"]["texto"], (comp.get("plazo") or {}).get("texto")) if x
        ),  # fmt: skip
        "si_no_se_atiende": texto.get("que_viene"),
        "se_recomienda": texto.get("recomienda"),  # already None while the recommender is off
    }


async def _armar(session: AsyncSession, user: Usuario, ahora: datetime) -> dict:
    hoy = ahora.astimezone(LA_PAZ).date()
    entidad = await session.get(Entidad, user.institucion_id) if user.institucion_id else None
    cifras = await sala.cifras_sala(session, user)
    lista = await urgencias.armar(session, user, ahora)
    bloq = await sala.bloqueos_sala(session, user, hoy, ahora)
    plazos = await sala.plazos_sala(session, user, hoy, ahora)
    tarjetas = await sala.tarjetas_medios(session, user, ahora)

    # Open cases with the department of their municipality (INE catalog); active = Hoy's definition.
    filas = (
        await session.execute(
            filtrar_casos(
                select(Caso, Municipio.departamento)
                .outerjoin(Municipio, Municipio.codigo_ine == Caso.municipio_ine)
                .where(consultas.caso_no_cerrado_sql()),
                user,
            )
        )
    ).all()
    dep_de = {str(c.id): d for c, d in filas}
    activos = [(c, d) for c, d in filas if c.estado not in consultas.CASO_INACTIVO]
    niveles = [(d, nivel_de(riesgo_vigente(c))) for c, d in activos]

    # Blockades in course. A registered one takes its department from its own municipality.
    en_curso = [b for b in bloq if b["estado"] in consultas.EVENTO_EN_CURSO]
    reg = [b["id"] for b in en_curso if b["origen"] == "registrado"]
    dep_ev = (
        {
            str(i): d
            for i, d in (
                await session.execute(
                    select(Evento.id, Municipio.departamento)
                    .join(Municipio, Municipio.codigo_ine == Evento.municipio_ine)
                    .where(Evento.id.in_(reg))
                )
            ).all()
        }
        if reg
        else {}
    )
    # ABC / press proposals: the INE code is in the proposal's event; department from the catalog.
    prop = [b["id"] for b in en_curso if b["origen"] != "registrado"]
    ine_de = (
        {
            str(p.id): (p.contenido.get("evento") or {}).get("municipio_ine")
            for p in (await session.scalars(select(Propuesta).where(Propuesta.id.in_(prop)))).all()
        }
        if prop
        else {}
    )
    ines = {v for v in ine_de.values() if v}
    dep_ine = (
        dict((await session.execute(
            select(Municipio.codigo_ine, Municipio.departamento).where(
                Municipio.codigo_ine.in_(ines)
            )
        )).all())
        if ines
        else {}
    )  # fmt: skip
    dep_ev.update({i: dep_ine.get(ine) for i, ine in ine_de.items() if dep_ine.get(ine)})

    def dep_bloqueo(b: dict) -> str | None:
        return dep_ev.get(b["id"]) or (dep_de.get(b["caso"]["id"]) if b["caso"] else None)

    deps = []
    for nombre in DEPARTAMENTOS:
        propios = [n for d, n in niveles if d == nombre]
        nivel = max((n for n in propios if n), key=NIVELES.index, default=None)
        deps.append({
            "nombre": nombre,
            "casos": len(propios),
            "bloqueos": sum(dep_bloqueo(b) == nombre for b in en_curso),
            "nivel": nivel,
        })  # fmt: skip

    # Urgent cases in Hoy's order, one entry per case.
    por_caso: dict[str, list[dict]] = {}
    for i in lista["items"]:
        if i.get("caso"):
            por_caso.setdefault(i["caso"]["id"], []).append(i)
    urgentes = list(por_caso.values())

    items_c = (await compromisos.listar(session, user, hoy))["items"]
    vencidos = [i for i in items_c if i["situacion"] == "vencido"]
    fin = (hoy + timedelta(days=sala.AGENDA_DIAS)).isoformat()
    proximos = [
        i
        for i in items_c
        if i["situacion"] in ("por_vencer", "en_plazo")
        and i["plazo"]
        and hoy.isoformat() <= i["plazo"] < fin
    ]
    vence = sorted(vencidos, key=lambda i: i["plazo"]) + sorted(proximos, key=lambda i: i["plazo"])

    actores, vistos = [], set()
    for items in urgentes:
        qp = next((i["quien_pide"] for i in items if i.get("quien_pide")), None) or {}
        for nombre, tipo in (
            (qp.get("organizacion"), "organización"),
            (qp.get("dirigente"), "dirigente"),
        ):
            if nombre and (nombre, items[0]["caso"]["id"]) not in vistos:
                vistos.add((nombre, items[0]["caso"]["id"]))
                caso = _caso_min(items[0]["caso"])
                actores.append({"nombre": nombre, "tipo": tipo, "caso": caso})

    hoy_dia = next((d for d in plazos["dias"] if d["fecha"] == hoy.isoformat()), None)
    res = {
        "fecha": hoy.isoformat(),
        "institucion": entidad.nombre if entidad else None,
        "cifras": {
            "bloqueos_activos": cifras["bloqueos_activos"],
            "casos_crisis": sum(n == "critico" for _, n in niveles),
            "compromisos_vencidos": cifras["compromisos_vencidos"],
            "casos_abiertos": len(activos),
            "plazos_hoy": hoy_dia["total"] if hoy_dia else 0,
            "notas_24h": len(tarjetas),
        },
        "departamentos": deps,
        "puntos_bloqueo": [
            {"id": b["id"], "lat": b["lat"], "lon": b["lon"], "departamento": dep_bloqueo(b)}
            for b in en_curso
            if b["lat"] is not None and b["lon"] is not None
        ],  # fmt: skip
        "casos": {
            "total": len(urgentes),
            "items": [
                {
                    **{k: its[0]["caso"][k] for k in ("id", "codigo", "titulo", "departamento")},
                    "nivel": its[0]["caso"]["riesgo_nivel"],
                    "porque": _porque(its[0]),
                }
                for its in urgentes[:MAX_CASOS]
            ],
        },  # fmt: skip
        "bloqueos": {
            "total": len(en_curso),
            "items": [
                {
                    "id": b["id"],
                    "lugar": b["titulo"],
                    "desde": (b["desde"] or "")[:10] or None,
                    "departamento": dep_bloqueo(b),
                    "caso": _caso_min(b["caso"]),
                }
                for b in en_curso[:MAX_BLOQUEOS]
            ],
        },  # fmt: skip
        "vence": {
            "total": len(vence),
            "items": [
                {
                    "fecha": i["plazo"],
                    "texto": i["texto"],
                    "vencido": i["situacion"] == "vencido",
                    "caso": _caso_min(i["caso"]),
                    "departamento": dep_de.get(i["caso"]["id"]),
                }
                for i in vence[:MAX_VENCE]
            ],
        },  # fmt: skip
        "prensa": {
            "total": len(tarjetas),
            "items": [
                {
                    "noticia_id": t["notas"][0]["noticia_id"] if t["notas"] else None,
                    "titulo": t["titulo"],
                    "medio": t["medio"],
                    "caso": None,
                    "departamento": None,
                }
                for t in tarjetas[:MAX_PRENSA]
            ],
        },  # fmt: skip
        "caso_del_dia": _caso_del_dia(urgentes[0]) if urgentes else None,
        "actores": actores[:MAX_ACTORES],
    }
    # Rule 3: free texts through the shared scrub; the board's own keys by hand.
    res = quitar_contactos_de(res)
    if cd := res["caso_del_dia"]:
        for k in ("que_se_respondio", "compromiso_pendiente", "si_no_se_atiende", "se_recomienda"):
            if cd[k]:
                cd[k] = quitar_contactos(cd[k], ci=True)
    return res


async def armar(session: AsyncSession, user: Usuario, ahora: datetime) -> dict:
    hoy = ahora.astimezone(LA_PAZ).date()
    unidad = user.entidad_id if user.rol == Rol.entidad else None
    clave = ("tablero_diario", user.institucion_id, user.rol, unidad, hoy)
    return await memo(clave, CACHE_S, lambda: _armar(session, user, ahora))
