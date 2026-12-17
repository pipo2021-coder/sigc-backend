"""The daily report in three parts: summary, cases, blockades (REPORTE_URGENTE_FORMATO).

CASOS and BLOQUEOS read like the /hoy agenda: bands (Ahora, Ya venció, Mañana, Pasado mañana,
then dates) with one card per case, the same labels in the same order as the panel. There is no
"decision" band: an authority decision is not part of the flow (Álvaro, 11/11); a case sits in
the band its real urgency gives it, and what the recommender suggests is an informative line.
"""

import re
from datetime import date, datetime, timedelta
from html import escape

from app.core.config import settings
from app.core.dates import LA_PAZ
from app.services.reporte_urgente import (
    _DIAS,
    _MESES,
    _donde,
    _enlace,
    _otra_fila,
    _por_caso,
    _titulo,
)

_ESCALADO = ("escalado_en_gabinete",)  # a live alert: never the card, nor an "además" row
_MEDIDA = ("bloqueo_activo", "medida_anunciada")
_ROJO, _AMBAR, _GRIS = "#b42318", "#b54708", "#475467"
# the /hoy panel's light theme (styles.scss): solid band headers, cards tinted by severity
_PANEL = {
    "alerta": "#d4202d", "ambar": "#a86100", "texto": "#262a2e", "muted": "#5f6670",
    "borde": "#c9c3b6", "falta": "#9d1a3b",
    "rojo": ("#d4202d", "#f9e1e4", "#9d1a3b"),
    "naranja": ("#a86100", "#fbefd0", "#7a5a00"),
    "otro": ("#5f6670", "#f3f0e9", "#262a2e"),
}  # fmt: skip
_BANDAS = (("ahora", "Ahora"), ("vencido", "Ya venció"), ("manana", "Mañana"),
           ("pasado", "Pasado mañana"))  # fmt: skip
_ROJAS = ("ahora", "vencido")
# ABC road text: "Ruta 4 · tramo A – B (DEPTO) · km 6.6 del tramo (nota)"
_ABC = re.compile(
    r"^(?P<ruta>.+?) · tramo (?P<tramo>.+?)(?: \((?P<depto>[^)]+)\))? · (?P<km>km [\d.,]+)"
    r" del tramo(?: \((?P<nota>[^)]+)\))?$"
)
_DEPTOS = {"POTOSI": "Potosí", "LA PAZ": "La Paz", "SANTA CRUZ": "Santa Cruz"}
_SEP = "=" * 32


def _punto(t: str) -> str:
    t = t.strip()
    return t if t.endswith((".", "?", "!")) else t + "."


_MAX_PUNTOS = 3


def _cortar(texto_: str, n: int = 140) -> str:
    """At most ~n characters, cut at a word boundary."""
    texto_ = " ".join(texto_.split())
    if len(texto_) <= n:
        return texto_
    return texto_[:n].rsplit(" ", 1)[0].rstrip(",;:. ") + "…"


def _dt(iso: str) -> datetime:
    return datetime.fromisoformat(iso).astimezone(LA_PAZ)


def _dia(iso: str | None) -> str | None:
    return f"{_dt(iso).date():%d/%m}" if iso else None


def _hace(iso: str | None, ahora: datetime | None) -> str | None:
    """'2 días 10 h' since `iso`; None without a cut time (old lists) or in the future."""
    if not iso or ahora is None:
        return None
    s = int((ahora - _dt(iso)).total_seconds())
    if s < 0:
        return None
    dias, horas = s // 86400, (s % 86400) // 3600
    if dias:
        return f"{dias} {'día' if dias == 1 else 'días'}" + (f" {horas} h" if horas else "")
    return f"{horas} h" if horas else "menos de 1 h"


def _corte(lista: dict) -> datetime | None:
    """The moment the list was armed: its window ends 48 h later (urgencias.VENTANA)."""
    try:
        return datetime.fromisoformat(lista["hasta"]).astimezone(LA_PAZ) - timedelta(hours=48)
    except (KeyError, TypeError, ValueError):
        return None


def _lugar(g: list[dict]) -> str:
    """Short name: the title's prefix ("Pucarani: ..."), else the place."""
    titulo = _titulo(g[0])
    corto = titulo.split(":")[0] if ":" in titulo else ""
    return (corto if 0 < len(corto) <= 40 else "") or _donde(g[0]) or titulo


def _anunciada(it: dict) -> str:
    """«anunciada: en 23 h», «anunciada (10/11): ¿empezó?»: the /hoy text already starts with
    «anunciado», here in the feminine of «medida» and said once (B4-13)."""
    texto_ = (it.get("plazo") or {}).get("texto") or ""
    if texto_.startswith("anunciado"):
        return "anunciada" + texto_[len("anunciado") :]
    return f"anunciada {texto_}".rstrip()


def _carretera(it: dict) -> tuple[str, str, str]:
    """(department, place, since) for a measure without a case; place is "" when unknown."""
    d = it.get("donde") or {}
    texto = d.get("texto") or ""
    m = _ABC.match(texto)
    desde = _dia(it.get("desde"))
    cuando = f"desde el {desde}" if desde else "sin fecha de inicio"
    if it["tipo"] == "medida_anunciada":
        cuando = _anunciada(it)
    if m:
        depto = (m["depto"] or "").upper()
        lugar = f"{m['ruta']} · {m['tramo'].title()}, {m['km']}"
        if m["nota"]:
            lugar += f" ({m['nota']})"
        return _DEPTOS.get(depto, depto.title()) or d.get("departamento") or "Otros", lugar, cuando
    if texto:
        return d.get("departamento") or "Otros", re.sub(r"\s*\([^)]*\)", "", texto), cuando
    return "Lugar sin registrar", "", cuando


# ---- agenda --------------------------------------------------------------------------------


def _banda_item(it: dict, hoy: date) -> str:
    """Band of one row; an escalation to Gabinete keeps the panel's (Ahora)."""
    if it["tipo"] == "medida_anunciada" or it.get("banda") == "luego":
        dia = date.fromisoformat(it["cuando"][:10]) if "T" not in it["cuando"] else (
            _dt(it["cuando"]).date()
        )  # fmt: skip
        dias = (dia - hoy).days
        return "ahora" if dias <= 0 else "manana" if dias == 1 else "pasado" if dias == 2 else (
            f"luego:{dia.isoformat()}"
        )  # fmt: skip
    return it.get("banda") or "ahora"


def _orden(banda: str) -> tuple:
    claves = [k for k, _ in _BANDAS]
    return (claves.index(banda), "") if banda in claves else (len(claves), banda)


def _banda_grupo(g: list[dict], hoy: date) -> str:
    return min((_banda_item(i, hoy) for i in g), key=_orden)


def _principal(g: list[dict]) -> dict:
    return next(
        (i for t in ("bloqueo_activo", "medida_anunciada") for i in g if i["tipo"] == t),
        next((i for i in g if i["tipo"] not in _ESCALADO), g[0]),
    )


def _de_caso(g: list[dict], clave: str):
    return next((i.get(clave) for i in g if i.get(clave)), None)


def _sub(it: dict, banda: str) -> str:
    if it["tipo"] == "bloqueo_activo" and it.get("desde"):
        return f"desde {_dt(it['desde']):%H:%M} del {_dt(it['desde']):%d/%m}"
    if it["tipo"] == "medida_anunciada":
        return _anunciada(it)
    if it["tipo"] == "riesgo_subio":
        return "el riesgo subió"
    if it["tipo"] == "escalado_en_gabinete":
        return "escalado a Jefatura de Gabinete"
    return (it.get("plazo") or {}).get("texto") or ""


def _campos(g: list[dict], it: dict, ahora: datetime | None) -> list[tuple[str, list]]:
    """(label, [(text, missing_on_our_side)]) in the panel's order, only those that apply."""
    campos: list[tuple[str, list]] = []
    d = it.get("donde") or {}
    if d.get("texto"):
        extra = d.get("departamento")
        texto = d["texto"] + (f" · {extra}" if extra and extra not in d["texto"] else "")
        mas = [
            (o.get("donde") or {}).get("texto") or "sin ubicación"
            for o in g
            if o is not it and o["tipo"] == it["tipo"] == "bloqueo_activo"
        ]
        if mas:  # one card per case: its other blockade points are named, not lost
            texto += f"; también: {'; '.join(mas)}"
        campos.append(("Dónde", [(texto, False)]))
    if it.get("desde") and it["tipo"] != "medida_anunciada":  # an announced one has not started
        texto = f"{_dt(it['desde']):%d/%m/%Y %H:%M}"
        hace = _hace(it["desde"], ahora) if it["tipo"] == "bloqueo_activo" else None
        campos.append(("Desde cuándo", [(texto + (f", hace {hace}" if hace else ""), False)]))
    qp = _de_caso(g, "quien_pide")
    if qp and qp.get("organizacion"):
        partes = qp["organizacion"] + (f" ({qp['sigla']})" if qp.get("sigla") else "")
        if qp.get("personas"):
            partes += f" · {_n(qp['personas'], 'persona', 'personas')}"
        campos.append(("Quién pide", [(partes, False)]))  # never the leader's name (rule 3)
    q = _de_caso(g, "que_piden")
    t = _de_caso(g, "textos") or {}
    obj = it.get("objeto")
    if obj and obj.get("texto"):  # the point or promise this row is about, before the rest
        rotulo = "Promesa" if obj["tipo"] == "compromiso" else "Punto"
        num = f" {obj['numero']}" if obj.get("numero") else ""
        campos.append((f"{rotulo}{num}", [(_cortar(obj["texto"]), False)]))
    if q and q.get("puntos"):
        puntos = [p for p in q["puntos"] if not (obj and p == obj.get("texto"))]
        resto = len(puntos) - _MAX_PUNTOS
        piden = "; ".join(_cortar(p) for p in puntos[:_MAX_PUNTOS])
        if resto > 0:
            piden += f" y {resto} más"
        total = q["total"]
        campos.append(("Qué piden", [
            (piden + " ", False),
            (f"({q['respondidos']} de {total} {'respondido' if total == 1 else 'respondidos'})",
             q["respondidos"] == 0),
        ]))  # fmt: skip
    elif t.get("que_piden"):
        campos.append(("Qué piden", [(t["que_piden"], False)]))
    h = it.get("quien_lo_tiene") or _de_caso(g, "quien_lo_tiene")
    if h:
        quien = [x for x in (h.get("unidad"), h.get("cargo"), h.get("titular")) if x]
        if h.get("interno"):
            quien.append(f"int. {h['interno']}")
        segs = [(" · ".join(quien), False)]
        if (lleva := _hace(h.get("desde"), ahora)) is not None:
            segs.append((f" · lo tiene hace {lleva}", False))
        segs.append((" · respondió", False) if h.get("respondio") else (" · ", False))
        if not h.get("respondio"):
            segs.append(("sin respuesta", True))
        if h.get("antes"):
            segs.append((f" · antes: {h['antes']}", False))
        campos.append(("Quién lo tiene", segs))
    otros = [o for o in g if o is not it and o["tipo"] not in (*_ESCALADO, *_MEDIDA)]
    plazo = (it.get("plazo") or {}).get("texto")
    if plazo or otros:
        texto = plazo or ""
        if otros:
            ademas = "; ".join(dict.fromkeys(_otra_fila(o) for o in otros))
            texto = f"{texto} · además: {ademas}" if texto else ademas
        campos.append(("Plazo", [(texto, False)]))
    dlg = _de_caso(g, "dialogo")
    if dlg:
        texto = "Mesa instalada" if dlg.get("mesa") else "Sin mesa instalada"
        if dlg.get("ultimo_contacto"):
            texto += f" · último contacto {_dia(dlg['ultimo_contacto'])}"
        if dlg.get("ultima_reunion"):
            texto += f" · última reunión {_dia(dlg['ultima_reunion'])}"
        campos.append(("Diálogo", [(texto, False)]))
    a = it.get("afecta")
    if a:
        partes = [
            a.get("personas") and _n(a["personas"], "persona", "personas"),
            a.get("escuelas") and _n(a["escuelas"], "escuela", "escuelas"),
            ", ".join(a.get("servicios") or []),
            a.get("desvio_km") and f"desvío de {a['desvio_km']} km",
            *[p["nombre"] for p in a.get("proyectos") or []],
        ]
        if texto := " · ".join(str(p) for p in partes if p):
            campos.append(("Afecta", [(texto, False)]))
    return campos


def _ficha(g: list[dict], banda: str, ahora: datetime | None) -> dict:
    it = _principal(g)
    t = _de_caso(g, "textos") or {}
    titulo = _titulo(it) or (it.get("donde") or {}).get("texto") or ""
    ia_t = bool(t.get("ia"))  # the recommender's cache, unreviewed (B4-23)
    q = _de_caso(g, "que_piden")
    ia = set()
    if ia_t or it.get("ia"):  # a measure the press agent created and nobody validated
        ia.add("titulo")
    if ia_t and t.get("que_piden") and not (q and q.get("puntos")):
        ia.add("Qué piden")
    if ia_t and t.get("que_hacemos"):
        ia.add("Qué hacemos")
    if t.get("recomienda"):  # always the recommender's
        ia.add("Se recomienda")
    return {
        "ia": ia,
        "banda": banda,
        "severidad": it.get("severidad") or "otro",
        "sub": _sub(it, banda),
        "titulo": titulo,
        "campos": _campos(g, it, ahora),
        "hacemos": t.get("que_hacemos") or it.get("que_hacemos"),
        "recomienda": t.get("recomienda"),
    }


def _agenda(grupos: list[list[dict]], hoy: date, ahora) -> list[dict]:
    """[{key, titulo, rojo, fichas}] in band order; an empty band is not there."""
    por_banda: dict[str, list] = {}
    for g in grupos:
        banda = _banda_grupo(g, hoy)
        por_banda.setdefault(banda, []).append(_ficha(g, banda, ahora))
    nombres = dict(_BANDAS)
    return [
        {
            "key": k,
            "titulo": nombres.get(k) or f"{date.fromisoformat(k[6:]):%d/%m/%Y}",
            "rojo": k in _ROJAS,
            "fichas": por_banda[k],
        }
        for k in sorted(por_banda, key=_orden)
    ]


def armar(lista: dict, hoy: date | None = None) -> dict:
    """Group the /hoy list into the three parts; every case lands in exactly one place.

    A case with a pressure measure is told whole under BLOQUEOS (as on /hoy)."""
    ahora = _corte(lista)
    hoy = hoy or (ahora.date() if ahora else date.today())
    casos, medidas, sin_caso = [], [], []
    # The week's announced measures outside the 48 h agenda are told too: the phrase and the
    # «anunciados en 7 días» figure of /hoy count them (B4-04).
    filas = [*lista["items"], *lista.get("anunciados_semana", [])]
    for g in _por_caso(filas):
        if not g[0].get("caso"):
            sin_caso += g
        elif {i["tipo"] for i in g} & set(_MEDIDA):
            medidas.append(g)
        else:
            casos.append(g)
    # (place, since, ia): `ia` = taken from the press by the AI and validated by nobody yet
    carreteras: dict[str, list[tuple[str, str, bool]]] = {}
    for it in sin_caso:
        depto, lugar, cuando = _carretera(it)
        carreteras.setdefault(depto, []).append((lugar, cuando, bool(it.get("ia"))))
    if "Lugar sin registrar" in carreteras:  # last, whatever the order rows came in
        carreteras["Lugar sin registrar"] = carreteras.pop("Lugar sin registrar")
    activos = [i for i in filas if i["tipo"] == "bloqueo_activo"]
    con_caso = sum(1 for i in activos if i.get("caso"))
    grave = next(
        (g for g in medidas if any(i["tipo"] == "bloqueo_activo" for i in g)),
        next((g for g in casos if any(i["tipo"] == "riesgo_subio" for i in g)), None),
    )
    if grave is None:
        grave = next((g for g in casos if _banda_grupo(g, hoy) == "vencido"), None)
    grave_ia = bool(grave) and "titulo" in _ficha(grave, "ahora", None)["ia"]
    if grave:
        medida = next((i for i in grave if i["tipo"] == "bloqueo_activo"), grave[0])
        d = _dia(medida.get("desde")) if medida["tipo"] == "bloqueo_activo" else None
        grave = _titulo(grave[0]) + (" (IA)" if grave_ia else "")
        grave += (f", desde el {d}" if d else "") + "."
    agenda_casos = _agenda(casos, hoy, ahora)
    agenda_medidas = _agenda(medidas, hoy, ahora)
    return {
        "frase": lista["frase"],
        "grave": grave,
        # also a press blockade without a case, which is a row of `carreteras`, not a ficha
        "hay_ia": any(f["ia"] for b in (*agenda_casos, *agenda_medidas) for f in b["fichas"])
        or any(i.get("ia") for i in sin_caso),
        "ia_prensa": sum(bool(i.get("ia")) for i in filas if i["tipo"] in _MEDIDA),
        "activos": len(activos),
        "con_caso": con_caso,
        "sin_caso": len(activos) - con_caso,
        "anunciadas": sum(i["tipo"] == "medida_anunciada" for i in filas),
        "vencidos": sum(i.get("banda") == "vencido" for i in filas),
        "por_vencer": sum(i["tipo"].endswith("_por_vencer") for i in filas),
        "casos": agenda_casos,
        "n_casos": sum(len(b["fichas"]) for b in agenda_casos),
        "medidas": agenda_medidas,
        "n_medidas": sum(len(b["fichas"]) for b in agenda_medidas),
        "carreteras": carreteras,
        "n_carreteras": len(sin_caso),
        "sin_fecha": list(
            dict.fromkeys(
                x for x in ((o.get("caso") or {}).get("titulo") for o in lista["observacion"]) if x
            )
        ),
        "ayer": list(dict.fromkeys(lista["ayer"])),
    }


def _fecha(hoy: date) -> str:
    return f"{_DIAS[hoy.weekday()]} {hoy.day} de {_MESES[hoy.month - 1]}"


def _n(n: int, uno: str, varios: str) -> str:
    return f"{n} {uno if n == 1 else varios}"


def _numeros(p: dict) -> str:
    partes = [
        f"{_n(p['activos'], 'bloqueo activo', 'bloqueos activos')}"
        + (f" ({p['con_caso']} con caso, {p['sin_caso']} sin caso)" if p["activos"] else "")
    ]
    if p["anunciadas"]:
        partes.append(_n(p["anunciadas"], "medida anunciada", "medidas anunciadas"))
    partes.append(_n(p["vencidos"], "vencido", "vencidos"))
    partes.append(f"{p['por_vencer']} {'vence' if p['por_vencer'] == 1 else 'vencen'} en 48 h")
    return " · ".join(partes)


def _titulo_bloqueos(p: dict) -> str:
    extra = f", {_n(p['anunciadas'], 'anunciada', 'anunciadas')}" if p["anunciadas"] else ""
    return f"BLOQUEOS ({_n(p['activos'], 'activo', 'activos')}{extra})"


def _cuantos(bandas: list[dict]) -> str:
    def una(b: dict) -> str:
        n, titulo = len(b["fichas"]), b["titulo"].lower()
        return f"{n} {'ya vencieron' if titulo == 'ya venció' and n != 1 else titulo}"

    return ", ".join(una(b) for b in bandas)


# ---- plain text ----------------------------------------------------------------------------


def _cabeza(titulo: str) -> str:
    return f"{_SEP}\n{titulo}\n{_SEP}"


LEYENDA_IA = "IA: texto escrito por el sistema; nadie lo revisó todavía."


def _ia(f: dict, campo: str) -> str:
    return " (IA)" if campo in f["ia"] else ""


def _texto_ficha(f: dict) -> str:
    lineas = [f"{f['titulo']}{_ia(f, 'titulo')}" + (f" ({f['sub']})" if f["sub"] else "")]
    lineas += [f"   {k}{_ia(f, k)}: {''.join(x for x, _ in v).strip()}" for k, v in f["campos"]]
    if f["hacemos"]:
        lineas.append(f"   Qué hacemos{_ia(f, 'Qué hacemos')}: {_punto(f['hacemos'])}")
    if f["recomienda"]:
        lineas.append(f"   Se recomienda{_ia(f, 'Se recomienda')}: {_punto(f['recomienda'])}")
    return "\n".join(lineas)


def _texto_agenda(bandas: list[dict]) -> list[str]:
    o = []
    for b in bandas:
        o.append(f"--- {b['titulo'].upper()} ({len(b['fichas'])}) ---")
        o += [_texto_ficha(f) for f in b["fichas"]]
    return o


def texto(lista: dict, hoy: date) -> str:
    """Plain text, readable in any mail client; also the base of the WhatsApp post."""
    p = armar(lista, hoy)
    bloques = [f"SIGC · {_fecha(hoy)}\nLo urgente de las próximas 48 horas"]
    resumen = [_cabeza("RESUMEN"), p["frase"]]
    if p["grave"]:
        resumen.append(f"Lo más grave ahora: {p['grave']}")
    resumen.append(f"En números: {_numeros(p)}")
    bloques.append("\n\n".join(resumen))
    casos = [_cabeza(f"CASOS ({p['n_casos']})"), *_texto_agenda(p["casos"])]
    if not p["casos"]:
        casos.append("Sin casos urgentes.")
    bloques.append("\n\n".join(casos))
    bl = [_cabeza(_titulo_bloqueos(p)), *_texto_agenda(p["medidas"])]
    if p["carreteras"]:
        filas = [f"Cortes de carretera sin caso abierto ({p['n_carreteras']}), por departamento:"]
        for depto, lineas in p["carreteras"].items():
            filas.append(f"\n  {depto}")
            filas += [
                (f"  • {lugar}{marca}, {cuando}" if lugar else f"  • {cuando.capitalize()}{marca}")
                for lugar, cuando, marca in ((x, y, " (IA)" if ia else "") for x, y, ia in lineas)
            ]
        bl.append("\n".join(filas))
    if not (p["medidas"] or p["carreteras"]):
        bl.append("Sin bloqueos activos.")
    bloques.append("\n\n".join(bl))
    cierre = [_SEP]
    if p["sin_fecha"]:
        cierre.append(f"Esta semana: {', '.join(p['sin_fecha'])}.")
    if p["ayer"]:
        cierre.append(f"Ayer: {'; '.join(p['ayer'])}.")
    if p["hay_ia"]:
        cierre.append(LEYENDA_IA)
    cierre.append(f"Ver más: {_enlace()}")
    bloques.append("\n\n".join(cierre))
    return "\n\n".join(bloques)


def whatsapp(lista: dict, hoy: date) -> str:
    """The group post: the summary, how many cases each band has, the link."""
    p = armar(lista, hoy)
    lineas = [f"*SIGC · {_fecha(hoy)}*", p["frase"]]
    if p["grave"]:
        lineas += ["", f"*Lo más grave ahora:* {p['grave']}"]
    anunciadas = f", {_n(p['anunciadas'], 'anunciada', 'anunciadas')}" if p["anunciadas"] else ""
    cierre = (
        "Reporte completo en el correo. Ver más: "
        if settings.smtp_host
        else "Ver el reporte completo en Hoy: "
    )
    lineas += [
        "",
        f"Casos: {p['n_casos']} ({_cuantos(p['casos'])})"
        if p["casos"]
        else "Casos: ninguno urgente",
        f"Bloqueos: {_n(p['activos'], 'activo', 'activos')} "
        f"({p['con_caso']} con caso, {p['sin_caso']} sin caso){anunciadas}",
        *(
            [f"{_n(p['ia_prensa'], 'detectado', 'detectados')} por IA en prensa, sin validar"]
            if p["ia_prensa"]
            else []
        ),
        "",
        *([LEYENDA_IA] if p["hay_ia"] else []),
        f"{cierre}{_enlace()}",
    ]
    return "\n".join(lineas)


# ---- HTML: inline styles, tables and cell backgrounds only, the way mail clients render it --

_E = escape


def _fecha_corta(cuando: str) -> str:
    return "—" if cuando.startswith("sin") else cuando.removeprefix("desde el ")


def _h_titulo(texto_: str, color: str) -> str:
    return (
        f'<h2 style="margin:28px 0 12px;padding-top:10px;border-top:3px solid {color};'
        f'font-size:15px;letter-spacing:.08em;color:{color}">{_E(texto_)}</h2>'
    )


def _h_ia(f: dict, campo: str) -> str:
    """Small amber label, like the app's .marca-ia (#8a6400 on a light background)."""
    if campo not in f["ia"]:
        return ""
    return (
        '<span style="display:inline-block;margin-left:5px;padding:0 4px;font-size:10px;'
        "font-weight:bold;letter-spacing:.04em;color:#8a6400;background:#fff4d6;"
        'border:1px solid #e0c36b;border-radius:3px;text-transform:none">IA</span>'
    )


def _h_valor(segs: list) -> str:
    return "".join(
        f'<b style="color:{_PANEL["falta"]}">{_E(x)}</b>' if falta else _E(x) for x, falta in segs
    )


def _h_ficha(f: dict) -> str:
    borde, fondo, tinta = _PANEL[f["severidad"] if f["severidad"] in _PANEL else "otro"]
    rotulo = tinta if f["severidad"] == "naranja" else _PANEL["muted"]
    rotulo_css = (
        f"padding:3px 8px 3px 0;font-size:10px;letter-spacing:.05em;text-transform:uppercase;"
        f"font-weight:bold;color:{rotulo};vertical-align:top"
    )
    filas = "".join(
        f'<tr><td width="112" style="width:112px;{rotulo_css}">{_E(k)}{_h_ia(f, k)}</td>'
        f'<td style="padding:3px 0;font-size:14px;line-height:1.35;vertical-align:top">'
        f"{_h_valor(v)}</td></tr>"
        for k, v in f["campos"]
    )
    pie = ""
    if f["hacemos"]:
        pie += (
            f"<div><b>Qué hacemos:</b>{_h_ia(f, 'Qué hacemos')} "
            f"{_E(_punto(f['hacemos']))}</div>"
        )
    if f["recomienda"]:
        pie += (
            f'<div style="color:{_PANEL["muted"]}"><b>Se recomienda:</b>'
            f"{_h_ia(f, 'Se recomienda')} {_E(_punto(f['recomienda']))}</div>"
        )
    if pie:
        pie = (
            f'<div style="margin-top:8px;padding-top:6px;border-top:1px dashed {_PANEL["muted"]};'
            f'font-size:14px;line-height:1.4">{pie}</div>'
        )
    sub = (
        f'<div style="font-size:11px;font-weight:normal;text-transform:none;color:{rotulo};'
        f'margin-top:3px">{_E(f["sub"])}</div>'
        if f["sub"]
        else ""
    )
    return (
        '<table role="presentation" cellpadding="0" cellspacing="0" width="100%" class="ficha" '
        f'style="width:100%;border-collapse:collapse;border-bottom:1px solid {_PANEL["borde"]}">'
        f'<tr><td width="6" bgcolor="{borde}" style="width:6px;background:{borde}"></td>'
        f'<td bgcolor="{fondo}" style="background:{fondo};padding:12px 14px 12px 12px;'
        f'color:{_PANEL["texto"]};vertical-align:top">'
        f'<div style="font-size:12px;font-weight:bold;text-transform:uppercase;color:{tinta}">'
        f"{_E(_titulo_banda(f))}{sub}</div>"
        f'<div style="font-size:16px;font-weight:bold;margin:4px 0 6px">'
        f"{_E(f['titulo'])}{_h_ia(f, 'titulo')}</div>"
        '<table role="presentation" cellpadding="0" cellspacing="0" width="100%" class="campos" '
        f'style="width:100%;border-collapse:collapse">{filas}</table>{pie}</td></tr></table>'
    )


def _titulo_banda(f: dict) -> str:
    k = f["banda"]
    return dict(_BANDAS).get(k) or f"{date.fromisoformat(k[6:]):%d/%m/%Y}"


def _h_agenda(bandas: list[dict]) -> str:
    o = []
    for b in bandas:
        fondo = _PANEL["alerta"] if b["rojo"] else _PANEL["ambar"]
        o.append(
            '<table role="presentation" cellpadding="0" cellspacing="0" width="100%" '
            'class="banda" style="width:100%;border-collapse:collapse;margin-top:16px"><tr>'
            f'<td bgcolor="{fondo}" style="background:{fondo};color:#ffffff;padding:5px 12px;'
            "font-size:16px;font-weight:bold;letter-spacing:.05em;text-transform:uppercase\">"
            f"{_E(b['titulo'])}</td></tr></table>"
        )
        o += [_h_ficha(f) for f in b["fichas"]]
    return "".join(o)


def html(lista: dict, hoy: date) -> str:
    """The same three parts as an HTML mail; texto() goes along as its plain alternative."""
    p = armar(lista, hoy)
    o = [
        '<!doctype html><html lang="es"><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width,initial-scale=1"></head>'
        '<body style="margin:0;padding:0;background:#ffffff">'
        '<div class="cuerpo" style="max-width:640px;margin:0 auto;padding:16px;'
        'font-family:Arial,Helvetica,sans-serif;font-size:15px;line-height:1.45;color:#101828">'
        f'<div style="font-size:13px;color:{_GRIS}">SIGC · {_E(_fecha(hoy))}</div>'
        '<div style="font-size:20px;font-weight:bold;margin:2px 0 0">'
        "Lo urgente de las próximas 48 horas</div>",
        _h_titulo("RESUMEN", _ROJO),
        f'<p style="margin:0 0 10px;font-size:16px">{_E(p["frase"])}</p>',
    ]
    if p["grave"]:
        o.append(f'<p style="margin:10px 0"><b>Lo más grave ahora:</b> {_E(p["grave"])}</p>')
    o.append(f'<p style="margin:10px 0;color:{_GRIS}"><b>En números:</b> {_E(_numeros(p))}</p>')
    o.append(f'<div id="casos">{_h_titulo(f"CASOS ({p["n_casos"]})", _ROJO)}')
    o.append(_h_agenda(p["casos"]) if p["casos"] else "<p>Sin casos urgentes.</p>")
    o.append(f'</div><div id="bloqueos">{_h_titulo(_titulo_bloqueos(p), _AMBAR)}')
    o.append(_h_agenda(p["medidas"]))
    if p["carreteras"]:
        o.append(
            f'<h3 style="margin:22px 0 8px;font-size:14px;color:{_AMBAR};'
            f'text-transform:uppercase">Cortes de carretera sin caso abierto '
            f"({p['n_carreteras']})</h3>"
        )
        th = f'style="padding:6px;text-align:left;font-size:12px;color:{_GRIS};font-weight:normal"'
        filas = [f"<tr><th {th}>Tramo</th><th {th}>Desde</th></tr>"]
        celda = 'style="padding:5px 6px;font-size:14px;border-top:1px solid #eaecf0;'
        for depto, lineas in p["carreteras"].items():
            filas.append(
                f'<tr><td colspan="2" {celda}font-weight:bold;background:#f9fafb">'
                f"{_E(depto)} ({len(lineas)})</td></tr>"
            )
            filas += [
                f'<tr><td {celda}">{_E(lugar or "Sin ubicación")}'
                f'{_h_ia({"ia": {"lugar"} if ia else set()}, "lugar")}</td>'
                f'<td {celda}white-space:nowrap;vertical-align:top">'
                f"{_E(_fecha_corta(cuando))}</td></tr>"
                for lugar, cuando, ia in lineas
            ]
        o.append(
            '<table role="presentation" cellpadding="0" cellspacing="0" '
            f'style="width:100%;border-collapse:collapse">{"".join(filas)}</table>'
        )
    if not (p["medidas"] or p["carreteras"]):
        o.append("<p>Sin bloqueos activos.</p>")
    o.append('</div><div style="margin-top:28px;padding-top:12px;border-top:1px solid #eaecf0">')
    if p["sin_fecha"]:
        o.append(
            f'<p style="margin:6px 0"><b>Esta semana:</b> ' f"{_E(', '.join(p['sin_fecha']))}.</p>"
        )
    if p["ayer"]:
        o.append(f'<p style="margin:6px 0"><b>Ayer:</b> {_E("; ".join(p["ayer"]))}.</p>')
    if p["hay_ia"]:
        o.append(f'<p style="margin:12px 0 0;font-size:12px;color:#8a6400">{_E(LEYENDA_IA)}</p>')
    o.append(
        f'<p style="margin:16px 0"><a href="{_E(_enlace())}" style="display:inline-block;'
        "padding:10px 16px;background:#101828;color:#ffffff;text-decoration:none;"
        'border-radius:6px;font-weight:bold">Ver más en el SIGC</a></p>'
        f'<p style="font-size:12px;color:{_GRIS}">Este aviso lo genera el SIGC '
        "automáticamente. No responda a este correo.</p></div></div></body></html>"
    )
    return "".join(o)
