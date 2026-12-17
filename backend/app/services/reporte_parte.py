"""Pure core of the 07:00 "Parte de situación": classifies cases by attention rule (no DB)."""

import uuid
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.agents.riesgo.rubrica import NIVELES
from app.core.config import settings
from app.core.dates import LA_PAZ
from app.models import Caso, Evento, Municipio, RiesgoHistorial, Seguimiento
from app.models.catalogs import TipoEvento
from app.models.evento import EstadoEvento
from app.services import consultas
from app.services.reporte_partes import _E, _GRIS
from app.services.riesgo import nivel_de, riesgo_vigente

# Most severe first: the cap cuts over this order, then by risk descending.
REGLAS = ("crisis", "subio", "vence", "sostenido")


@dataclass
class Donde:
    unidad: str
    dias_ahi: int | None
    dias_desde_ingreso: int | None


@dataclass
class CasoParte:
    id: str
    titulo: str
    fase: str | None
    estado: str
    riesgo: float | None
    nivel: str | None
    riesgo_ayer: float | None
    dias_sin_avance: int | None
    bloqueo_activo: bool
    escalado_sin_respuesta: bool
    vence_en_horas: float | None
    pide: str | None
    encargado: str | None
    donde: Donde | None
    recomienda: str | None
    nuevo_hoy: bool = False
    bloqueo_dias: int | None = None  # day N of the active blockade
    bloqueo_tramo: str | None = None  # e.g. "ruta troncal cortada"
    # the detailed card on PDF page 1
    quien_pide: str | None = None
    dirigente: str | None = None
    lugar: str | None = None  # "Yapacaní, Santa Cruz · ruta ..."
    puntos: list[tuple[str, str, str]] = field(default_factory=list)  # (text, pill, tone)
    si_no: str | None = None  # the recommender's "qué viene" for the case


@dataclass
class Entrada:
    caso: CasoParte
    regla: str
    motivo: str


def _rango(nivel: str | None) -> int:
    return NIVELES.index(nivel) if nivel in NIVELES else -1


def regla_de(c: CasoParte) -> tuple[str, str] | None:
    """The most severe rule the case trips, with its reason; None if it needs no attention."""
    if c.fase in ("crisis", "violencia") or c.bloqueo_activo:
        if not c.bloqueo_activo:
            return "crisis", f"fase {c.fase}"
        if c.bloqueo_dias:
            return "crisis", ", ".join(x for x in (f"Día {c.bloqueo_dias}", c.bloqueo_tramo) if x)
        return "crisis", "bloqueo activo"
    hoy, ayer = nivel_de(c.riesgo), nivel_de(c.riesgo_ayer)
    if ayer is not None and hoy is not None and _rango(hoy) > _rango(ayer):
        if c.vence_en_horas is not None and c.vence_en_horas < 0:
            return "subio", f"Plazo vencido hace {_dias(max(1, round(-c.vence_en_horas / 24)))}"
        return "subio", f"el riesgo subió de {ayer} a {hoy}"
    if c.escalado_sin_respuesta:
        return "vence", "escalado sin respuesta"
    if c.vence_en_horas is not None and c.vence_en_horas <= settings.reporte_parte_vence_horas:
        return "vence", "plazo vencido" if c.vence_en_horas < 0 else "plazo por vencer"
    if (
        c.nivel in ("alto", "critico", "crítico")
        and c.dias_sin_avance is not None
        and c.dias_sin_avance > settings.reporte_parte_sostenido_dias
    ):
        return "sostenido", f"{c.dias_sin_avance} días sin avance con riesgo {c.nivel}"
    return None


def armar(casos: list[CasoParte], movimiento: dict, viene: list[dict]) -> dict:
    entradas = [Entrada(c, *r) for c in casos if (r := regla_de(c))]
    entradas.sort(key=lambda e: (REGLAS.index(e.regla), -(e.caso.riesgo or 0)))
    n = len(entradas)
    # "en crisis" = crisis rule or critical risk; "escaló desde ayer" = risk level went up
    crisis = sum(e.regla == "crisis" or e.caso.nivel in ("critico", "crítico") for e in entradas)
    esc = sum(e.regla == "subio" for e in entradas)
    tope = settings.reporte_parte_max_casos
    if crisis:
        estado, titular = "rojo", f"{_pl(crisis, 'caso')} en crisis"
        if esc:
            titular += f", {_pl(esc, 'escaló', 'escalaron')} desde ayer"
    elif n:
        estado, titular = "amarillo", f"{_pl(n, 'caso requiere', 'casos requieren')} acción hoy"
    else:
        estado, titular = "verde", "Sin novedad: ningún caso requiere acción hoy"
    return {
        "estado": estado,
        "titular": titular,
        "movimiento": " · ".join(_mov(k, v) for k, v in movimiento.items() if v),
        "acciones": entradas[:tope],
        "mas": max(0, n - tope),
        "viene": viene[:5],
        "sin_novedad": len(casos) - n,
        "casos": [],
        "bloqueos": [],
    }


def _pl(n: int, uno: str, varios: str | None = None) -> str:
    """'1 caso' / '2 casos'; with `varios`, the singular/plural verb form is swapped whole."""
    if varios is None:
        return f"{n} {uno}" if n == 1 else f"{n} {uno}s"
    return f"{n} {uno if n == 1 else varios}"


def _mov(k: str, v: int) -> str:
    if k == "nuevos":
        return _pl(v, "nuevo", "nuevos")
    if k == "escalados":
        return _pl(v, "escaló", "escalaron")
    if k == "reactivados":
        return _pl(v, "reactivado", "reactivados")
    return f"{v} {k}"


_MESES = ("ene", "feb", "mar", "abr", "may", "jun", "jul", "ago", "sep", "oct", "nov", "dic")
_DIAS = ("Lun", "Mar", "Mié", "Jue", "Vie", "Sáb", "Dom")


def fecha_corta(d: date, anio: bool = True) -> str:
    """'17 nov 2026' / '17 nov'."""
    return f"{d.day} {_MESES[d.month - 1]}" + (f" {d.year}" if anio else "")


def asunto(parte: dict, hoy: date) -> str:
    return f"Parte de situación · {parte['estado'].upper()} · {fecha_corta(hoy)}"


# Items that are not a deadline of a point: their "plazo" is an announced measure's date.
_SIN_PLAZO_DE_PUNTO = ("bloqueo_activo", "medida_anunciada")


def _fecha(iso: str) -> datetime:
    d = datetime.fromisoformat(iso)
    return d if d.tzinfo else d.replace(tzinfo=LA_PAZ)


def _del_caso(items: list[dict], ahora: datetime) -> dict:
    """What the list says about one case: where it is, who holds it, what it asks, its deadline."""
    con_dueno = [i for i in items if (i.get("quien_lo_tiene") or {}).get("desde")]
    # the oldest holder first; "+N más" is added by the renderer
    primero = min(con_dueno, key=lambda i: i["quien_lo_tiene"]["desde"], default=None)
    primero = primero or next((i for i in items if i.get("quien_lo_tiene")), None)
    plazos = [
        (_fecha(i["plazo"]["fecha"]) - ahora).total_seconds() / 3600
        for i in items
        if i.get("plazo") and i["tipo"] not in _SIN_PLAZO_DE_PUNTO
    ]
    r = {
        "vence": min(plazos, default=None),
        "escalado": any(
            i["tipo"] == "escalado_en_gabinete"
            and not (i.get("quien_lo_tiene") or {}).get("respondio")
            for i in items
        ),
    }
    quien = next(
        (i["quien_pide"] for i in items if (i.get("quien_pide") or {}).get("organizacion")), {}
    )
    lug = next((i["donde"] for i in items if (i.get("donde") or {}).get("municipio")), {})
    lugar = ", ".join(x for x in (lug.get("municipio"), lug.get("departamento")) if x)
    if lugar and lug.get("texto") and lug["texto"] != lug.get("municipio"):
        lugar += f" · {lug['texto']}"
    r |= {
        "quien_pide": quien.get("organizacion"),
        "dirigente": quien.get("dirigente"),
        "lugar": lugar or None,
        "puntos": _puntos(items, ahora),
    }
    if primero is None:
        return r | {
            "donde": None, "encargado": None, "pide": None, "recomienda": None, "si_no": None
        }  # fmt: skip
    q = primero.get("quien_lo_tiene")
    t = primero.get("textos") or {}
    donde = None
    if q:
        desde = q.get("desde")
        donde = (
            q.get("unidad") or q.get("cargo") or "",
            (ahora - _fecha(desde)).days if desde else None,
        )
    encargado = ", ".join(x for x in ((q or {}).get("titular"), (q or {}).get("cargo")) if x)
    return r | {
        "donde": donde,
        "encargado": encargado or None,
        "pide": t.get("que_piden"),
        "recomienda": t.get("recomienda"),
        "si_no": t.get("que_viene"),
    }


_TIPOS_DE_PUNTO = (
    "punto_vencido",
    "punto_por_vencer",
    "compromiso_vencido",
    "compromiso_por_vencer",
)


def _puntos(items: list[dict], ahora: datetime) -> list[tuple[str, str, str]]:
    """Each demanded point with its state: overdue/expiring from the list, else answered/in time."""
    estado: dict[str, tuple[str, str]] = {}
    for i in items:
        texto = (i.get("objeto") or {}).get("texto")
        if i["tipo"] in _TIPOS_DE_PUNTO and texto and i.get("plazo"):
            h = (_fecha(i["plazo"]["fecha"]) - ahora).total_seconds() / 3600
            if h < 0:
                estado[texto] = (
                    f"vencido {int(-h // 24)} d" if h <= -24 else f"vencido {round(-h)} h",
                    "r",
                )
            else:
                estado[texto] = (f"vence {round(h)} h", "o")
    qp = next((i["que_piden"] for i in items if i.get("que_piden")), {})
    resp = qp.get("respondido") or []
    out = []
    for k, t in enumerate(qp.get("puntos") or []):
        if t in estado:
            out.append((t, *estado.pop(t)))
        elif k < len(resp) and resp[k]:
            out.append((t, "respondido", "g"))
        else:
            out.append((t, "en plazo", "n"))
    return out + [(t, *v) for t, v in estado.items()]  # commitments are not demands


async def cargar(
    session: AsyncSession, institucion_id: uuid.UUID, lista: dict, hoy: date, ahora: datetime
) -> dict:
    """Reads the institution's open cases (rule 8) and arms the parte; no query per case."""
    desde = ahora - timedelta(hours=24)
    casos = list(
        await session.scalars(
            select(Caso).where(
                Caso.institucion_propietaria_id == institucion_id,
                Caso.estado.not_in(("cerrado", "vigilancia")),
            )
        )
    )
    ids = [c.id for c in casos]
    ayer = dict(
        (
            await session.execute(
                select(RiesgoHistorial.caso_id, RiesgoHistorial.riesgo).where(
                    RiesgoHistorial.fecha == hoy - timedelta(days=1),
                    RiesgoHistorial.caso_id.in_(ids),
                )
            )
        ).all()
    )
    ultimo = dict(
        (
            await session.execute(
                select(Seguimiento.caso_id, func.max(Seguimiento.fecha))
                .where(Seguimiento.caso_id.in_(ids))
                .group_by(Seguimiento.caso_id)
            )
        ).all()
    )
    bloqueados = set(
        await session.scalars(
            select(Evento.caso_id).where(consultas.bloqueo_activo_sql(), Evento.caso_id.in_(ids))
        )
    )
    por_caso: dict[str, list[dict]] = {}
    for i in lista["items"]:
        if i.get("caso"):
            por_caso.setdefault(str(i["caso"]["id"]), []).append(i)

    partes = []
    for c in casos:
        d = _del_caso(por_caso.get(str(c.id), []), ahora)
        vigente = riesgo_vigente(c)
        sin_avance = ultimo.get(c.id) or c.updated_at.astimezone(LA_PAZ).date()
        partes.append(
            CasoParte(
                id=str(c.id),
                titulo=c.titulo,
                fase=c.fase,
                estado=c.estado,
                riesgo=vigente,
                nivel=nivel_de(vigente),
                riesgo_ayer=ayer.get(c.id),
                dias_sin_avance=(hoy - sin_avance).days,
                bloqueo_activo=c.id in bloqueados,
                escalado_sin_respuesta=d["escalado"],
                vence_en_horas=d["vence"],
                pide=d["pide"],
                encargado=d["encargado"],
                donde=d["donde"] and Donde(*d["donde"], (ahora - c.created_at).days),
                recomienda=d["recomienda"],
                nuevo_hoy=c.created_at >= desde,
                quien_pide=d["quien_pide"],
                dirigente=d["dirigente"],
                lugar=d["lugar"],
                puntos=d["puntos"],
                si_no=d["si_no"],
            )
        )
    a_vigilancia = await session.scalar(
        select(func.count()).where(
            Caso.institucion_propietaria_id == institucion_id,
            Caso.estado == "vigilancia",
            Caso.updated_at >= desde,
        )
    )
    # "escalated since yesterday": the ladder item's `cuando` is tope_desde (when it reached the
    # top), the same signal Hoy lists; distinct cases, not items.
    escalados = {
        i["caso"]["id"]
        for i in lista["items"]
        if i["tipo"] == "escalado_en_gabinete" and i.get("caso") and _fecha(i["cuando"]) >= desde
    }
    movimiento = {
        "nuevos": sum(p.nuevo_hoy for p in partes),
        "escalados": len(escalados),
        "a vigilancia": a_vigilancia,
    }
    parte = armar(partes, movimiento, [])
    # what is already an action today is not "coming" too
    en_acciones = {e.caso.id for e in parte["acciones"]}
    parte["viene"] = (await _viene(session, institucion_id, lista, ahora, en_acciones))[:5]
    parte["casos"] = [
        {"titulo": p.titulo, "nivel": p.nivel}
        for p in sorted(partes, key=lambda p: -(p.riesgo or 0))
        if p.nivel
    ]
    parte["bloqueos"] = [
        {
            "nombre": (i.get("donde") or {}).get("texto") or i["caso"]["titulo"],
            "desde": i.get("desde"),
        }
        for i in lista["items"]
        if i["tipo"] == "bloqueo_activo" and (i.get("donde") or i.get("caso"))
    ]
    return parte


async def _viene(
    session: AsyncSession, institucion_id, lista: dict, ahora: datetime, excluir: set[str]
) -> list[dict]:
    """Deadlines and announced measures between the "expires" and "coming" windows, by date.

    Each row: {"dia": "Jue 20", "mail": ..., "pdf": ..., "tipo": "plazo"|"anunciado",
    "titulo": ..., "campos": [(label, value), ...]} (the PDF card uses titulo and campos)."""
    desde = ahora + timedelta(hours=settings.reporte_parte_vence_horas)
    hasta = ahora + timedelta(hours=settings.reporte_parte_viene_horas)
    filas = [
        (_fecha(i["plazo"]["fecha"]), f"vence plazo de {i['caso']['titulo']}",
         f"plazo {i['caso']['titulo']}", "plazo", i["caso"]["titulo"], _campos_plazo(i, ahora))
        for i in lista["items"]
        if i.get("plazo")
        and i.get("caso")
        and str(i["caso"]["id"]) not in excluir
        and i["tipo"] not in _SIN_PLAZO_DE_PUNTO
    ]  # fmt: skip
    eventos = await session.execute(
        select(
            Evento.inicio,
            Caso.titulo,
            Evento.ruta,
            Evento.caso_id,
            TipoEvento.nombre,
            Municipio.nombre,
            Evento.fuentes,
        )  # fmt: skip
        .outerjoin(Caso, Caso.id == Evento.caso_id)
        .outerjoin(TipoEvento, TipoEvento.codigo == Evento.tipo_evento_id)
        .outerjoin(Municipio, Municipio.codigo_ine == Evento.municipio_ine)
        .where(
            Evento.institucion_id == institucion_id,
            Evento.estado == EstadoEvento.anunciado,
            Evento.fusionado_en_id.is_(None),
            Evento.inicio.between(desde, hasta),
        )
    )
    for inicio, titulo, ruta, caso_id, tipo, muni, fuentes in eventos:
        if str(caso_id) in excluir:
            continue
        nombre = titulo or ruta or "sin caso"
        cab = ", ".join(x for x in ((tipo or "medida de presión").lower(), muni) if x)
        campos = [("Dónde", " · ".join(x for x in (muni, ruta) if x))] if muni or ruta else []
        fuente = _pl(len(fuentes), "nota") if fuentes else ""
        fuente = f"prensa ({fuente})" if fuente else ""
        if caso_id is None:
            fuente = " · ".join(x for x in (fuente, "sin caso abierto en el SIGC") if x)
        if fuente:
            campos.append(("Fuente", fuente))
        filas.append((inicio, f"medida de presión anunciada, {nombre}",
                      f"medida de presión, {nombre}", "anunciado", cab, campos))  # fmt: skip
    filas = sorted((f for f in filas if desde <= f[0] <= hasta), key=lambda x: (x[0], x[1]))
    out = []
    for f, mail, pdf, tipo, titulo, campos in filas[:5]:
        d = f.astimezone(LA_PAZ)
        out.append({
            "dia": f"{_DIAS[d.weekday()]} {d.day}", "mail": mail, "pdf": pdf,
            "tipo": tipo, "titulo": titulo, "campos": campos,
        })  # fmt: skip
    return out


def _campos_plazo(i: dict, ahora: datetime) -> list[tuple[str, str]]:
    """Who asks, what expires and where it sits, for a deadline in 'Se viene'."""
    campos = []
    if org := (i.get("quien_pide") or {}).get("organizacion"):
        campos.append(("Quién pide", org))
    if texto := (i.get("objeto") or {}).get("texto"):
        qp = i.get("que_piden") or {}
        pend = (qp.get("total") or 0) - (qp.get("respondidos") or 0)
        if qp.get("total"):
            pts = "punto" if qp["total"] == 1 else "puntos"
            pe = "pendiente" if pend == 1 else "pendientes"
            texto += f" ({pend} de {qp['total']} {pts} {pe})"
        campos.append(("Qué vence", texto))
    q = i.get("quien_lo_tiene") or {}
    if u := q.get("unidad") or q.get("cargo"):
        if q.get("desde"):
            u += f" hace {_dias((ahora - _fecha(q['desde'])).days)}"
        campos.append(("Dónde está", u))
    return campos


# ---- writing: plain text, HTML mail, WhatsApp, PDF fragments ----------------------------------
# Wording and layout follow the mockups Álvaro approved (17/11/2026); nothing else is added.

_OK, _ALTO, _NEUTRO = "#e24b4a", "#ef9f27", "#888780"
_PILL = {  # tone -> (background, text)
    "r": ("#fbe4e3", "#a32d2d"),
    "o": ("#fcf0dc", "#854f0b"),
    "g": ("#dcf3ec", "#0f6e56"),
    "n": ("#ececea", "#5f5e5a"),
}
_BARRA = {"rojo": "r", "amarillo": "o", "verde": "g"}
_EMOJI = {"rojo": "🔴", "amarillo": "🟡", "verde": "🟢"}


def _p(txt: str, tono: str, px: int = 12) -> str:
    bg, fg = _PILL[tono]
    return (
        f'<span style="font-size:{px}px;padding:2px 8px;border-radius:8px;white-space:nowrap;'
        f'background:{bg};color:{fg}">{_E(txt)}</span>'
    )


def _dias(n: int) -> str:
    return f"{n} {'día' if n == 1 else 'días'}"


def _detenido(d: Donde) -> bool:
    return d.dias_ahi is not None and d.dias_ahi >= settings.reporte_parte_detenido_dias


def _etiqueta(e: Entrada, mail: bool) -> tuple[str, str]:
    """(text, tone): red for crisis/rose, orange for the rest."""
    c = e.caso
    if e.regla == "crisis":
        return "EN CRISIS", "r"
    if e.regla == "subio":
        t = "SUBIÓ HOY"
        if mail and c.riesgo_ayer is not None and c.nivel:
            t += f" · {_nom(nivel_de(c.riesgo_ayer))}→{_nom(c.nivel)}"
        return t, "o"
    if e.regla == "vence":
        h = c.vence_en_horas
        if h is None:
            return "SIN RESPUESTA", "o"
        return ("VENCIDO", "o") if h < 0 else (f"SE VENCE · {round(h)} h", "o")
    return f"{c.dias_sin_avance} DÍAS SIN AVANCE", "o"


def _nom(nivel: str | None) -> str:
    return "crítico" if nivel == "critico" else (nivel or "")


def _borde(e: Entrada) -> str:
    return _OK if e.regla in ("crisis", "subio") else _ALTO


def _por(c: CasoParte) -> str:
    """ "Pide: X · Encargado: Y", only the parts that exist."""
    p = []
    if c.pide:
        p.append(f"Pide: {c.pide}")
    if c.encargado:
        p.append(f"Encargado: {c.encargado}")
    return " · ".join(p)


def _cap(s: str) -> str:
    return s[:1].upper() + s[1:]


def _sin_novedad(parte: dict) -> str:
    n = parte["sin_novedad"]
    return f"{n} {'caso estable' if n == 1 else 'casos estables'}"


def _mas(parte: dict) -> str:
    return f"y {parte['mas']} más en el anexo" if parte["mas"] else ""


_ANEXO = (
    "Anexo: resumen, casos y bloqueos completos (el reporte de tres partes de hoy), "
    "más abajo en este mismo correo."
)


def texto(parte: dict, hoy: date) -> str:
    o = [f"Estado general: {parte['estado'].upper()} — {parte['titular']}"]
    if parte["movimiento"]:
        o.append(f"Desde ayer: {parte['movimiento']}")
    if parte["acciones"]:
        o += ["", "REQUIEREN ACCIÓN HOY"]
        for i, e in enumerate(parte["acciones"], 1):
            c = e.caso
            o += ["", f"{i}. {c.titulo} [{_etiqueta(e, True)[0]}]", f"   {_cap(e.motivo)}"]
            d = c.donde
            if d is None:
                o.append("   Dónde está: sin ubicación registrada")
            else:
                s = f"   Dónde está: {d.unidad}"
                if d.dias_ahi is not None:
                    s += f" hace {_dias(d.dias_ahi)}" + (" · detenido" if _detenido(d) else "")
                if d.dias_desde_ingreso is not None:
                    s += f" · {_dias(d.dias_desde_ingreso)} desde el ingreso"
                o.append(s)
            if _por(c):
                o.append(f"   {_por(c)}")
            if c.recomienda:
                o.append(f"   Se recomienda: {c.recomienda}")
        if parte["mas"]:
            o += ["", _mas(parte)]
    if parte["viene"]:
        o += ["", "SE VIENE (72 H)", *(f"- {v['dia']}: {v['mail']}" for v in parte["viene"])]
    if parte["sin_novedad"]:
        o += ["", "SIN NOVEDAD", _sin_novedad(parte)]
    o += ["", _ANEXO]
    return "\n".join(o)


def _h_sec(t: str) -> str:
    return (
        f'<div style="font-size:11px;letter-spacing:.06em;text-transform:uppercase;'
        f'color:{_GRIS};margin:16px 0 6px">{_E(t)}</div>'
    )


def _h_donde(d: Donde | None) -> str:
    if d is None:
        return _p("sin ubicación registrada", "n")
    s = _E(d.unidad)
    if d.dias_ahi is not None:
        det = _detenido(d)
        s += " hace " + _p(f"{_dias(d.dias_ahi)} · detenido" if det else _dias(d.dias_ahi),
                           "r" if det else "n")  # fmt: skip
    if d.dias_desde_ingreso is not None:
        s += f" · {_dias(d.dias_desde_ingreso)} desde el ingreso"
    return s


def _h_caso(i: int, e: Entrada) -> str:
    c = e.caso
    et, tono = _etiqueta(e, True)
    small = f'style="color:{_GRIS};margin-top:4px;font-size:13px"'
    filas = [f'<div style="color:{_GRIS};font-size:13px">{_E(_cap(e.motivo))}</div>']
    filas.append(
        f'<div style="margin-top:6px;font-size:13px"><b>Dónde está:</b> {_h_donde(c.donde)}</div>'
    )
    if _por(c):
        filas.append(f"<div {small}>{_E(_por(c))}</div>")
    if c.recomienda:
        filas.append(f"<div {small}>Se recomienda: {_E(c.recomienda)}</div>")
    return (
        f'<div style="border-left:3px solid {_borde(e)};padding:10px 12px;margin:8px 0;'
        f'background:#f5f5f4;border-radius:0 8px 8px 0"><b>{i}. {_E(c.titulo)}</b> '
        f"{_p(et, tono)}{''.join(filas)}</div>"
    )


def html(parte: dict, hoy: date) -> str:
    bg, fg = _PILL[_BARRA[parte["estado"]]]
    o = [
        '<!doctype html><html lang="es"><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width,initial-scale=1"></head>'
        '<body style="margin:0;padding:0;background:#ffffff">'
        '<div style="max-width:640px;margin:0 auto;padding:16px;font-family:Arial,Helvetica,'
        'sans-serif;font-size:14px;line-height:1.45;color:#101828">'
        f'<div style="padding:10px 12px;border-radius:8px;font-weight:bold;background:{bg};'
        f'color:{fg}">Estado general: {_E(parte["estado"].upper())} — {_E(parte["titular"])}</div>'
    ]
    if parte["movimiento"]:
        o.append(
            f'<div style="color:{_GRIS};font-size:13px;margin-top:8px">'
            f"Desde ayer: {_E(parte['movimiento'])}</div>"
        )
    if parte["acciones"]:
        o.append(_h_sec("Requieren acción hoy"))
        o += [_h_caso(i, e) for i, e in enumerate(parte["acciones"], 1)]
        if parte["mas"]:
            o.append(f'<div style="font-size:13px">{_E(_mas(parte))}</div>')
    if parte["viene"]:
        o.append(_h_sec("Se viene (72 h)"))
        o += [
            '<div style="padding:6px 0;border-bottom:1px solid #e5e5e3;font-size:13px">'
            f'<span style="display:inline-block;min-width:60px">{_E(v["dia"])}</span>'
            f"{_E(v['mail'])}</div>"
            for v in parte["viene"]
        ]
    if parte["sin_novedad"]:
        o.append(_h_sec("Sin novedad") + _p(_sin_novedad(parte), "g"))
    o.append(
        '<div style="margin-top:16px;padding:10px 12px;border:1px dashed #b4b2a9;'
        f'border-radius:8px;color:{_GRIS};font-size:13px">{_E(_ANEXO)}</div>'
        "</div></body></html>"
    )
    return "".join(o)


def whatsapp(parte: dict, hoy: date) -> str:
    o = [f"*{_EMOJI[parte['estado']]} Parte de situación · {fecha_corta(hoy, False)}*",
         f"{parte['titular']}.", "", "Hoy:"]  # fmt: skip
    for i, e in enumerate(parte["acciones"], 1):
        c, d = e.caso, e.caso.donde
        if d is None:
            ub = "sin ubicación"
        elif d.dias_ahi is None:
            ub = d.unidad
        else:
            ub = f"{d.unidad}, {_dias(d.dias_ahi)}" + (" (detenido)" if _detenido(d) else "")
        o.append(f"{i}. {c.titulo} — {ub}" + (f" · {c.encargado}" if c.encargado else ""))
    if parte["mas"]:
        o.append(f"y {parte['mas']} más en el correo")
    o += ["", "Detalle en el correo."]
    return "\n".join(o)


# ---- PDF fragments (CSS lives in reporte_pdf) ------------------------------------------------


def _c_pill(txt: str, tono: str) -> str:
    return f'<span class="pill {tono}">{_E(txt)}</span>'


def _grilla(filas: list[tuple[str, str]]) -> str:
    """Label/value grid; values come already escaped."""
    if not filas:
        return ""
    celdas = "".join(f"<span>{k}</span><div>{v}</div>" for k, v in filas)
    return f'<div class="g2">{celdas}</div>'


def html_pdf(parte: dict, hoy: date) -> str:
    """Page 1 of the PDF: the parte, shorter than the mail (no 'Desde ayer', no recommendation)."""
    o = [
        '<section class="parte"><h1>Parte de situación</h1>'
        f'<div class="bar {_BARRA[parte["estado"]]}">{_E(parte["estado"].upper())} — '
        f"{_E(parte['titular'])}</div>"
    ]
    if parte["acciones"]:
        o.append('<div class="sec">Requieren acción hoy</div>')
    for i, e in enumerate(parte["acciones"], 1):
        c, d = e.caso, e.caso.donde
        et, tono = _etiqueta(e, False)
        por_que = "" if e.regla == "vence" else f'<div class="why">{_E(_cap(e.motivo))}</div>'
        g = []  # (label, already-escaped value)
        if c.quien_pide:
            g.append(("Quién pide", _E(c.quien_pide) + (
                f" · encabeza: {_E(c.dirigente)}" if c.dirigente else "")))  # fmt: skip
        if c.lugar:
            g.append(("Dónde", _E(c.lugar)))
        if c.puntos:
            li = "".join(f"<li>{_E(t)} {_c_pill(p, tn)}</li>" for t, p, tn in c.puntos)
            g.append(("Qué piden", f'<ul class="pts">{li}</ul>'))
        if d is None:
            g.append(("Dónde está", _c_pill("sin ubicación registrada", "n")))
        else:
            ub = _E(d.unidad)
            if d.dias_ahi is not None:
                ub += f" hace {_dias(d.dias_ahi)}" + (
                    " " + _c_pill("detenido", "r") if _detenido(d) else ""
                )
            if d.dias_desde_ingreso is not None:
                ub += f" · {_dias(d.dias_desde_ingreso)} desde el ingreso"
            g.append(("Dónde está", ub))
        if c.encargado:
            g.append(("Encargado", _E(c.encargado)))
        if c.pide:
            g.append(("Hoy pide", _E(c.pide)))
        if c.si_no:
            g.append(("Si no se responde", _E(c.si_no)))
        rec = ""
        if c.recomienda:
            rec = f'<div class="rec"><b>Se recomienda:</b> {_E(c.recomienda)}</div>'
        borde = "" if e.regla in ("crisis", "subio") else " o"
        o.append(
            f'<div class="act{borde}"><b>{i}. {_E(c.titulo)}</b> {_c_pill(et, tono)}{por_que}'
            f"{_grilla(g)}{rec}</div>"
        )
    if parte["mas"]:
        o.append(f"<p>{_E(_mas(parte))}</p>")
    if parte["viene"]:
        o.append('<div class="sec">Se viene (72 h)</div>')
        for v in parte["viene"]:
            pill = _c_pill("plazo", "o") if v.get("tipo") == "plazo" else _c_pill("anunciado", "r")
            campos = [(k, _E(x)) for k, x in v.get("campos") or []]
            o.append(
                f'<div class="vcard"><b>{_E(v["dia"])} · {_E(v.get("titulo") or v["pdf"])}</b> '
                f"{pill}{_grilla(campos)}</div>"
            )
    if parte["sin_novedad"]:
        o.append('<div class="sec">Sin novedad</div>' + _c_pill(_sin_novedad(parte), "g"))
    o.append("</section>")
    return "".join(o)


def _dias_retraso(n: int | None) -> str:
    return "—" if not n else f"{n} d"


def _pill_retraso(n: int | None) -> str:
    return _c_pill(_dias_retraso(n), "n" if not n else ("r" if n >= 30 else "o"))


def _tabla_pendientes(cifras: dict) -> str:
    """Pending cases per viceministerio, its tuición entities and own units, with the delay."""
    vs = cifras.get("viceministerios") or []
    if not vs:
        return ""
    o = [
        '<div class="sec">Pendientes por viceministerio y unidad · con retraso</div>',
        '<table class="pend"><tr><th>Viceministerio / unidad</th><th>Pend.</th><th>Venc.</th>'
        "<th>Retraso máx.</th><th>Retraso prom.</th></tr>",
    ]

    def fila(clase: str, nombre: str, g: dict) -> str:
        return (
            f'<tr class="{clase}"><td>{_E(nombre)}</td><td>{g["pendientes"]}</td>'
            f'<td>{g["vencidos"]}</td><td>{_pill_retraso(g.get("retraso_max"))}</td>'
            f'<td>{_dias_retraso(g.get("retraso_prom"))}</td></tr>'
        )

    for v in vs[:5]:
        o.append(fila("v", v["corto"], v))
        o += [fila("s", f"{t['entidad']} (tuición)", t) for t in v["tuicion"]]
        p = v.get("propios") or {}
        if p.get("vencidos"):  # own units only show when something there is overdue
            o.append(fila("s", p.get("unidad") or "Dirección propia", p))
    o.append("</table>")
    if len(vs) > 5:
        o.append(f'<div class="sub">y {len(vs) - 5} viceministerios más</div>')
    o.append(
        '<div class="sub">Ordenado por pendientes. Retraso = días desde el plazo vencido. '
        "Solo cuenta lo no cerrado.</div>"
    )
    return "".join(o)


def dia_bloqueo(b: dict, hoy: date) -> str:
    """«día N» of an active blockade (day 1 = the day it started), or "" without a start."""
    if not b["desde"]:
        return ""
    return f"día {(hoy - _fecha(b['desde']).astimezone(LA_PAZ).date()).days + 1}"


def html_anexo_pdf(parte: dict, hoy: date, cifras: dict | None = None) -> str:
    """Page 3 of the PDF: every active case with its risk, the active blockades and, when the
    dashboard figures are given, the pending-by-unit table."""
    o = ['<section class="anexo"><h1>Anexo</h1>']
    if parte["casos"]:
        o.append('<div class="sec">Casos</div>')
        o += [
            f'<div class="row"><span>{_E(c["titulo"])}</span>'
            f"{_c_pill(_nom(c['nivel']), {'critico': 'r', 'alto': 'o'}.get(c['nivel'], 'n'))}</div>"
            for c in parte["casos"]
        ]
    if parte["bloqueos"]:
        o.append('<div class="sec">Bloqueos</div>')
        for b in parte["bloqueos"]:
            n = dia_bloqueo(b, hoy)
            o.append(f'<div class="row"><span>{_E(b["nombre"])}</span><span>{n}</span></div>')
    if cifras:
        o.append(_tabla_pendientes(cifras))
    o.append("</section>")
    return "".join(o)
