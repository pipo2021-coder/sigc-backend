from datetime import date

from app.services import reporte_parte as rp

HOY = date(2026, 11, 17)


def _caso(**kw) -> rp.CasoParte:
    base = dict(
        id="1", titulo="Bloqueo en Caracollo", fase="crisis", estado="activo", riesgo=80.0,
        nivel="alto", riesgo_ayer=None, dias_sin_avance=None, bloqueo_activo=True,
        escalado_sin_respuesta=False, vence_en_horas=None, pide="Reunión con el ministro",
        encargado="María Pérez", donde=rp.Donde("Dirección Jurídica", 4, 11), recomienda=None,
    )  # fmt: skip
    return rp.CasoParte(**{**base, **kw})


def _parte(casos=None, viene=None, movimiento=None) -> dict:
    casos = [_caso()] if casos is None else casos
    return rp.armar(
        casos,
        movimiento or {"nuevos": 2},
        viene or [{"dia": "Jue 19", "mail": "vence plazo de X", "pdf": "plazo X"}],
    )


def test_texto_orden_fijo():
    t = rp.texto(_parte(), HOY)
    pos = [
        t.index(s)
        for s in ("Estado general", "Desde ayer", "REQUIEREN ACCIÓN HOY", "Bloqueo en Caracollo")
    ]
    assert pos == sorted(pos)
    assert t.index("Bloqueo en Caracollo") < t.index("vence plazo de X") < t.index("Anexo:")


def test_donde_esta_formato_y_detenido():
    t = rp.texto(_parte(), HOY)
    assert "Dónde está: Dirección Jurídica hace 4 días · 11 días desde el ingreso" in t
    assert "detenido" not in t
    d = rp.Donde("Dirección Jurídica", 6, 11)
    assert "· detenido" in rp.texto(_parte([_caso(donde=d)]), HOY)


def test_sin_ubicacion_registrada():
    assert "Dónde está: sin ubicación registrada" in rp.texto(_parte([_caso(donde=None)]), HOY)


def test_sin_encargado():
    assert "Encargado: sin responsable asignado" not in rp.texto(
        _parte([_caso(encargado=None)]), HOY
    )


def test_se_recomienda_solo_si_hay():
    assert "Se recomienda" not in rp.texto(_parte(), HOY)
    assert "Se recomienda: Llamar" in rp.texto(_parte([_caso(recomienda="Llamar")]), HOY)
    assert "Se recomienda: Llamar" in rp.html(_parte([_caso(recomienda="Llamar")]), HOY)


def test_nunca_dice_tramite_ni_responsable():
    p = _parte([_caso(encargado=None), _caso(id="2", donde=None)])
    for s in (rp.texto(p, HOY), rp.html(p, HOY), rp.whatsapp(p, HOY)):
        assert "Trámite" not in s and "Responsable" not in s


def test_y_n_mas_en_el_anexo():
    casos = [_caso(id=str(i)) for i in range(8)]
    assert "y 3 más en el anexo" in rp.texto(_parte(casos), HOY)


def test_whatsapp_dice_en_el_correo_y_singular_de_dia():
    casos = [_caso(id=str(i)) for i in range(8)]
    assert "y 3 más en el correo" in rp.whatsapp(_parte(casos), HOY)
    d = rp.Donde("Dirección Jurídica", 1, 3)
    assert "hace 1 día ·" in rp.texto(_parte([_caso(donde=d)]), HOY)


def test_html_escapa_titulo():
    h = rp.html(_parte([_caso(titulo="<b>&")]), HOY)
    assert "&lt;b&gt;&amp;" in h and "<b>&<" not in h
    assert h.startswith("<!doctype html>")


def test_whatsapp_corto_con_donde_y_encargado():
    w = rp.whatsapp(_parte(), HOY)
    assert "Bloqueo en Caracollo — Dirección Jurídica, 4 días · María Pérez" in w
    assert "vence plazo" not in w and len(w) < 1200


def test_verde_una_frase():
    p = _parte([_caso(fase="negociacion", bloqueo_activo=False)], viene=[])
    t = rp.texto(p, HOY)
    assert "Sin novedad: ningún caso requiere acción hoy" in t
    assert "Encargado" not in t


_CLAVES = ("pendientes", "vencidos", "retraso_max", "retraso_prom")


def _cifras_pend(n_vice=2):
    def v(nombre, pend, venc, mx, pr, tuicion=(), propios=(0, 0, None, None)):
        return {
            "corto": nombre,
            "pendientes": pend,
            "vencidos": venc,
            "retraso_max": mx,
            "retraso_prom": pr,
            "tuicion": list(tuicion),
            "propios": dict(zip(_CLAVES, propios, strict=False)),
        }

    tui = [
        {"entidad": "IPDSA", "pendientes": 6, "vencidos": 6, "retraso_max": 30, "retraso_prom": 12}
    ]
    vs = [v("Agro", 31, 9, 30, 12, tui, (25, 3, 8, 5))] + [
        v(f"V{i}", 5 - i, 0, None, None, (), (5 - i, 0, None, None)) for i in range(n_vice - 1)
    ]
    return {"viceministerios": vs}


def test_tabla_pendientes_filas_y_guion_sin_vencidos():
    h = rp._tabla_pendientes(_cifras_pend())
    assert "Agro" in h and "IPDSA (tuición)" in h and "Dirección propia" in h
    assert h.count("Dirección propia") == 1  # V0 has nothing overdue: no own-units row
    assert 'pill r">30 d' in h  # max delay >= 30 is red
    assert "30 d" in h and "12 d" in h and "—" in h  # V0 has nothing overdue
    assert "Retraso = días desde el plazo vencido" in h


def test_tabla_pendientes_tope_de_cinco():
    h = rp._tabla_pendientes(_cifras_pend(8))
    assert h.count('class="v"') == 5 and "y 3 viceministerios más" in h


def test_anexo_con_y_sin_cifras():
    parte = _parte()
    assert 'class="pend"' in rp.html_anexo_pdf(parte, HOY, _cifras_pend())
    assert 'class="pend"' not in rp.html_anexo_pdf(parte, HOY)


def test_ficha_pdf_detallada():
    c = _caso(
        quien_pide="Federación de Yapacaní", dirigente="Juan Mamani", lugar="Yapacaní, Santa Cruz",
        puntos=[("Asfaltado", "vencido 9 d", "r"), ("Saneamiento", "respondido", "g")],
        si_no="anunciaron vigilia", recomienda="convocar a la mesa",
    )  # fmt: skip
    h = rp.html_pdf(_parte([c]), HOY)
    assert "Quién pide" in h and "encabeza: Juan Mamani" in h
    assert "Asfaltado" in h and "vencido 9 d" in h and "respondido" in h
    assert "Si no se responde" in h and "anunciaron vigilia" in h
    assert 'class="rec"' in h


def test_ficha_pdf_sin_datos_no_inventa():
    h = rp.html_pdf(_parte([_caso(donde=None, encargado=None, pide=None)]), HOY)
    assert "Quién pide" not in h and "Si no se responde" not in h and "Hoy pide" not in h
    assert "sin ubicación registrada" in h


def test_viene_tarjetas_pdf():
    v = [{"dia": "Vie 21", "mail": "paro", "pdf": "paro", "tipo": "anunciado",
          "titulo": "paro anunciado", "campos": [("Fuente", "prensa (2 notas)")]}]  # fmt: skip
    h = rp.html_pdf(_parte(viene=v), HOY)
    assert 'class="vcard"' in h and "anunciado" in h and "prensa (2 notas)" in h


def test_puntos_estados():
    from datetime import datetime, timedelta, timezone

    ahora = datetime(2026, 11, 17, 7, tzinfo=timezone(timedelta(hours=-4)))
    iso = lambda d: (ahora + d).isoformat()  # noqa: E731
    items = [
        {"tipo": "punto_vencido", "objeto": {"texto": "A"},
         "plazo": {"fecha": iso(timedelta(days=-3))}},
        {"tipo": "punto_por_vencer", "objeto": {"texto": "B"},
         "plazo": {"fecha": iso(timedelta(hours=10))},
         "que_piden": {"puntos": ["A", "B", "C", "D"], "respondido": [False, False, True, False]}},
    ]  # fmt: skip
    assert rp._puntos(items, ahora) == [
        ("A", "vencido 3 d", "r"), ("B", "vence 10 h", "o"),
        ("C", "respondido", "g"), ("D", "en plazo", "n"),
    ]  # fmt: skip
