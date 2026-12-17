from datetime import date

from app.services import reporte_pdf as rp

HOY = date(2026, 11, 18)
DEPS = ["La Paz", "Cochabamba", "Santa Cruz", "Potosí", "Oruro", "Chuquisaca", "Tarija", "Beni",
        "Pando"]  # fmt: skip


def _json(lleno=True, largo=False):
    t = {
        "fecha": HOY.isoformat(), "institucion": "Ministerio de prueba",
        "cifras": dict.fromkeys(("bloqueos_activos", "casos_crisis", "compromisos_vencidos",
                                 "casos_abiertos", "plazos_hoy", "notas_24h"), 0),
        "departamentos": [{"nombre": d, "casos": 0, "bloqueos": 0, "nivel": None} for d in DEPS],
        "puntos_bloqueo": [], "casos": {"total": 0, "items": []},
        "bloqueos": {"total": 0, "items": []}, "vence": {"total": 0, "items": []},
        "prensa": {"total": 0, "items": []}, "caso_del_dia": None, "actores": [],
    }  # fmt: skip
    if lleno:
        c = {"id": "1", "codigo": "C-1"}
        tit = "T" * (300 if largo else 20)
        t["departamentos"][0] = {"nombre": "La Paz", "casos": 5, "bloqueos": 2, "nivel": "critico"}
        t["puntos_bloqueo"] = [{"id": "b", "lat": -16.5, "lon": -68.1, "departamento": "La Paz"}]
        t["casos"]["items"] = [dict(c, titulo=tit, departamento="La Paz", nivel="critico",
                                    porque="Bloqueo activo") for _ in range(5)]  # fmt: skip
        t["bloqueos"]["items"] = [{"id": "b", "lugar": tit, "desde": "2026-11-16",
                                   "departamento": "La Paz", "caso": c}] * 6  # fmt: skip
        t["vence"]["items"] = [{"fecha": "2026-11-18", "texto": tit, "vencido": True,
                                "caso": c, "departamento": None}] * 6  # fmt: skip
        t["prensa"]["items"] = [{"titulo": tit, "medio": "Medio", "noticia_id": "n",
                                 "caso": None, "departamento": None}] * 4  # fmt: skip
        t["caso_del_dia"] = dict(c, titulo=tit, que_piden="P" * (2000 if largo else 50),
                                 que_se_respondio="R", compromiso_pendiente="C",
                                 si_no_se_atiende="S", se_recomienda="Dialogar")  # fmt: skip
        t["actores"] = [{"nombre": "Org", "tipo": "organización", "caso": c}] * 5
    return t


def _una_hoja(t):
    from weasyprint import HTML

    doc = HTML(string=rp.tablero_diario_html(t, HOY), url_fetcher=rp._fetcher()).render()
    assert len(doc.pages) == 1
    assert rp.a_pdf(rp.tablero_diario_html(t, HOY)).startswith(b"%PDF")


def test_one_page_full():
    _una_hoja(_json())


def test_one_page_long_texts():
    _una_hoja(_json(largo=True))


def test_one_page_empty():
    t = _json(lleno=False)
    _una_hoja(t)
    assert rp.tablero_diario_html(t, HOY).count("Sin novedades") == 6


def test_palette_and_levels():
    h = rp.tablero_diario_html(_json(), HOY)
    assert h.count('fill="#c01048"') == 1 and 'fill="#d0d5dd"' in h


def test_no_score_words():
    h = rp.tablero_diario_html(_json(), HOY).lower()
    assert "/10" not in h and "oportunidad" not in h


def test_more_cases_marker():
    t = _json()
    t["casos"]["total"] = 8
    assert "+3 más" in rp.tablero_diario_html(t, HOY)


def test_dates_dd_mm():
    h = rp.tablero_diario_html(_json(), HOY)
    assert "16/11" in h and "18/11" in h and "2026-11-16" not in h.split("</style>")[1]


def test_case_without_level_has_no_label():
    t = _json()
    t["casos"]["items"][0]["nivel"] = None
    assert (
        "SIN CASOS" not in rp.tablero_diario_html(t, HOY).split('class="card')[1].split("</h3>")[0]
    )
