"""The daily report in three parts (summary, cases, blockades) behind REPORTE_URGENTE_FORMATO."""

from datetime import date

from sqlalchemy import select

from app.core.config import settings
from app.core.db import SessionLocal
from app.models import Alerta
from app.models.alerta import TipoAlerta
from app.models.base import Rol
from app.services import reporte_grupo, reporte_partes, reporte_urgente
from app.services.notificaciones import enviar_pendientes
from tests.conftest import SmtpFalso

HOY = date(2026, 11, 11)


def _fila(caso_id, tipo, titulo="", banda="ahora", **extra):
    base = {
        "id": f"{tipo}:{caso_id}",
        "tipo": tipo,
        "banda": banda,
        "severidad": "rojo" if banda in ("ahora", "vencido", "decision") else "naranja",
        "cuando": "2026-11-11T08:00:00-04:00",
        "caso": {"id": caso_id, "codigo": f"SIGC-2026-{caso_id}", "titulo": titulo},
        "donde": {"texto": titulo.split(":")[0], "municipio": titulo.split(":")[0]},
        "desde": None,
        "quien_pide": {"organizacion": f"Organización {caso_id}", "dirigente": "Juan Pérez"},
        "que_piden": None,
        "plazo": None,
        "textos": {
            "titulo": titulo,
            "que_piden": f"lo que pide {caso_id}",
            "que_hacemos": f"lo que se hace en {caso_id}",
            "que_viene": f"lo que viene en {caso_id}",
        },
        "quien_lo_tiene": {
            "titular": f"Titular {caso_id}",
            "unidad": "Riego",
            "interno": "410",
            "celular": None,
        },
        "boton": {"verbo": "Ver caso"},
        "decision": None,
    }
    return base | extra


def _escalado(caso_id, titulo, verbo="Autorizar reunión", **extra):
    """Escalated to the top (urgencias bands it "ahora"); old decision fields must not leak."""
    return _fila(
        caso_id,
        "escalado_en_gabinete",
        titulo,
        boton={"verbo": verbo},
        decision={"texto": f"Definir si se recibe a {caso_id}.", "opciones": ["a", "b"]},
        **extra,
    )


def _bloqueo(caso_id, titulo, desde="2026-11-03T08:00:00-04:00", **extra):
    return _fila(caso_id, "bloqueo_activo", titulo, desde=desde, **extra)


def _abc(n, texto, desde="2026-06-22T04:00:00+00:00"):
    return {
        "id": f"bloqueo_activo:abc{n}",
        "tipo": "bloqueo_activo",
        "banda": "ahora",
        "caso": None,
        "donde": {"texto": texto, "municipio": None, "departamento": None},
        "desde": desde,
        "quien_pide": None,
        "que_piden": None,
        "quien_lo_tiene": None,
        "plazo": None,
        "textos": None,
        "decision": None,
        "boton": None,
    }


def _lista(items, observacion=(), ayer=()):
    return {
        "hasta": "2026-11-13T10:00:00-04:00",  # armed 11/11 10:00 La Paz
        "frase": "Hoy hay 4 bloqueos.",
        "items": list(items),
        "observacion": list(observacion),
        "ayer": list(ayer),
    }


def _real():
    """Shaped like ptest02 on 11/11: blocked and escalated cases, ABC roads."""
    pucarani = [
        _bloqueo("p", "Pucarani: bloquean la Ruta 2"),
        _escalado("p", "Pucarani: bloquean la Ruta 2"),
        _fila(
            "p",
            "punto_por_vencer",
            "Pucarani: bloquean la Ruta 2",
            plazo={"fecha": "2026-11-12", "texto": "vence mañana"},
        ),
    ]
    tarabuco = [
        _bloqueo("t", "Tarabuco: huelga de hambre"),
        _bloqueo("t", "Tarabuco: huelga de hambre", desde="2026-11-05T08:00:00-04:00"),
        _escalado("t", "Tarabuco: huelga de hambre", verbo="Decidir"),
    ]
    yotala = [_escalado("y", "Yotala: tanque de leche averiado", verbo="Pedir respuesta")]
    uncia = [_escalado("u", "Río Uncía: ultimátum del CODERU", verbo="Pedir fecha")]
    chiquina = [
        _fila(
            "c",
            "compromiso_vencido",
            "Chiquiña: falta el técnico",
            banda="vencido",
            plazo={"fecha": "2026-11-01", "texto": "venció hace 10 días"},
        )
    ]
    punata = [
        _fila(
            "n",
            "punto_por_vencer",
            "Punata: represa de Sarco",
            banda="manana",
            plazo={"fecha": "2026-11-12", "texto": "vence mañana"},
        )
    ]
    montero = [_bloqueo("m", "Montero: bloquean la Ruta 4 por pozos")]
    abc = [
        _abc(
            1,
            "Ruta 4 · tramo LIMTE ORURO – CONFITAL (COCHABAMBA) · km 6.6 del tramo "
            "(sentido sin confirmar)",
            desde="2026-01-06T04:00:00+00:00",
        ),
        _abc(2, "Ruta 1 · tramo RIO SECO – DESAGUADERO (LA PAZ) · km 33.8 del tramo"),
        _abc(3, "Ruta 4 · tramo CRISTAL MAYU – VILLA TUNARI (COCHABAMBA) · km 5.1 del tramo"),
        _abc(4, "Ruta 5 · tramo POTOSI – VIÑA PAMPA (POTOSI) · km 77.2 del tramo"),
        _abc(5, None, desde=None),
    ]
    items = [
        *abc[:2],
        *pucarani,
        *tarabuco,
        *montero,
        abc[2],
        abc[3],
        *chiquina,
        *punata,
        *yotala,
        *uncia,
        abc[4],
    ]
    return _lista(
        items,
        observacion=[{"caso": {"titulo": "Pliego del CODERU"}, "motivo": "x"}],
        ayer=["respuesta a Sacaba"],
    )


def test_three_parts_in_order_then_week_yesterday_and_link():
    t = reporte_partes.texto(_real(), HOY)
    assert t.startswith("SIGC · miércoles 11 de noviembre")
    orden = [
        "RESUMEN",
        "CASOS",
        "BLOQUEOS",
        "Esta semana: Pliego del CODERU",
        "Ayer: respuesta a Sacaba",
        f"{settings.sigc_url}/hoy",
    ]
    posiciones = [t.index(x) for x in orden]
    assert posiciones == sorted(posiciones)


def test_no_authority_decisions_anywhere():
    lista = _real()
    for salida in (
        reporte_partes.texto(lista, HOY),
        reporte_partes.html(lista, HOY),
        reporte_partes.whatsapp(lista, HOY),
    ):
        for x in ("Esperan su decisión", "ESPERAN SU DECISIÓN", "Su decisión", "Decidir",
                  "Autorizar reunión", "Definir si se recibe"):  # fmt: skip
            assert x not in salida, x


def test_summary_is_the_sentence_the_worst_and_the_numbers():
    t = reporte_partes.texto(_real(), HOY)
    resumen = t[t.index("RESUMEN") : t.index("CASOS")]
    assert "Hoy hay 4 bloqueos." in resumen
    assert "Lo más grave ahora: Pucarani: bloquean la Ruta 2, desde el 03/11." in resumen
    assert "9 bloqueos activos (4 con caso, 5 sin caso)" in resumen
    assert "1 vencido" in resumen and "2 vencen en 48 h" in resumen


def test_cases_read_like_the_agenda_bands_in_order():
    t = reporte_partes.texto(_real(), HOY)
    casos = t[t.index("CASOS") : t.index("BLOQUEOS")]
    # a case escalated to Gabinete is a live alert, as on the panel: Ahora, not overdue
    assert "--- AHORA (2) ---" in casos and "--- YA VENCIÓ (1) ---" in casos
    assert "--- MAÑANA (1) ---" in casos
    assert casos.index("AHORA") < casos.index("Yotala") < casos.index("YA VENCIÓ")
    assert casos.index("YA VENCIÓ") < casos.index("MAÑANA")
    assert "Chiquiña: falta el técnico (venció hace 10 días)" in casos
    assert "Plazo: venció hace 10 días" in casos and "Punata: represa de Sarco" in casos
    # cases with an active measure are told under BLOQUEOS, not here
    assert "Pucarani" not in casos and "Tarabuco" not in casos and "Montero" not in casos
    assert "SIGC-2026" not in t and "Juan Pérez" not in t  # no case codes, no leader


def test_press_escalation_not_overdue_goes_under_ahora():
    # escalated to the top from a press note; its tope started yesterday, nothing is overdue
    prensa = _escalado("e", "Caranavi: nota de prensa sobre el puente",
                       cuando="2026-11-10T18:00:00-04:00")  # fmt: skip
    t = reporte_partes.texto(_lista([prensa]), HOY)
    casos = t[t.index("CASOS") : t.index("BLOQUEOS")]
    assert "--- AHORA (1) ---" in casos
    assert "Caranavi: nota de prensa sobre el puente (escalado a Jefatura de Gabinete)" in casos
    assert "YA VENCIÓ" not in casos
    assert "Casos: 1 (1 ahora)" in reporte_partes.whatsapp(_lista([prensa]), HOY)


def test_blocked_case_is_one_card_with_the_panel_labels_under_ahora():
    t = reporte_partes.texto(_real(), HOY)
    bloqueos = t[t.index("BLOQUEOS") : t.index("Esta semana")]
    assert "--- AHORA (3) ---" in bloqueos
    assert "Dónde: Tarabuco; también: Tarabuco" in bloqueos  # its second blockade point
    ficha = bloqueos[bloqueos.index("Pucarani: bloquean la Ruta 2") : bloqueos.index("Tarabuco")]
    for linea in (
        "(desde 08:00 del 03/11)",
        "Dónde: Pucarani",
        "Desde cuándo: 03/11/2026 08:00, hace 8 días 2 h",
        "Quién pide: Organización p",
        "Quién lo tiene: Riego · Titular p · int. 410 · sin respuesta",
        "Plazo: un punto que vence el 12/11",
        "Qué hacemos: lo que se hace en p.",
    ):
        assert linea in ficha, linea
    etiquetas = [ficha.index(x) for x in ("Dónde:", "Desde cuándo:", "Quién pide:",
                                            "Quién lo tiene:", "Plazo:")]  # fmt: skip
    assert etiquetas == sorted(etiquetas)  # the panel's order
    despues = t[t.index("CASOS (") :]
    assert despues.count("Pucarani: bloquean la Ruta 2") == 1  # a case appears only once


def test_announced_measure_goes_to_its_day_band():
    lista = _real()
    lista["items"].append(
        _fila("a", "medida_anunciada", "Achacachi: anuncian bloqueo", banda="luego",
              cuando="2026-11-12T09:00:00-04:00", plazo={"texto": "anunciado: en 23 h"})
    )  # fmt: skip
    t = reporte_partes.texto(lista, HOY)
    bloqueos = t[t.index("BLOQUEOS") : t.index("Esta semana")]
    assert bloqueos.index("--- AHORA") < bloqueos.index("--- MAÑANA (1) ---")
    assert (
        "Achacachi: anuncian bloqueo (anunciada: en 23 h)" in bloqueos
    )  # not «anunciada anunciado»
    assert "1 anunciada)" in bloqueos


def test_road_blockades_without_case_go_in_a_compact_list_by_department():
    t = reporte_partes.texto(_real(), HOY)
    bloqueos = t[t.index("BLOQUEOS") : t.index("Esta semana")]
    assert "Cortes de carretera sin caso abierto (5)" in bloqueos
    cocha = bloqueos[bloqueos.index("\n  Cochabamba") :]
    assert (
        "• Ruta 4 · Limte Oruro – Confital, km 6.6 (sentido sin confirmar), desde el 06/01" in cocha
    )
    assert "• Ruta 4 · Cristal Mayu – Villa Tunari, km 5.1, desde el 22/06" in cocha
    assert "Potosí" in bloqueos and "La Paz" in bloqueos
    assert "Lugar sin registrar" in bloqueos and "• Sin fecha de inicio" in bloqueos


def test_missing_on_our_side_in_red_and_the_recommendation_is_informative():
    lista = _real()
    for it in lista["items"]:
        if (it.get("caso") or {}).get("id") == "c":
            it["que_piden"] = {"puntos": ["técnico", "canal"], "respondidos": 0, "total": 2}
            it["textos"]["recomienda"] = "pedir la fecha de la visita del técnico"
    h = reporte_partes.html(lista, HOY)
    assert '<b style="color:#9d1a3b">(0 de 2 respondidos)</b>' in h
    assert '<b style="color:#9d1a3b">sin respuesta</b>' in h
    assert "<b>Se recomienda:</b>" in h and "pedir la fecha de la visita del técnico." in h
    t = reporte_partes.texto(lista, HOY)
    assert "Se recomienda (IA): pedir la fecha de la visita del técnico." in t


def test_empty_day_still_reads_well():
    vacio = {
        "frase": "Hoy no hay bloqueos activos. Nada vence ni estalla en las próximas 48 horas.",
        "items": [],
        "observacion": [],
        "ayer": [],
    }
    t = reporte_partes.texto(vacio, HOY)
    assert "Nada vence ni estalla" in t
    assert "Sin casos urgentes." in t and "Sin bloqueos activos." in t


def test_whatsapp_is_the_summary_with_counts_per_band():
    w = reporte_partes.whatsapp(_real(), HOY)
    for x in (
        "Hoy hay 4 bloqueos",
        "Casos: 4 (2 ahora, 1 ya venció, 1 mañana)",
        "Bloqueos: 9 activos (4 con caso, 5 sin caso)",
        f"{settings.sigc_url}/hoy",
    ):
        assert x in w, x
    assert len(w) < 1500 and "Uncía" not in w


def test_html_uses_the_panel_colours_in_tables_and_escapes_text():
    lista = _real()
    lista["items"][2]["textos"]["que_hacemos"] = "<script>x</script>"
    h = reporte_partes.html(lista, HOY)
    for x in ("RESUMEN", "CASOS", "BLOQUEOS", 'bgcolor="#d4202d"', 'bgcolor="#a86100"',
              'bgcolor="#f9e1e4"', "<table", "Limte Oruro"):  # fmt: skip
        assert x in h, x
    assert "<script>" not in h and "&lt;script&gt;" in h
    assert "SIGC-2026" not in h and "Juan Pérez" not in h
    assert "display:flex" not in h and "display:grid" not in h


async def test_format_html_mails_multipart_text_and_html(institucion, make_user, monkeypatch):
    monkeypatch.setattr(settings, "smtp_host", "smtp.sigc.test")
    monkeypatch.setattr(settings, "reporte_urgente_formato", "html")
    SmtpFalso.enviados = []
    u = await make_user(Rol.autoridad)
    async with SessionLocal() as session:
        await reporte_urgente.generar(session)
        await enviar_pendientes(session, smtp=SmtpFalso)
    (msg,) = [m for m in SmtpFalso.enviados if m["To"] == u.email]
    assert msg.is_multipart()
    plano = msg.get_body(("plain",)).get_content()
    html = msg.get_body(("html",)).get_content()
    assert plano.startswith("SIGC · ") and "RESUMEN" in plano
    assert "<html" in html and "RESUMEN" in html


async def test_format_texto_stores_the_three_parts_without_html(
    institucion, make_user, monkeypatch
):
    monkeypatch.setattr(settings, "reporte_urgente_formato", "texto")
    u = await make_user(Rol.autoridad)
    async with SessionLocal() as session:
        await reporte_urgente.generar(session)
        alertas = await session.scalars(
            select(Alerta).where(Alerta.tipo == TipoAlerta.reporte_urgente)
        )
        (d,) = [
            a.destinatarios[0] for a in alertas if a.destinatarios[0]["usuario_id"] == str(u.id)
        ]
    assert "RESUMEN" in d["texto"] and "html" not in d


async def test_format_texto_posts_the_short_whatsapp(institucion, monkeypatch):
    from tests.test_reporte_urgente import _sin_aviso_previo  # noqa: PLC0415

    await _sin_aviso_previo()
    enviados = []

    async def falso(session, texto_, claves=None, whatsapp=None):
        enviados.append(texto_)
        return "enviado"

    async def una(session):
        return [institucion.id]

    monkeypatch.setattr(settings, "reporte_urgente_formato", "texto")

    async def _hay(*a, **k):
        return True

    monkeypatch.setattr(reporte_grupo, "hay_grupo", _hay)
    monkeypatch.setattr(reporte_grupo, "enviar_estado", falso)
    monkeypatch.setattr(reporte_urgente.whatsapp, "configurado", lambda: True)
    monkeypatch.setattr(reporte_urgente, "_instituciones_con_autoridad", una)
    async with SessionLocal() as session:
        assert await reporte_urgente.enviar_whatsapp(session) is True
    assert "Casos: " in enviados[0] and "Bloqueos: " in enviados[0]


def test_default_format_is_the_html_mail():
    assert settings.reporte_urgente_formato == "html"


# ---- B4-24: singular/plural, WhatsApp closing line, capped "Qué piden" ----------------------


def _un_bloqueo_y_una_anunciada():
    return _lista(
        [
            _bloqueo("p", "Pucarani: bloquean la Ruta 2"),
            _fila("a", "medida_anunciada", "Achacachi: anuncian bloqueo", banda="luego",
                  cuando="2026-11-12T09:00:00-04:00", plazo={"texto": "anunciado: en 23 h"}),
        ]
    )  # fmt: skip


def test_singular_counts_in_title_numbers_and_whatsapp():
    lista = _un_bloqueo_y_una_anunciada()
    t = reporte_partes.texto(lista, HOY)
    assert "BLOQUEOS (1 activo, 1 anunciada)" in t
    assert "1 bloqueo activo (1 con caso, 0 sin caso)" in t
    w = reporte_partes.whatsapp(lista, HOY)
    assert "Bloqueos: 1 activo (1 con caso, 0 sin caso), 1 anunciada" in w
    assert "1 activos" not in t + w and "1 anunciadas" not in t + w
    assert "BLOQUEOS (1 activo, 1 anunciada)" in reporte_partes.html(lista, HOY)


def test_whatsapp_mentions_the_email_only_when_it_exists(monkeypatch):
    monkeypatch.setattr(settings, "smtp_host", "smtp.sigc.test")
    assert "Reporte completo en el correo" in reporte_partes.whatsapp(_real(), HOY)
    monkeypatch.setattr(settings, "smtp_host", None)
    w = reporte_partes.whatsapp(_real(), HOY)
    assert "en el correo" not in w and f"{settings.sigc_url}/hoy" in w


def test_que_piden_is_capped_to_three_points_cut_at_a_word():
    largo = "Exigen la construcción de un sistema de agua potable " * 5
    puntos = ["Uno", "Dos", largo, "Cuatro", "Cinco"]
    it = _bloqueo(
        "p", "Pucarani: corte", que_piden={"puntos": puntos, "respondidos": 1, "total": 5}
    )
    it["textos"]["que_piden"] = "; ".join(puntos)
    t = reporte_partes.texto(_lista([it]), HOY)
    linea = next(x for x in t.splitlines() if x.strip().startswith("Qué piden:"))
    assert "Cuatro" not in linea and "Cinco" not in linea
    assert "y 2 más" in linea and "(1 de 5 respondidos)" in linea
    assert len(linea) < 3 * 145 + 80 and "…" in linea
    assert "…" in linea and not linea.split("…")[0].endswith("pot")  # cut at a word


def test_item_about_one_point_or_promise_shows_it_first():
    it = _fila("c", "punto_vencido", "Chiquiña: pliego", banda="vencido",
               que_piden={"puntos": ["Agua", "Canal", "Técnico"], "respondidos": 0, "total": 3},
               objeto={"tipo": "demanda", "numero": 2, "texto": "Canal"})  # fmt: skip
    t = reporte_partes.texto(_lista([it]), HOY)
    assert t.index("Punto 2: Canal") < t.index("Qué piden:")
    assert "Qué piden: Agua; Técnico" in t
    prom = _fila("d", "compromiso_vencido", "Colquiri: acta", banda="vencido",
                 objeto={"tipo": "compromiso", "numero": None,
                         "texto": "Entregar el informe"})  # fmt: skip
    assert "Promesa: Entregar el informe" in reporte_partes.texto(_lista([prom]), HOY)


# ---- B4-16: the report says "puntos y promesas", not "promesas" for everything --------------


def test_phrase_is_the_one_hoy_shows():
    """urgencias.frase already names points and promises apart: the report does not rewrite it."""
    frase = "Hoy hay un bloqueo. Además: siete puntos y cuatro promesas vencidos."
    lista = _lista([_fila("p", "punto_vencido", "C", banda="vencido")]) | {"frase": frase}
    assert frase in reporte_partes.texto(lista, HOY)
    assert frase in reporte_partes.whatsapp(lista, HOY) and frase in reporte_partes.html(lista, HOY)


def test_week_announced_measures_outside_the_agenda_are_in_the_report():
    """B4-04: the phrase counts the week's announced measures, so the report lists them too."""
    semana = _fila("s", "medida_anunciada", "Yapacaní: marcha", banda="luego",
                   plazo={"texto": "anunciado: en 5 días"})  # fmt: skip
    lista = _lista([_fila("a", "bloqueo_activo", "Sacaba: bloqueo")]) | {
        "anunciados_semana": [semana]
    }
    t = reporte_partes.texto(lista, HOY)
    assert "BLOQUEOS (1 activo, 1 anunciada)" in t and "Yapacaní: marcha" in t
    assert "1 anunciada" in reporte_partes.whatsapp(lista, HOY)
    assert "Yapacaní: marcha" in reporte_partes.html(lista, HOY)


# ---- B4-23: what the AI wrote and nobody reviewed carries a mark -----------------------------

LEYENDA = "IA: texto escrito por el sistema; nadie lo revisó todavía."


def _con_ia(**extra):
    it = _fila("c", "punto_vencido", "Chiquiña: falta el técnico", banda="vencido", **extra)
    it["textos"] |= {"ia": True, "recomienda": "pedir la fecha de la visita"}
    return it


def test_ai_texts_are_marked_in_text_html_and_whatsapp_with_one_legend():
    lista = _lista([_con_ia()])
    t = reporte_partes.texto(lista, HOY)
    assert "Chiquiña: falta el técnico (IA)" in t
    assert "Qué piden (IA): lo que pide c" in t
    assert "Qué hacemos (IA): lo que se hace en c." in t
    assert "Se recomienda (IA): pedir la fecha de la visita." in t
    assert t.count(LEYENDA) == 1 and t.index("Ver más:") > t.index(LEYENDA)
    h = reporte_partes.html(lista, HOY)
    assert h.count("#8a6400") >= 4 and LEYENDA in h
    assert LEYENDA in reporte_partes.whatsapp(lista, HOY)


def test_nothing_is_marked_when_the_words_are_the_cases_own():
    lista = _lista([_fila("c", "punto_vencido", "Chiquiña: pliego", banda="vencido")])
    for salida in (reporte_partes.texto(lista, HOY), reporte_partes.html(lista, HOY),
                   reporte_partes.whatsapp(lista, HOY)):  # fmt: skip
        assert "(IA)" not in salida and "nadie lo revisó" not in salida


def test_a_press_measure_made_by_ai_is_marked_and_a_recommendation_always_is():
    it = _bloqueo("m", "Montero: bloquean la Ruta 4", ia=True, origen="ia", calidad="original")
    t = reporte_partes.texto(_lista([it]), HOY)
    assert "Montero: bloquean la Ruta 4 (IA)" in t and LEYENDA in t
    it2 = _bloqueo("n", "Punata: corte")
    it2["textos"]["recomienda"] = "llamar al dirigente"
    t2 = reporte_partes.texto(_lista([it2]), HOY)
    assert "Se recomienda (IA): llamar al dirigente." in t2 and "Punata: corte (IA)" not in t2


def test_announced_measure_has_no_since_when_and_passed_date_keeps_the_question():
    """B4-13: an announced measure has not started; the header says «anunciada» once."""
    pasada = _fila("p", "medida_anunciada", "Cobija: paro", banda="ahora",
                   cuando="2026-11-10T08:00:00-04:00", desde="2026-11-10T08:00:00-04:00",
                   plazo={"texto": "anunciado (10/11): ¿empezó?"})  # fmt: skip
    t = reporte_partes.texto(_lista([pasada]), HOY)
    assert "Cobija: paro (anunciada (10/11): ¿empezó?)" in t
    assert "Desde cuándo" not in t and "anunciada anunciado" not in t


def test_band_counts_agree_in_number():
    """B4-24: «Casos: 2 (2 ya venció)»."""
    items = [_fila(f"v{i}", "punto_vencido", f"C{i}", banda="vencido") for i in range(2)]
    assert "Casos: 2 (2 ya vencieron)" in reporte_partes.whatsapp(_lista(items), HOY)
    assert "Casos: 1 (1 ya venció)" in reporte_partes.whatsapp(_lista(items[:1]), HOY)


# ---- review round (12/11): a press blockade without a case also carries the mark ------------


def _sin_caso(ia: bool, lugar="Ruta 1, km 40") -> dict:
    return {
        "id": f"bloqueo_activo:{lugar}", "tipo": "bloqueo_activo", "severidad": "rojo",
        "cuando": "2026-11-11T08:00:00-04:00", "caso": None, "banda": "ahora",
        "donde": {"texto": lugar, "municipio": None, "departamento": "La Paz"},
        "desde": "2026-11-11T08:00:00-04:00", "origen": "ia" if ia else "manual",
        "calidad": "original", "ia": ia, "textos": None, "plazo": None,
    }  # fmt: skip


def test_press_ai_blockade_without_case_is_marked_in_the_report():
    """Rule 6 (B4-31): Hoy marks it; the e-mail, the PDF and WhatsApp said nothing."""
    lista = _lista([_sin_caso(True), _sin_caso(False, "Ruta 9, km 12")])
    t = reporte_partes.texto(lista, HOY)
    assert "• Ruta 1, km 40 (IA), desde el 11/11" in t and "• Ruta 9, km 12, desde" in t
    assert reporte_partes.LEYENDA_IA in t
    h = reporte_partes.html(lista, HOY)
    assert h.count(">IA<") == 1 and reporte_partes.LEYENDA_IA in h
    w = reporte_partes.whatsapp(lista, HOY)
    assert "1 detectado por IA en prensa, sin validar" in w and reporte_partes.LEYENDA_IA in w
    limpio = reporte_partes.texto(_lista([_sin_caso(False)]), HOY)
    assert "(IA)" not in limpio and reporte_partes.LEYENDA_IA not in limpio
