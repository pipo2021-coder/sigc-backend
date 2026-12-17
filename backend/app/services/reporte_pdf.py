"""PDF attached to the daily report: page 1 is the one-page dashboard (vector SVG charts), the
following pages are the three-part report exactly as the e-mail shows it (reporte_partes.html)."""

import asyncio
import json
import re
from datetime import date
from html import escape
from pathlib import Path

from sqlalchemy.ext.asyncio import AsyncSession

from app.services import cifras_diarias as cifras_mod
from app.services import reporte_partes

ROJO, AMBAR, GRIS_BARRA = "#b42318", "#f79009", "#d0d5dd"
TINTA, TINTA2, REGLA, FONDO, VERDE = "#101828", "#475467", "#eaecf0", "#f9fafb", "#067647"
ANCHO = 322  # px of each of the three columns of the landscape page (40 px of air between them)
_MAPA = json.loads((Path(__file__).parent / "assets" / "departamentos.json").read_text())


def _e(t) -> str:
    return escape(str(t), quote=True)


def _txt(x, y, texto, size=11, color=TINTA, extra="") -> str:
    return (
        f'<text x="{x:.1f}" y="{y:.1f}" font-family="Arial,Helvetica,sans-serif" '
        f'font-size="{size}" fill="{color}" {extra}>{texto}</text>'
    )


def _svg(w, h, cuerpo) -> str:
    return (
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{w}" height="{h:.0f}" '
        f'viewBox="0 0 {w} {h:.0f}">{cuerpo}</svg>'
    )


def _flecha(d: int | None, largo: bool = True) -> str:
    if not d:
        return f'<span style="color:{TINTA2}">{"= igual que ayer" if largo else "="}</span>'
    color, signo = (ROJO, "▲") if d > 0 else (VERDE, "▼")
    texto = f"{signo} {abs(d)} desde ayer" if largo else f"{signo}{abs(d)}"
    return f'<span style="color:{color}">{texto}</span>'


def _leyenda(items, w) -> tuple[str, float]:
    o, x, y = "", 0.0, 12
    for color, texto in items:
        ancho = 36 + len(texto) * 6.6
        if x and x + ancho > w:
            x, y = 0.0, y + 20
        o += f'<rect x="{x:.1f}" y="{y - 10}" width="11" height="11" rx="2" fill="{color}"/>'
        o += _txt(x + 17, y, _e(texto), 12, TINTA2)
        x += ancho
    return o, y


BARRA = 16  # bar height


def _segmento(x, y, ancho, color, ultimo) -> str:
    if not ultimo:  # 2px surface gap before the next fill
        w = max(ancho - 2, 1)
        return f'<rect x="{x:.1f}" y="{y}" width="{w:.1f}" height="{BARRA}" fill="{color}"/>'
    r = min(4, ancho / 2)  # rounded data end
    return (
        f'<path d="M{x:.1f},{y} h{ancho - r:.1f} a{r:.1f},{r:.1f} 0 0 1 {r:.1f},{r:.1f} '
        f'v{BARRA - 2 * r:.1f} a{r:.1f},{r:.1f} 0 0 1 -{r:.1f},{r:.1f} h-{ancho - r:.1f} z" '
        f'fill="{color}"/>'
    )


def barras(filas: list[dict], w: int, leyenda=None, notas=None) -> str:
    """Stacked horizontal bars: label above, every segment numbered, total after the bar.
    filas: [{"etiqueta", "segmentos": [(n, color, color_texto)]}]."""
    notas = notas or {}
    o, y = _leyenda(leyenda, w) if leyenda else ("", -8)
    y += 12
    tope = max([sum(s[0] for s in f["segmentos"]) for f in filas] + [1])
    pista = w - 40
    for f in filas:
        o += _txt(0, y + 12, _e(f["etiqueta"]), 12.5)
        by, x = y + 19, 0.0
        segs = [s for s in f["segmentos"] if s[0] > 0]
        for i, (n, color, tc) in enumerate(segs):
            ancho = n / tope * pista
            ultimo = i == len(segs) - 1
            o += _segmento(x, by, ancho, color, ultimo)
            if ancho >= 8:
                centro = x + ancho / 2 - (0 if ultimo else 1)
                o += _txt(centro, by + 12, n, 11, tc, 'text-anchor="middle" font-weight="bold"')
            x += ancho
        total = sum(s[0] for s in segs)
        o += _txt(x + 6, by + 13, total, 13.5, TINTA, 'font-weight="bold"')
        if f["etiqueta"] in notas:  # one small line under the bar, never over it
            o += _txt(0, by + 31, _e(notas[f["etiqueta"]]), 11, TINTA2)
            y += 20
        y += 40
    return _svg(w, y, o)


def linea(series: list[tuple[str, list[int], str]], fechas: list[str], w: int, h=158) -> str:
    """Weekly lines with direct labels at the end (growth chart)."""
    ml, mr, mt, mb = 26, 142, 12, 26
    pw, ph = w - ml - mr, h - mt - mb
    paso = max(1, -(-max([max(v) for _, v, _ in series] + [1]) // 4))
    tope = paso * 4

    def xy(i, v):
        return ml + i / max(len(fechas) - 1, 1) * pw, mt + ph - v / tope * ph

    o = ""
    for v in range(0, tope + 1, paso * 2):
        _, y = xy(0, v)
        o += f'<line x1="{ml}" x2="{ml + pw}" y1="{y:.1f}" y2="{y:.1f}" stroke="{REGLA}"/>'
        o += _txt(ml - 5, y + 4, v, 10, TINTA2, 'text-anchor="end"')
    for i, f in enumerate(fechas):
        o += _txt(xy(i, 0)[0], h - 8, _e(f), 10, TINTA2, 'text-anchor="middle"')
    usados: list[float] = []
    for nombre, vals, color in series:
        puntos = " ".join("{:.1f},{:.1f}".format(*xy(i, v)) for i, v in enumerate(vals))
        o += f'<polyline fill="none" stroke="{color}" stroke-width="2" points="{puntos}"/>'
        x, y = xy(len(vals) - 1, vals[-1])
        o += (
            f'<circle cx="{x:.1f}" cy="{y:.1f}" r="4" fill="{color}" '
            'stroke="#fff" stroke-width="2"/>'
        )
        while any(abs(y - u) < 12 for u in usados):  # direct labels never overlap
            y += 12
        usados.append(y)
        o += _txt(x + 9, y + 4, f'<tspan font-weight="bold">{vals[-1]}</tspan> {_e(nombre)}')
    return _svg(w, h, o)


def _relleno(n: int) -> str:
    return "#f2f4f7" if not n else "#fef0c7" if n == 1 else "#fec84b" if n == 2 else AMBAR


def mapa(conteo: dict[str, int], w: int) -> str:
    """Active blockades per department; every department carries its number."""
    s = w / _MAPA["ancho"]
    o = f'<g transform="scale({s:.4f})">'
    for depto, d in _MAPA["departamentos"].items():
        o += (
            f'<path d="{d}" fill="{_relleno(conteo.get(depto, 0))}" fill-rule="evenodd" '
            f'stroke="#ffffff" stroke-width="{1.2 / s:.2f}"/>'
        )
    o += "</g>"
    for depto, (x, y) in _MAPA["etiquetas"].items():
        n = conteo.get(depto, 0)
        c = TINTA if n else "#98a2b3"
        o += _txt(x * s, y * s, n, 17, c, 'text-anchor="middle" font-weight="bold"')
        o += _txt(x * s, y * s + 12, _e(depto), 10, c, 'text-anchor="middle"')
    return _svg(w, _MAPA["alto"] * s, o)


# ---- page 1 ----------------------------------------------------------------------------------


def _panel(titulo: str, sub: str, cuerpo: str) -> str:
    return (
        '<div style="margin-bottom:16px">'
        f'<div style="font-size:13px;font-weight:bold;line-height:1.3">{_e(titulo)}</div>'
        f'<div style="font-size:11px;color:{TINTA2};margin:3px 0 8px">{_e(sub)}</div>'
        f"{cuerpo}</div>"
    )


def _cambio(c: dict, var: dict | None) -> str:
    """Since yesterday, per viceministerio (until there are enough photos for the growth line)."""
    sub = "Pendientes y vencidos por viceministerio, contra la foto del día anterior."
    if var is None:
        return _panel(
            "Desde ayer",
            sub,
            f'<div style="font-size:12px;color:{TINTA2}">La comparación con el día anterior '
            "empieza mañana: la foto diaria de cifras comenzó hoy.</div>",
        )
    celda = f'style="padding:4px 6px;border-top:1px solid {REGLA};text-align:right"'
    filas = ""
    for v in c["viceministerios"]:
        d = var["viceministerios"].get(v["corto"], {})
        filas += (
            f'<tr><td style="padding:4px 6px 4px 0;border-top:1px solid {REGLA}">'
            f"{_e(v['corto'])}</td>"
            f"<td {celda}><b>{v['pendientes']}</b> {_flecha(d.get('pendientes'), False)}</td>"
            f"<td {celda}><b>{v['vencidos']}</b> {_flecha(d.get('vencidos'), False)}</td></tr>"
        )
    titulo = cifras_mod.textos(c, var, None)["cambio"]
    th = f'style="text-align:right;font-weight:normal;color:{TINTA2}"'
    tabla = (
        '<table style="width:100%;border-collapse:collapse;font-size:12px">'
        f"<tr><th></th><th {th}>Pendientes</th><th {th}>Vencidos</th></tr>{filas}</table>"
    )
    return _panel(titulo, sub, tabla)


def _crecimiento(cr: dict | None) -> str | None:
    """The growth line from `cifras_diarias.crecimiento` (None until 4 weeks of photos)."""
    if not cr:
        return None
    colores = [ROJO, TINTA2, "#98a2b3", "#c4cad3"]
    series = [
        (x["corto"], x["valores"], color) for x, color in zip(cr["series"], colores, strict=False)
    ]
    titulo = cifras_mod.titulo_crecimiento(cr)
    fechas = [f"{date.fromisoformat(d):%d/%m}" for d in cr["fechas"]]
    grafico = linea(series, fechas, ANCHO)
    return _panel(titulo, "Pendientes por viceministerio, una foto por semana.", grafico)


_KPIS = (
    ("Vencidos", "vencidos"),
    ("Vencen en 48 h", "vencen_48h"),
    ("Escalados a Gabinete", "gabinete"),
    ("Escalamientos vigentes", "escalamientos"),
    ("Bloqueos activos", "bloqueos"),
    ("Casos en riesgo alto", "riesgo_alto"),
)


def _tiles(t: dict, var: dict | None) -> str:
    dt = (var or {}).get("totales", {})
    return "".join(
        f'<td style="padding:8px 12px;border:1px solid {REGLA};background:{FONDO};width:16.6%">'
        f'<div style="font-size:24px;font-weight:bold;line-height:1">{t[k]}</div>'
        f'<div style="font-size:11px;font-weight:bold;height:16px;padding-top:2px">'
        f"{_flecha(dt.get(k)) if var else ''}</div>"
        f'<div style="font-size:11.5px;color:{TINTA2}">{_e(nombre)}</div></td>'
        for nombre, k in _KPIS
    )


def _graf_pendientes(vs: list[dict]) -> str:
    if not vs:
        return ""
    filas = [
        {
            "etiqueta": v["corto"],
            "segmentos": [
                (v["vencidos"], ROJO, "#fff"),
                (v["vencen_48h"], AMBAR, TINTA),
                (v["pendientes"] - v["vencidos"] - v["vencen_48h"], GRIS_BARRA, TINTA),
            ],
        }
        for v in vs
    ]
    leyenda = [(ROJO, "Vencido"), (AMBAR, "Vence en 48 h"), (GRIS_BARRA, "En plazo")]
    notas = {v["corto"]: n for v in vs if (n := cifras_mod.nota_tuicion(v))}
    return barras(filas, ANCHO, leyenda, notas)


def _graf_escal(c: dict) -> str:
    filas = [
        {
            "etiqueta": e["corto"],
            "segmentos": [
                (e["direccion"], GRIS_BARRA, TINTA),
                (e["viceministerio"], AMBAR, TINTA),
                (e["gabinete"], ROJO, "#fff"),
            ],
        }
        for e in c["escalamientos"]
    ]
    if c["escalamientos_prensa"]:
        filas.append(
            {
                "etiqueta": "Por notas de prensa (sin unidad)",
                "segmentos": [(c["escalamientos_prensa"], ROJO, "#fff")],
            }
        )
    leyenda = [
        (GRIS_BARRA, "Dirección"),
        (AMBAR, "Viceministerio"),
        (ROJO, "Gabinete"),
    ]
    return barras(filas, ANCHO, leyenda) if filas else ""


def _recortar(texto: str, n: int) -> str:
    return texto if len(texto) <= n else texto[: n - 1].rstrip() + "…"


def _graf_unidades(c: dict) -> str:
    unidades = c["vencidos_por_unidad"][:6]
    if not unidades:
        return ""
    filas = [
        {
            "etiqueta": _recortar(f"{u['unidad']} ({u['viceministerio']})", 54),
            "segmentos": [(u["vencidos"], ROJO, "#fff")],
        }
        for u in unidades
    ]
    o = barras(filas, ANCHO)
    resto = len(c["vencidos_por_unidad"]) - len(unidades)
    if resto > 0:
        o += (
            f'<div style="font-size:11px;color:{TINTA2}">'
            f"… y {resto} {'unidad más' if resto == 1 else 'unidades más'} con vencidos.</div>"
        )
    return o


def tablero_html(t_: dict, hoy: date) -> str:
    """The landscape A4 page (HTML + inline SVG) from `cifras_diarias.tablero`."""
    c, var = t_["cifras"], t_["variacion"]
    tx = cifras_mod.textos(c, var, t_["crecimiento"])
    t, vs = c["totales"], c["viceministerios"]
    conteo = {b["departamento"]: b["con_caso"] + b["sin_caso"] for b in c["bloqueos"]}
    con = sum(b["con_caso"] for b in c["bloqueos"])
    nota_mapa = f"{con} con caso abierto · {t['bloqueos'] - con} sin caso (cortes de la ABC)"
    if conteo.get(cifras_mod.SIN_LUGAR):
        nota_mapa += f" · {conteo[cifras_mod.SIN_LUGAR]} sin lugar registrado"
    col1 = _panel(
        tx["pendientes"],
        "Puntos y promesas sin responder, por viceministerio.",
        _graf_pendientes(vs),
    ) + _panel(
        tx["escalamientos"],
        "Vigentes, por el escalón al que llegaron (7 días hábiles cada uno).",
        _graf_escal(c),
    )
    # without yesterday's photo there is nothing to compare: the unit chart moves up
    col2 = (_crecimiento(t_["crecimiento"]) or (_cambio(c, var) if var else "")) + _panel(
        tx["unidades"],
        "Puntos y promesas vencidos, por unidad responsable.",
        _graf_unidades(c),
    )
    col3 = _panel(tx["bloqueos"], "Bloqueos activos por departamento.", mapa(conteo, ANCHO)) + (
        f'<div style="font-size:11.5px;line-height:1.4;color:{TINTA2};margin-top:-4px">'
        f"{_e(nota_mapa)}.</div>"
    )
    celda = f'style="width:{ANCHO}px;vertical-align:top;padding-right:40px"'
    return (
        '<section class="tablero">'
        '<table style="width:100%;border-collapse:collapse;border-bottom:3px solid #344054"><tr>'
        '<td style="padding-bottom:8px">'
        f'<div style="font-size:11.5px;color:{TINTA2}">SIGC · reporte diario</div>'
        '<div style="font-size:19px;font-weight:bold">'
        "Dónde se acumula el problema y quién lo tiene</div></td>"
        '<td style="text-align:right;vertical-align:bottom;padding-bottom:8px;font-size:12.5px;'
        f'color:{TINTA2}">{_e(reporte_partes._fecha(hoy))}</td></tr></table>'
        # the wrapper is 16 px wider than the page body so the tiles line up with the rule
        '<div style="margin:12px -8px 18px">'
        '<table style="width:100%;border-collapse:separate;border-spacing:8px 0">'
        f"<tr>{_tiles(t, var)}</tr></table></div>"
        '<table style="width:100%;border-collapse:collapse;table-layout:fixed"><tr>'
        f"<td {celda}>{col1}</td><td {celda}>{col2}</td>"
        f'<td style="width:{ANCHO}px;vertical-align:top">{col3}</td></tr></table>'
        f'<div class="pie">{_e(tx["pie"])}</div></section>'
    )


def _vm_detalle(v: dict, escal: dict | None) -> str:
    """The small line under a viceministerio card, only from its own figures."""
    venc = [(x["entidad"], x["vencidos"]) for x in v["tuicion"] if x["vencidos"]]
    if v["propios"]["vencidos"]:
        nombre = "propios" if v["tuicion"] else v["propios"].get("unidad") or "propios"
        venc.append((nombre, v["propios"]["vencidos"]))
    if venc:
        top = max(n for _, n in venc)
        items = [
            f"<b>{_e(u)} {n}</b>" if n == top and len(venc) > 1 else f"{_e(u)} {n}" for u, n in venc
        ]
        izq = "Vencidos: " + " · ".join(items)
    elif v["tuicion"]:
        izq = "Tuición: " + " · ".join(
            f"{_e(x['entidad'])} {x['pendientes']}" for x in v["tuicion"]
        )
    else:
        izq = "Sin vencidos"
    der = (
        f"Escalado: Dirección {escal['direccion']} · Viceministerio {escal['viceministerio']}"
        f" · Gabinete {escal['gabinete']}"
        if escal
        else "sin escalamientos"
    )
    return f"{izq} | {der}"


def _vm_tarjeta(v: dict, escal: dict | None) -> str:
    total = v["pendientes"] or 1
    plazo = v["pendientes"] - v["vencidos"] - v["vencen_48h"]
    seg = "".join(
        f'<span style="width:{n / total * 100:.2f}%;background:{color}"></span>'
        for n, color in ((v["vencidos"], ROJO), (v["vencen_48h"], AMBAR), (plazo, GRIS_BARRA))
        if n > 0
    )
    pv = "punto" if v["pendientes"] == 1 else "puntos"
    vv = "vencido" if v["vencidos"] == 1 else "vencidos"
    return (
        f'<div class="vm"><div class="vmh"><b>{_e(v["corto"])}</b>'
        f"<span>{v['pendientes']} {pv} · {v['vencidos']} {vv}</span></div>"
        f'<div class="vbar">{seg}</div><div class="vmd">{_vm_detalle(v, escal)}</div></div>'
    )


def tablero_parte_html(t_: dict, hoy: date, parte: dict) -> str:
    """Page 2 of the parte PDF (approved mockup B, 17/11/2026): the same figures as the landscape
    dashboard, on a portrait sheet, one card per viceministerio."""
    from app.services.reporte_parte import dia_bloqueo  # noqa: PLC0415

    c, var = t_["cifras"], t_["variacion"]
    tx = cifras_mod.textos(c, var, t_["crecimiento"])
    t, dt = c["totales"], (var or {}).get("totales", {})
    kpis = "".join(
        f'<div class="kpi"><b>{t[k]}</b> {_flecha(dt.get(k)) if var else ""}'
        f"<span>{_e(nombre)}</span></div>"
        for nombre, k in _KPIS
    )
    escal = {e["corto"]: e for e in c["escalamientos"]}
    leyenda = "".join(
        f'<span><i style="background:{col}"></i>{txt}</span>'
        for col, txt in ((ROJO, "Vencido"), (AMBAR, "Vence en 48 h"), (GRIS_BARRA, "En plazo"))
    )
    cards = "".join(_vm_tarjeta(v, escal.get(v["corto"])) for v in c["viceministerios"])
    if c["escalamientos_prensa"]:
        n = c["escalamientos_prensa"]
        cards += (
            f'<div class="vmd">Por notas de prensa (sin unidad): {n} '
            f"{'escalamiento' if n == 1 else 'escalamientos'}</div>"
        )
    extra = _crecimiento(t_["crecimiento"]) or (_cambio(c, var) if var else "")
    conteo = {b["departamento"]: b["con_caso"] + b["sin_caso"] for b in c["bloqueos"]}
    con = sum(b["con_caso"] for b in c["bloqueos"])
    nota = f"{con} con caso · {t['bloqueos'] - con} sin caso"
    if conteo.get(cifras_mod.SIN_LUGAR):
        nota += f" · {conteo[cifras_mod.SIN_LUGAR]} sin lugar registrado"
    lista = "".join(
        f'<div class="row"><span>{_e(b["nombre"])}</span>'
        f'<span class="pill r">{dia_bloqueo(b, hoy)}</span></div>'
        if dia_bloqueo(b, hoy)
        else f'<div class="row"><span>{_e(b["nombre"])}</span></div>'
        for b in parte["bloqueos"]
    )
    return (
        '<section class="tablero-v">'
        f'<div class="why">SIGC · reporte diario · {_e(reporte_partes._fecha(hoy))}</div>'
        "<h1>Dónde se acumula el problema y quién lo tiene</h1>"
        f'<div class="kpis">{kpis}</div>'
        f'<div class="sec">{_e(tx["pendientes"])}</div><div class="ley">{leyenda}</div>{cards}'
        f"{extra}"
        f'<div class="sec">{_e(tx["bloqueos"])}</div>'
        f'<div class="blq"><div>{mapa(conteo, 300)}</div>'
        f'<div>{lista}<div class="why">{_e(nota)}.</div></div></div>'
        f'<div class="pie2">{_e(tx["pie"])}</div></section>'
    )


_CSS = (
    "@page{size:A4 landscape;margin:10mm 0}"
    "@page tablero{size:A4 landscape;margin:0}"
    ".tablero{page:tablero;position:relative;width:297mm;height:210mm;box-sizing:border-box;"
    f"padding:22px 36px;font-family:Arial,Helvetica,sans-serif;color:{TINTA};overflow:hidden}}"
    f".pie{{position:absolute;left:36px;right:36px;bottom:18px;font-size:10px;line-height:1.45;"
    f"color:{TINTA2};border-top:1px solid {REGLA};padding-top:7px}}"
    ".reporte{break-before:page}"
    # the mail column (max-width 640) spreads over the landscape sheet; the PDF breathes more than
    # the mail: wider margins, air between cards, bigger labels (inline styles need !important)
    ".reporte .cuerpo{max-width:none !important;padding:0 36px !important}"
    ".reporte p{line-height:1.6 !important}"
    ".reporte h2{margin:36px 0 16px !important;break-after:avoid}"
    ".ficha,.banda{break-inside:avoid}.banda{break-after:avoid;margin-top:26px !important}"
    ".reporte .ficha{margin-bottom:12px}"
    ".reporte .ficha>tbody>tr>td:last-child{padding:13px 20px 13px 16px !important}"
    # band header: taller, wider tracking, so it reads as the start of a group
    ".reporte .banda td{padding:10px 16px !important;font-size:17px !important;"
    "letter-spacing:.09em !important}"
    # card = four stacked sections: tag line, title, fields, footer. Title: bigger, with a rule
    # under it; the card is `div(tag) div(title) table.campos [div(footer)]` inside the last td
    ".reporte .ficha>tbody>tr>td:last-child>div:nth-child(2){font-size:19px !important;"
    "line-height:1.25 !important;margin:4px 0 8px !important;padding-bottom:8px;"
    "border-bottom:2px solid rgba(0,0,0,.18)}"
    # the sheet is wide: the card's labels go two by two, as on the panel (the mail keeps one);
    # each pair gets its own hairline and the label its own tinted chip, dark enough to read
    ".reporte .campos tbody{display:grid;grid-template-columns:1fr 1fr;column-gap:44px;"
    "row-gap:0}"
    ".reporte .campos tr{display:flex;align-items:flex-start;padding:6px 0;"
    "border-bottom:1px solid rgba(0,0,0,.13)}"
    ".reporte .campos td{display:block}"
    ".reporte .campos td:first-child{flex:none;width:112px;margin-right:14px;"
    "font-size:11.5px !important;color:#2b2f36 !important;background:rgba(0,0,0,.07);"
    "border-radius:3px;padding:3px 8px !important}"
    ".reporte .campos td:last-child{padding:2px 0 !important;line-height:1.45 !important}"
    # footer (Qué hacemos / Se recomienda): its own strip across the card, solid rule above
    ".reporte .ficha>tbody>tr>td:last-child>div:last-child:not(:nth-child(2)){"
    "margin:10px -20px -13px -16px !important;padding:8px 20px 8px 16px !important;"
    "background:rgba(255,255,255,.6);border-top:2px solid rgba(0,0,0,.28) !important}"
    ".reporte table:not(.ficha):not(.campos):not(.banda) td{padding:8px 10px !important}"
)


def _css_parte(hoy: date) -> str:
    """The three portrait sheets: header «SIGC · MPSMAyA» + date, footer «Página N de 3»."""
    from app.services.reporte_parte import _PILL, fecha_corta  # noqa: PLC0415

    f = fecha_corta(hoy)

    def hoja(nombre: str, fecha: str) -> str:
        return (
            f"@page {nombre}{{size:A4 portrait;margin:18mm 14mm 16mm;"
            f'@top-left{{content:"SIGC · MPSMAyA";font:9px Arial;color:{TINTA2}}}'
            f'@top-right{{content:"{fecha}";font:9px Arial;color:{TINTA2}}}'
            '@bottom-center{content:"Página " counter(page) " de " counter(pages);'
            f"font:9px Arial;color:{TINTA2}}}}}"
        )

    return (
        hoja("parte", f"{f} · 07:00")
        + hoja("anexo", f)
        + ".parte{page:parte}.anexo{page:anexo}"
        + f".parte,.anexo{{font:11px/1.4 Arial,Helvetica,sans-serif;color:{TINTA}}}"
        ".parte h1,.anexo h1{font-size:14px;font-weight:600;margin:0 0 8px}"
        ".bar{padding:7px 9px;border-radius:5px;font-weight:600}"
        ".pill{font-size:9.5px;padding:1px 6px;border-radius:5px;white-space:nowrap;"
        "font-weight:400}"
        + "".join(
            f".pill.{k},.bar.{k}{{background:{bg};color:{fg}}}" for k, (bg, fg) in _PILL.items()
        )
        # page 2: mockup B, one card per viceministerio on a portrait sheet
        + hoja("tablero", f)
        + f".tablero-v{{page:tablero;font:11px/1.4 Arial,Helvetica,sans-serif;color:{TINTA}}}"
        ".tablero-v h1{font-size:14px;font-weight:600;margin:2px 0 8px}"
        ".kpis{display:grid;grid-template-columns:1fr 1fr 1fr;gap:6px}"
        f".kpi{{border:1px solid {REGLA};background:{FONDO};border-radius:5px;padding:6px 8px}}"
        ".kpi b{font-size:20px}"
        f".kpi span{{display:block;color:{TINTA2};font-size:10px}}"
        ".kpi:nth-child(1) b,.kpi:nth-child(5) b{color:#b42318}.kpi:nth-child(2) b{color:#b54708}"
        f".ley{{font-size:9.5px;color:{TINTA2};margin-bottom:4px}}.ley span{{margin-right:12px}}"
        ".ley i{display:inline-block;width:9px;height:9px;border-radius:2px;margin-right:4px;"
        "vertical-align:-1px}"
        f".vm{{border:1px solid {REGLA};border-radius:5px;padding:7px 9px;margin:6px 0;"
        "break-inside:avoid}.vmh{display:flex;justify-content:space-between}"
        f".vmh span{{color:{TINTA2}}}"
        ".vbar{display:flex;height:12px;border-radius:3px;overflow:hidden;margin:5px 0 4px}"
        f".vbar span{{display:block;height:12px}}.vmd{{font-size:10px;color:{TINTA2};margin:2px 0}}"
        ".blq{display:grid;grid-template-columns:300px 1fr;gap:14px;align-items:start}"
        f".pie2{{font-size:9px;color:{TINTA2};border-top:1px solid {REGLA};margin-top:12px;"
        "padding-top:6px}"
        ".sec{font-size:9px;letter-spacing:.06em;text-transform:uppercase;"
        f"color:{TINTA2};margin:12px 0 5px}}"
        ".act{border-left:3px solid #E24B4A;padding:6px 8px;margin:5px 0;background:#f2f2f0;"
        "border-radius:0 5px 5px 0;break-inside:avoid}.act.o{border-color:#EF9F27}"
        f".act small{{display:block;color:{TINTA2};margin-top:3px;font-size:10.5px}}"
        ".row{display:flex;justify-content:space-between;gap:8px;padding:4px 0;"
        "border-bottom:1px solid #e4e4e0}"
        f".why{{color:{TINTA2};font-size:10.5px;margin-top:2px}}"
        ".g2{display:grid;grid-template-columns:28mm 1fr;gap:2px 8px;margin-top:5px;"
        f"font-size:10.5px}}.g2>span{{color:{TINTA2}}}"
        ".pts{margin:0;padding-left:14px}.pts li{margin:1px 0}"
        ".rec{border-top:1px dashed #cfcfca;margin-top:5px;padding-top:4px;font-size:10.5px}"
        ".vcard{border:1px solid #e4e4e0;border-radius:5px;padding:6px 8px;margin:5px 0;"
        "break-inside:avoid}"
        ".pend{width:100%;border-collapse:collapse;font-size:10.5px}"
        f".pend th{{font-weight:600;font-size:9px;color:{TINTA2};text-align:right;padding:3px 4px;"
        "border-bottom:1px solid #cfcfca}.pend td{text-align:right;padding:4px;"
        "border-bottom:1px solid #e4e4e0}.pend th:first-child,.pend td:first-child{text-align:left}"
        ".pend tr.v td{font-weight:600;background:#f2f2f0}"
        f".pend tr.s td:first-child{{padding-left:14px;color:{TINTA2}}}"
        f".anexo .sub{{font-size:9px;color:{TINTA2};margin-top:4px}}"
    )


def documento(t_: dict, lista: dict, hoy: date, parte: dict | None = None) -> str:
    """Without a `parte`: the dashboard, then the report body exactly as reporte_partes.html renders
    it. With one: the three sheets of the approved mockup, parte, dashboard, annex."""
    head = '<!doctype html><html lang="es"><head><meta charset="utf-8">'
    titulo = f"<title>Reporte diario SIGC {hoy:%d/%m/%Y}</title>"
    if parte is not None:
        from app.services import reporte_parte  # noqa: PLC0415

        return (
            f"{head}{titulo}<style>{_CSS}{_css_parte(hoy)}</style></head>"
            f'<body style="margin:0">{reporte_parte.html_pdf(parte, hoy)}'
            f"{tablero_parte_html(t_, hoy, parte)}"
            f"{reporte_parte.html_anexo_pdf(parte, hoy, t_.get('cifras'))}</body></html>"
        )
    cuerpo = re.search(r"<body[^>]*>(.*)</body>", reporte_partes.html(lista, hoy), re.S).group(1)
    return (
        f"{head}{titulo}<style>{_CSS}</style></head>"
        f'<body style="margin:0">{tablero_html(t_, hoy)}'
        f'<div class="reporte">{cuerpo}</div></body></html>'
    )


def _fetcher():
    """Rejects every URL but data: — the page carries case text and must never fetch anything
    from the network or the disk (no base_url either)."""
    from weasyprint.urls import URLFetcher  # noqa: PLC0415  (heavy; only when the PDF is on)

    class SoloData(URLFetcher):
        def fetch(self, url, headers=None):
            if not url.lower().startswith("data:"):
                raise ValueError(f"recurso externo bloqueado en el PDF: {url[:60]}")
            return super().fetch(url, headers)

    return SoloData(allowed_protocols=("data",), allow_redirects=False, timeout=1)


def a_pdf(html_: str) -> bytes:
    from weasyprint import HTML  # noqa: PLC0415  (heavy; only when REPORTE_URGENTE_PDF is on)

    return HTML(string=html_, url_fetcher=_fetcher()).write_pdf()


async def generar(
    session: AsyncSession, user, lista: dict, hoy: date, parte: dict | None = None
) -> bytes:
    """The attachment; `lista` is the same (contact-free) list as the mail."""
    html_ = documento(await cifras_mod.tablero(session, user, lista, hoy), lista, hoy, parte)
    # weasyprint blocks for seconds: off the loop, so the report's lock keeps being renewed
    return await asyncio.to_thread(a_pdf, html_)


# ---- tablero diario: one A4-landscape page ---------------------------------------------------
# level -> (label, map fill, label background, label text); spec 2026-11-18, palette v2
_NIV = {
    "critico": ("CRÍTICO", "#c01048", "#ffe4e8", "#a11043"),
    "alto": ("ALTO", "#ef6820", "#fdead7", "#b93815"),
    "medio": ("MEDIO", "#eaaa08", "#fefbe8", "#8a6100"),
    "bajo": ("BAJO", "#5fb3a8", "#e6f7f4", "#0e6b62"),
    None: ("SIN CASOS", "#d0d5dd", "#f2f4f7", "#667085"),
}
_MESES = "enero febrero marzo abril mayo junio julio agosto septiembre octubre noviembre diciembre"
_MESES = _MESES.split()
_DIAS = "lunes martes miércoles jueves viernes sábado domingo".split()
# shortcut: linear lon/lat -> map box over Bolivia's bounds; fine at 5 km, not for surveying
_LON, _LAT = (-69.65, -57.45), (-9.67, -22.9)
_CIFRAS = (
    ("bloqueos_activos", "Bloqueos activos", "r"),
    ("casos_crisis", "Casos en crisis", "a"),
    ("compromisos_vencidos", "Compromisos vencidos", "y"),
    ("casos_abiertos", "Casos abiertos", "s"),
    ("plazos_hoy", "Plazos hoy", "s"),
    ("notas_24h", "Notas de prensa 24 h", "s"),
)  # fmt: skip
_CLASE = {"critico": "cr", "alto": "al"}
_SIN = '<div class="sin">Sin novedades</div>'


def _t(x, n: int) -> str:
    return _e(_recortar(str(x or "").strip(), n))


def _mapa_tablero(t: dict) -> str:
    deps = {d["nombre"]: d for d in t["departamentos"]}
    o = ""
    for nombre, d in _MAPA["departamentos"].items():
        fill = _NIV[deps.get(nombre, {}).get("nivel")][1]
        o += (
            f'<path d="{d}" fill="{fill}" fill-opacity="0.85" fill-rule="evenodd" '
            'stroke="#ffffff" stroke-width="1.4"/>'
        )
    for nombre, (x, y) in _MAPA["etiquetas"].items():
        o += (
            f'<text x="{x}" y="{y}" text-anchor="middle" font-size="10.5" font-weight="700" '
            f'fill="#101828" font-family="Arial,Helvetica,sans-serif">{_e(nombre)}</text>'
        )
    for p in t["puntos_bloqueo"]:
        x = (p["lon"] - _LON[0]) / (_LON[1] - _LON[0]) * _MAPA["ancho"]
        y = (p["lat"] - _LAT[0]) / (_LAT[1] - _LAT[0]) * _MAPA["alto"]
        o += (
            f'<circle cx="{x:.1f}" cy="{y:.1f}" r="7" fill="#fff"/>'
            f'<circle cx="{x:.1f}" cy="{y:.1f}" r="5" fill="#101828"/>'
        )
    return (
        f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {_MAPA["ancho"]} {_MAPA["alto"]}" '
        f'width="250" height="{250 * _MAPA["alto"] / _MAPA["ancho"]:.0f}">{o}</svg>'
    )


def _filas_deps(t: dict) -> str:
    orden = list(_NIV)
    deps = sorted(
        t["departamentos"], key=lambda d: (orden.index(d["nivel"]), -d["bloqueos"], -d["casos"])
    )
    o = ""
    for d in deps:
        rot, fill, bg, fg = _NIV[d["nivel"]]
        o += (
            f'<tr><td><i style="background:{fill}"></i>{_e(d["nombre"])}</td>'
            f'<td class="n">{d["casos"] or "–"}</td><td class="n">{d["bloqueos"] or "–"}</td>'
            f'<td><span class="chip" style="background:{bg};color:{fg}">{rot}</span></td></tr>'
        )
    return o


def _lista(items: list[str]) -> str:
    return '<ul class="l">' + "".join(f"<li>{i}</li>" for i in items) + "</ul>" if items else _SIN


def _dm(iso) -> str:
    """ISO date -> dd/mm."""
    return f"{iso[8:10]}/{iso[5:7]}" if iso and len(iso) >= 10 else "s/f"


def _etq_caso(nivel) -> str:
    return f" · {_NIV[nivel][0]}" if nivel else ""


def _tablero_css() -> str:
    return """
@page{size:A4 landscape;margin:0}
*{box-sizing:border-box}html,body{margin:0;padding:0}
body{font-family:Arial,Helvetica,sans-serif;color:#101828}
.hoja{width:1122px;height:790px;background:#fff;padding:14px 20px 8px;overflow:hidden}
header{display:flex;align-items:center;height:46px}
.logo{width:150px;font-weight:800;font-size:22px;color:#134e48;line-height:1}
.logo small{display:block;font-size:9px;letter-spacing:1.5px;color:#475467;font-weight:600;margin-top:3px}
.tit{flex:1;text-align:center;border-left:1px solid #d0d5dd;padding-left:14px}
.tit h1{margin:0;font-size:20px;color:#134e48}.tit h1 b{color:#0e9384}
.tit p{margin:2px 0 0;color:#475467;font-size:12px}
.fecha{background:#134e48;color:#fff;border-radius:10px;padding:6px 14px;font-size:10px;line-height:1.3}
.fecha b{display:block;font-size:14px}
.kpis{display:flex;gap:9px;margin-top:8px}
.k{flex:1;border-radius:10px;padding:6px 10px;border:1px solid #eaecf0;height:46px;display:flex;align-items:center}
.k .n{font-size:26px;font-weight:800;margin-right:9px}
.k b{font-size:11.5px}
.k.r{background:#fff1f3;border-color:#fecdd6}.k.r .n{color:#c01048}
.k.a{background:#fef6ee;border-color:#f9dbaf}.k.a .n{color:#e04f16}
.k.y{background:#fefce8;border-color:#f3e38b}.k.y .n{color:#8a6100}
.k.s .n{color:#134e48}
main{display:flex;gap:10px;margin-top:8px;height:640px;overflow:hidden}
.p{border:1px solid #eaecf0;border-radius:10px;overflow:hidden}
.p h2{margin:0;background:#134e48;color:#fff;font-size:12px;padding:5px 12px;text-transform:uppercase}
.p .c{padding:6px 10px;font-size:11px}
.terr{width:290px;height:640px}.terr .c{text-align:center}
.terr table{width:100%;border-collapse:collapse;font-size:11px;text-align:left}
.terr th{font-size:9.5px;color:#475467;border-bottom:1px solid #eaecf0}
.terr td{padding:1.5px 0;border-bottom:1px solid #f2f4f7}.terr .n{text-align:center;width:36px}
.terr i{display:inline-block;width:9px;height:9px;border-radius:50%;margin-right:5px}
.chip{display:inline-block;font-size:9px;font-weight:700;border-radius:5px;padding:2px 5px}
.ley{font-size:9.5px;color:#475467;margin:2px 0 4px}
.der{flex:1}.der>.p{margin-bottom:8px}
.top{height:150px}.top .c{display:flex;gap:7px}
.card{flex:1;border-radius:8px;padding:6px 8px;border:1px solid #eaecf0;background:#f9fafb;overflow:hidden}
.card .lugar{font-size:9.5px;color:#475467;font-weight:700}
.card h3{margin:3px 0 2px;font-size:11.5px;line-height:1.15}
.card p{margin:0;font-size:10px;line-height:1.25;color:#344054}
.cr{background:#fff1f3;border-color:#fecdd6}.al{background:#fef6ee;border-color:#f9dbaf}
.fila3{display:flex;gap:8px;height:196px}.fila3>.p{flex:1;margin:0}
ul.l{list-style:none;margin:0;padding:0}
ul.l li{padding:2.5px 0;border-bottom:1px solid #f2f4f7;font-size:10.5px;line-height:1.2}
ul.l li b{color:#134e48}ul.l li span{color:#475467}
.venc{color:#c01048;font-weight:700}
.fila4{display:flex;gap:8px;height:270px}.fila4>.p{margin:0}.esp{flex:1.7}.act{flex:1}
.esp dl{display:block;margin:0;font-size:10.5px}
.esp dt{font-weight:700;color:#134e48;margin-top:3px}.esp dd{margin:0;color:#344054;line-height:1.25}
.esp .rec{margin-top:5px;background:#f0fdf9;border:1px solid #99f6e0;border-radius:7px;padding:5px 9px}
.esp .ttl{font-weight:800;font-size:11.5px}
.sin{color:#667085;font-style:italic;padding:4px 0}
footer{margin-top:2px;font-size:9px;color:#667085;border-top:1px solid #eaecf0;padding-top:3px}
"""  # noqa: E501


def tablero_diario_html(t: dict, hoy: date) -> str:
    fecha = f"{_DIAS[hoy.weekday()]} {hoy.day} de {_MESES[hoy.month - 1]} de {hoy.year}"
    kpis = "".join(
        f'<div class="k {c}"><div class="n">{t["cifras"][k]}</div><b>{_e(r)}</b></div>'
        for k, r, c in _CIFRAS
    )
    casos = (
        "".join(
            f'<div class="card {_CLASE.get(c["nivel"], "")}">'
            f'<div class="lugar">{_t(c["departamento"], 30)}{_etq_caso(c["nivel"])}</div>'
            f'<h3>{_t(c["titulo"], 70)}</h3><p>{_t(c["porque"], 90)}</p></div>'
            for c in t["casos"]["items"]
        )
        or _SIN
    )
    resto = t["casos"]["total"] - len(t["casos"]["items"])
    mas = f'<div class="sin">+{resto} más</div>' if resto > 0 else ""
    bloqueos = _lista([
        f'<b>{_t(b["lugar"], 40)}</b> <span>· {_dm(b["desde"])} · '
        f'{_e(b["caso"]["codigo"]) if b["caso"] else "ABC, sin caso"}</span>'
        for b in t["bloqueos"]["items"]
    ])  # fmt: skip
    vence = _lista([
        f'<b class="{"venc" if v["vencido"] else ""}">{_dm(v["fecha"])}</b> '
        f'{_t(v["texto"], 60)} <span>{_e(v["caso"]["codigo"]) if v["caso"] else ""}</span>'
        for v in t["vence"]["items"]
    ])  # fmt: skip
    prensa = _lista([
        f'<b>{_t(p["titulo"], 80)}</b> <span>· {_t(p["medio"], 24)}</span>'
        for p in t["prensa"]["items"]
    ])  # fmt: skip
    cd = t["caso_del_dia"]
    if cd:
        filas = (
            ("Qué piden", cd["que_piden"], 400),
            ("Qué se respondió", cd["que_se_respondio"], 300),
            ("Compromiso pendiente", cd["compromiso_pendiente"], 200),
            ("Si no se atiende", cd["si_no_se_atiende"], 250),
        )
        dl = "".join(f"<dt>{r}</dt><dd>{_t(v, n)}</dd>" for r, v, n in filas if v)
        rec = (
            f'<div class="rec"><b>Se recomienda:</b> {_t(cd["se_recomienda"], 300)}</div>'
            if cd["se_recomienda"]
            else ""
        )
        esp = (
            f'<div class="ttl">{_e(cd["codigo"])} · {_t(cd["titulo"], 80)}</div><dl>{dl}</dl>{rec}'
        )
    else:
        esp = _SIN
    actores = _lista([
        f'<b>{_t(a["nombre"], 50)}</b> <span>· {_e(a["tipo"])} · '
        f'{_e(a["caso"]["codigo"]) if a["caso"] else ""}</span>'
        for a in t["actores"]
    ])  # fmt: skip
    return f"""<!doctype html><html lang="es"><head><meta charset="utf-8">
<title>Tablero diario {hoy.isoformat()}</title><style>{_tablero_css()}</style></head><body>
<div class="hoja">
<header><div class="logo">SIGC<small>GESTIÓN DE LA CONFLICTIVIDAD</small></div>
<div class="tit"><h1>TABLERO DIARIO DE CONFLICTIVIDAD</h1><p>{_t(t["institucion"], 90)}</p></div>
<div class="fecha">Situación al<b>{fecha}</b>Fuente: SIGC</div></header>
<section class="kpis">{kpis}</section>
<main>
<section class="p terr"><h2>Situación territorial</h2><div class="c">{_mapa_tablero(t)}
<div class="ley">● bloqueo activo · color = riesgo más alto del departamento</div>
<table><tr><th>Departamento</th><th class="n">Casos</th><th class="n">Bloq.</th><th>Riesgo</th></tr>
{_filas_deps(t)}</table></div></section>
<div class="der">
<section class="p top"><h2>Casos que requieren atención hoy</h2><div class="c">{casos}{mas}</div></section>
<div class="fila3">
<section class="p"><h2>Bloqueos activos</h2><div class="c">{bloqueos}</div></section>
<section class="p"><h2>Vence hoy y próximos días</h2><div class="c">{vence}</div></section>
<section class="p"><h2>Lo que dice la prensa</h2><div class="c">{prensa}</div></section></div>
<div class="fila4">
<section class="p esp"><h2>Caso del día</h2><div class="c">{esp}</div></section>
<section class="p act"><h2>Actores clave</h2><div class="c">{actores}</div></section></div>
</div></main>
<footer>Generado por el SIGC · {fecha}</footer></div></body></html>"""  # noqa: E501


async def generar_tablero(
    session: AsyncSession, user, hoy: date, tablero: dict | None = None
) -> bytes:
    from datetime import datetime  # noqa: PLC0415

    from app.core.dates import LA_PAZ  # noqa: PLC0415
    from app.services import tablero_diario  # noqa: PLC0415

    ahora = datetime(hoy.year, hoy.month, hoy.day, 12, tzinfo=LA_PAZ)
    if tablero is None:  # the 07:00 report passes its own board so mail and PDF agree
        tablero = await tablero_diario.armar(session, user, ahora)
    html_ = tablero_diario_html(tablero, hoy)
    return await asyncio.to_thread(a_pdf, html_)
