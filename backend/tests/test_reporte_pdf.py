from datetime import date, timedelta

import pytest

from app.services import reporte_partes, reporte_pdf
from app.services.cifras_diarias import crecimiento, nota_tuicion

HOY = date(2026, 11, 11)


def _cifras(**extra):
    agro = {
        "corto": "Desarrollo Agropecuario",
        "pendientes": 31,
        "vencidos": 9,
        "vencen_48h": 5,
        "nombre": "VICEMINISTERIO DE DESARROLLO AGROPECUARIO Y AGROFORESTAL",
        "tuicion": [
            {"entidad": "IPDSA", "pendientes": 6, "vencidos": 6},
            {"entidad": "IPD PACU", "pendientes": 1, "vencidos": 1},
        ],
        "propios": {"pendientes": 24, "vencidos": 2},
    }
    desp = {
        "corto": "Despacho y Gabinete",
        "pendientes": 7,
        "vencidos": 1,
        "vencen_48h": 1,
        "nombre": "Despacho y Gabinete",
        "tuicion": [],
        "propios": {"pendientes": 7, "vencidos": 1},
    }
    c = {
        "fecha": HOY.isoformat(),
        "viceministerios": [agro, desp],
        "vencidos_por_unidad": [
            {"unidad": "IPDSA", "vencidos": 6, "viceministerio": "Desarrollo Agropecuario"},
            {
                "unidad": "Jefatura de gabinete",
                "vencidos": 4,
                "viceministerio": "Despacho y Gabinete",
            },
        ],
        "escalamientos": [
            {"corto": "Desarrollo Agropecuario", "direccion": 2, "viceministerio": 9, "gabinete": 0}
        ],
        "escalamientos_prensa": 13,
        "bloqueos": [
            {"departamento": "Cochabamba", "con_caso": 1, "sin_caso": 3},
            {"departamento": "La Paz", "con_caso": 2, "sin_caso": 2},
            {"departamento": "Lugar sin registrar", "con_caso": 0, "sin_caso": 3},
        ],
        "totales": {
            "pendientes": 38,
            "vencidos": 10,
            "vencen_48h": 6,
            "gabinete": 13,
            "escalamientos": 24,
            "bloqueos": 11,
            "riesgo_alto": 11,
        },
    }
    return c | extra


def _t(c, var=None, cr=None):
    return {"cifras": c, "variacion": var, "crecimiento": cr}


def _lista():
    return {
        "hasta": "x",
        "frase": "Hoy hay 11 bloqueos.",
        "items": [],
        "observacion": [],
        "ayer": [],
    }


def test_page_one_titles_state_the_conclusion():
    h = reporte_pdf.tablero_html(_t(_cifras()), HOY)
    for t in (
        "Desarrollo Agropecuario tiene 9 de los 10 vencidos",
        "Desarrollo Agropecuario ya tiene 9 escalamientos en el Viceministerio",
        "Cochabamba y La Paz concentran 8 de los 11 bloqueos",
        "IPDSA acumula 6 de los 10 vencidos",
        "Vencidos: IPDSA 6 · IPD PACU 1 (bajo tuición) · propios 2",
        "Por notas de prensa (sin unidad)",
    ):
        assert t in h, t
    assert "no fiable" not in h.lower() and "tiempo de respuesta" not in h.lower()


def test_footnote_spells_out_official_names():
    h = reporte_pdf.tablero_html(_t(_cifras()), HOY)
    assert "Desarrollo Agropecuario: Viceministerio de Desarrollo Agropecuario y Agroforestal" in h
    # the escalation bars count points, the figure on top counts cases (consultas.en_gabinete)
    assert "Las barras de escalamientos cuentan puntos" in h
    assert "«Escalados a Gabinete» cuenta casos" in h


def test_change_since_yesterday_until_four_weeks_of_photos():
    c = _cifras()
    ayer = _cifras(totales=c["totales"] | {"vencidos": 8})
    ayer["viceministerios"] = [
        ayer["viceministerios"][0] | {"vencidos": 7},
        ayer["viceministerios"][1],
    ]
    from app.services.cifras_diarias import variacion

    h = reporte_pdf.tablero_html(_t(c, variacion(c, ayer)), HOY)
    assert "Desarrollo Agropecuario sumó 2 vencidos desde ayer" in h and "▲ 2 desde ayer" in h
    primera = reporte_pdf.tablero_html(_t(c), HOY)
    assert "Desde ayer" not in primera  # no photo to compare with: no empty block
    assert "Escalados a Gabinete" in primera and "Esperan su decisión" not in primera


def test_growth_line_once_there_are_four_weeks():
    c = _cifras()
    hist = []
    for k in range(5):
        f = c | {
            "viceministerios": [
                c["viceministerios"][0] | {"pendientes": 20 + 3 * k},
                c["viceministerios"][1],
            ]
        }
        hist.append((HOY - timedelta(weeks=4 - k), f))
    h = reporte_pdf.tablero_html(_t(c, None, crecimiento(c, hist, HOY)), HOY)
    assert "Desarrollo Agropecuario pasó de 20 a 32 pendientes en 4 semanas" in h
    assert "<polyline" in h


def test_document_is_dashboard_then_the_report_as_mailed():
    lista = _lista()
    doc = reporte_pdf.documento(_t(_cifras()), lista, HOY)
    cuerpo = reporte_partes.html(lista, HOY)
    assert doc.index('class="tablero"') < doc.index('class="reporte"')
    assert cuerpo.split("<body", 1)[1].split(">", 1)[1].rsplit("</body>", 1)[0] in doc


def test_pdf_carries_the_recommendation_line():
    from tests.test_reporte_partes import _fila
    from tests.test_reporte_partes import _lista as _agenda

    fila = _fila("c", "compromiso_vencido", "Chiquiña: falta el técnico", banda="vencido",
                 plazo={"fecha": "2026-11-01", "texto": "venció hace 10 días"})  # fmt: skip
    fila["textos"]["recomienda"] = "pedir la fecha de la visita del técnico en 2 días"
    doc = reporte_pdf.documento(_t(_cifras()), _agenda([fila]), HOY)
    assert (
        "<b>Se recomienda:</b>" in doc
        and "pedir la fecha de la visita del técnico en 2 días." in doc
    )
    assert "#8a6400" in doc  # the IA mark travels into the PDF (B4-23)
    sin = _agenda([_fila("c", "compromiso_vencido", "Chiquiña", banda="vencido")])
    assert "Se recomienda" not in reporte_pdf.documento(_t(_cifras()), sin, HOY)


def test_fetcher_only_accepts_data_urls():
    f = reporte_pdf._fetcher()
    for url in ("http://example.invalid/x.png", "https://example.invalid/x", "file:///etc/passwd"):
        with pytest.raises(ValueError):
            f.fetch(url)
    assert f.fetch("data:text/plain;base64,aG9sYQ==") is not None


def test_render_never_reaches_network_or_files(monkeypatch):
    from weasyprint.urls import URLFetcher

    abiertos = []
    original = URLFetcher.open

    def espia(self, url, *a, **kw):
        abiertos.append(str(getattr(url, "full_url", url)))
        return original(self, url, *a, **kw)

    monkeypatch.setattr(URLFetcher, "open", espia)
    html_ = (
        '<html><body><p>caso</p><img src="http://example.invalid/x.png">'
        '<img src="file:///etc/passwd"><link rel="stylesheet" href="file:///etc/hosts">'
        "</body></html>"
    )
    pdf = reporte_pdf.a_pdf(html_)
    assert pdf.startswith(b"%PDF")
    assert not [u for u in abiertos if not u.startswith("data:")]


def test_tuicion_note_lists_entities_when_nothing_is_overdue():
    entidades = (("AAPS", 2), ("EMAGUA", 1), ("EPSAS", 1), ("SENASBA", 1))
    v = {
        "corto": "Agua y Riego",
        "pendientes": 30,
        "vencidos": 0,
        "propios": {"pendientes": 25, "vencidos": 0},
        "tuicion": [{"entidad": e, "pendientes": p, "vencidos": 0} for e, p in entidades],
    }
    nota = nota_tuicion(v)
    assert nota == "Bajo tuición 5 de 30: AAPS 2 · EMAGUA 1 · EPSAS 1 · 1 más"


async def test_pdf_is_rendered_off_the_event_loop(monkeypatch):
    """Second review pass (b): weasyprint blocks for seconds; on the loop it also stopped the
    heartbeat that keeps the report's lock alive."""
    import threading  # noqa: PLC0415

    hilos = []

    async def tablero(*a):
        return {}

    def a_pdf(html_):
        hilos.append(threading.current_thread())
        return b"%PDF"

    monkeypatch.setattr(reporte_pdf.cifras_mod, "tablero", tablero)
    monkeypatch.setattr(reporte_pdf, "documento", lambda *a: "<html></html>")
    monkeypatch.setattr(reporte_pdf, "a_pdf", a_pdf)
    assert await reporte_pdf.generar(None, None, {}, HOY) == b"%PDF"
    assert hilos and hilos[0] is not threading.main_thread()


def test_pdf_parte_is_three_sheets_like_the_mockup():
    from app.services import reporte_parte

    parte = reporte_parte.armar([], {}, [])
    doc = reporte_pdf.documento(_t(_cifras()), _lista(), HOY, parte)
    assert doc.index('class="parte"') < doc.index('class="tablero-v"') < doc.index('class="anexo"')
    assert "Página " in doc and "SIGC · MPSMAyA" in doc and 'class="reporte"' not in doc
    # without a parte the document is exactly the old one
    assert reporte_pdf.documento(_t(_cifras()), _lista(), HOY) == reporte_pdf.documento(
        _t(_cifras()), _lista(), HOY, None
    )


def test_pdf_parte_page_two_one_card_per_viceministerio():
    from app.services import reporte_parte

    parte = reporte_parte.armar([], {}, [])
    parte["bloqueos"] = [{"nombre": "Ruta troncal Yapacaní", "desde": "2026-11-09T08:00:00-04:00"}]
    doc = reporte_pdf.documento(_t(_cifras()), _lista(), HOY, parte)
    p2 = doc[doc.index('class="tablero-v"') : doc.index('class="anexo"')]
    assert "scale(.613)" not in doc
    assert p2.count('class="vm"') == 2
    assert "31 puntos · 9 vencidos" in p2 and "7 puntos · 1 vencido<" in p2
    assert "<b>IPDSA 6</b> · IPD PACU 1 · propios 2" in p2
    assert "Escalado: Dirección 2 · Viceministerio 9 · Gabinete 0" in p2
    assert "Vencidos: propios 1" in p2 and p2.count("sin escalamientos") == 1
    assert "Por notas de prensa (sin unidad): 13 escalamientos" in p2
    assert "Ruta troncal Yapacaní" in p2 and "día 3" in p2
    assert "Casos en riesgo alto" in p2 and "<svg" in p2


def test_pdf_parte_page_two_tuicion_without_overdue():
    from app.services import reporte_parte

    c = _cifras(escalamientos=[], escalamientos_prensa=0)
    agua = c["viceministerios"][0] | {
        "corto": "Agua y Riego",
        "vencidos": 0,
        "tuicion": [{"entidad": "AAPS", "pendientes": 2, "vencidos": 0}],
        "propios": {"pendientes": 29, "vencidos": 0},
    }
    c["viceministerios"] = [agua]
    p2 = reporte_pdf.documento(_t(c), _lista(), HOY, reporte_parte.armar([], {}, []))
    assert "Tuición: AAPS 2 | sin escalamientos" in p2
    assert "notas de prensa" not in p2.split('class="tablero-v"')[1].split('class="anexo"')[0]
