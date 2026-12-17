import uuid
from datetime import date, timedelta

from sqlalchemy import delete, select, update

from app.core.config import settings
from app.core.dates import hoy_la_paz
from app.core.db import SessionLocal
from app.models import Alerta, Auditoria, Entidad
from app.models.alerta import TipoAlerta
from app.models.base import Alcance, Origen, Rol
from app.services import reporte_grupo, reporte_urgente
from app.services.notificaciones import enviar_pendientes
from tests.conftest import SmtpFalso

HOY = date(2026, 11, 9)


def _item(caso_id, titulo, **extra):
    base = {
        "id": f"bloqueo_activo:{caso_id}",
        "tipo": "bloqueo_activo",
        "caso": {"id": caso_id, "codigo": f"C-{caso_id}", "titulo": titulo},
        "donde": {"texto": "Llallagua"},
        "desde": "2026-11-08T08:00:00-04:00",
        "quien_pide": {"organizacion": "Federación de Llallagua", "dirigente": "Juan Pérez"},
        "plazo": None,
        "que_hacemos": None,
        "textos": {
            "titulo": titulo,
            "que_piden": "control de la contaminación minera",
            "que_hacemos": "¿Autoriza reunión hoy?",
        },
        "quien_lo_tiene": {
            "titular": "Lorgio López",
            "cargo": "Director",
            "unidad": "Medio Ambiente",
            "celular": "70000000",
            "interno": None,
        },  # fmt: skip
    }
    return base | extra


def _lista(items, observacion=(), ayer=()):
    return {
        "hasta": "x",
        "frase": "Hoy hay un bloqueo en Llallagua.",
        "items": list(items), "observacion": list(observacion), "ayer": list(ayer),
    }  # fmt: skip


def test_report_text_follows_minister_format():
    lista = _lista(
        [_item("a", "Llallagua corta la carretera a Oruro"), _item("b", "Montero: botadero")],
        observacion=[{"caso": {"titulo": "Colquiri (mineros)"}, "motivo": "x"}],
        ayer=["respuesta a Sacaba", "acta en Warnes"],
    )
    t = reporte_urgente.texto(lista, HOY)
    assert t.startswith("SIGC · lunes 9 de noviembre")
    for clave in ("Hoy hay un bloqueo", "1. ", "2. ", "Lo lleva Lorgio López", "cel. 70000000",
                  "Esta semana: Colquiri (mineros)", "Ayer: respuesta a Sacaba",
                  "/hoy"):  # fmt: skip
        assert clave in t
    assert "C-a" not in t and "Juan Pérez" not in t  # no case codes, no dirigente


def test_phone_only_from_the_ministry_cargo():
    it = _item("a", "X", quien_lo_tiene={"titular": "Ana", "unidad": "Residuos", "celular": None,
                                         "interno": None})  # fmt: skip
    t = reporte_urgente.texto(_lista([it]), HOY)
    assert "Lo lleva Ana, Residuos." in t and "cel." not in t and "int." not in t


def test_report_groups_rows_by_case():
    lista = _lista(
        [
            _item("a", "Llallagua corta la carretera"),
            _item("b", "Montero: botadero", tipo="escalado_en_gabinete"),
            _item(
                "a",
                "Llallagua corta la carretera",
                tipo="compromiso_vencido",
                plazo={"fecha": "2026-11-05", "texto": "venció hace 4 días"},
            ),  # fmt: skip
        ]
    )
    t = reporte_urgente.texto(lista, HOY)
    assert "3. " not in t and "2. Montero" in t
    assert "También: una promesa sin cumplir que venció el 05/11." in t
    corto = reporte_urgente.texto_corto(lista, HOY)
    assert len(corto.splitlines()) == 4  # frase, two cases, link


def test_evening_start_uses_la_paz_date_and_municipality_is_preferred():
    it = _item("a", "Corte", desde="2026-11-09T01:30:00+00:00",  # 21:30 of the 8th in La Paz
               donde={"texto": "Ruta 4 (km 12)", "municipio": "Llallagua"})  # fmt: skip
    t = reporte_urgente.texto(_lista([it]), HOY)
    assert "Corte (Llallagua), desde el 08/11." in t and "km 12" not in t
    it["donde"] = {"texto": "Ruta 4 (km 12)"}
    assert "Corte (Ruta 4), desde" in reporte_urgente.texto(_lista([it]), HOY)


def test_fallback_demands_are_capped_and_what_comes_next_is_added():
    puntos = ["Agua potable", "Dos pozos", "Control minero"]
    it = _item("a", "Corte", que_piden={"puntos": puntos})
    it["textos"] = {"titulo": "Corte", "que_piden": "; ".join(puntos), "que_hacemos": None,
                    "que_viene": "Si no hay respuesta el jueves, será indefinido"}  # fmt: skip
    t = reporte_urgente.texto(_lista([it]), HOY)
    assert "pide: Agua potable y 2 puntos más." in t and "Dos pozos" not in t
    assert "Si no hay respuesta el jueves, será indefinido." in t


def test_week_and_yesterday_lines_are_deduplicated():
    obs = [{"caso": {"titulo": "Colquiri"}, "motivo": "a"}] * 2
    t = reporte_urgente.texto(_lista([], obs, ["acta en Warnes", "acta en Warnes"]), HOY)
    assert "Esta semana: Colquiri." in t and "sin fecha" not in t and "Ayer: acta en Warnes." in t


async def test_empty_report_still_sent(institucion, make_user):
    u = await make_user(Rol.autoridad)
    async with SessionLocal() as session:
        await reporte_urgente.generar(session)
        alertas = await session.scalars(
            select(Alerta).where(Alerta.tipo == TipoAlerta.reporte_urgente)
        )
        mio = [a for a in alertas if a.destinatarios[0]["usuario_id"] == str(u.id)]
    assert len(mio) == 1
    assert "Nada vence ni estalla en las próximas 48 horas" in mio[0].destinatarios[0]["texto"]


async def test_one_alert_per_authority_per_day(institucion, make_user):
    u1, u2 = await make_user(Rol.autoridad), await make_user(Rol.autoridad)
    ids = {str(u1.id), str(u2.id)}
    for _ in range(2):
        async with SessionLocal() as session:
            await reporte_urgente.generar(session)
    async with SessionLocal() as session:
        alertas = await session.scalars(
            select(Alerta).where(Alerta.tipo == TipoAlerta.reporte_urgente)
        )
        assert sorted(a.destinatarios[0]["usuario_id"] for a in alertas if
                      a.destinatarios[0]["usuario_id"] in ids) == sorted(ids)  # fmt: skip


async def test_analysts_get_the_report_mail_too(institucion, make_user):
    # Álvaro, 18/11/2026: the daily report also reaches every analyst, by mail and group
    a, c = await make_user(Rol.analista), await make_user(Rol.consulta)
    async with SessionLocal() as session:
        await reporte_urgente.generar(session)
        alertas = await session.scalars(
            select(Alerta).where(Alerta.tipo == TipoAlerta.reporte_urgente)
        )
        ids = {al.destinatarios[0]["usuario_id"] for al in alertas}
    assert str(a.id) in ids and str(c.id) not in ids


async def test_whatsapp_only_with_single_institution(institucion, monkeypatch):
    await _sin_aviso_previo()
    enviados = []

    async def falso(session, texto_, claves=None, whatsapp=None):
        enviados.append(texto_)
        return "enviado"

    async def una(session):  # other tests leave authorities elsewhere: fix the count
        return [institucion.id]

    async def dos(session):
        return [institucion.id, institucion.id.__class__(int=1)]

    async def _hay(*a, **k):
        return True

    monkeypatch.setattr(reporte_grupo, "hay_grupo", _hay)
    monkeypatch.setattr(reporte_grupo, "enviar_estado", falso)
    monkeypatch.setattr(reporte_urgente.whatsapp, "configurado", lambda: True)
    monkeypatch.setattr(reporte_urgente, "_instituciones_con_autoridad", dos)
    async with SessionLocal() as session:
        assert await reporte_urgente.enviar_whatsapp(session) is False
    assert enviados == []
    monkeypatch.setattr(reporte_urgente, "_instituciones_con_autoridad", una)
    async with SessionLocal() as session:
        assert await reporte_urgente.enviar_whatsapp(session) is True
    assert len(enviados) == 1 and "/hoy" in enviados[0]


async def test_email_subject_and_body(institucion, make_user, monkeypatch):
    monkeypatch.setattr(settings, "smtp_host", "smtp.sigc.test")
    SmtpFalso.enviados = []
    u = await make_user(Rol.autoridad)
    async with SessionLocal() as session:
        await reporte_urgente.generar(session)
        await enviar_pendientes(session, smtp=SmtpFalso)
    mios = [m for m in SmtpFalso.enviados if m["To"] == u.email]
    assert len(mios) == 1
    assert (
        mios[0]["Subject"] == f"[SIGC] Reporte diario del {hoy_la_paz():%d/%m}: lo urgente de hoy"
    )
    cuerpo = mios[0].get_body(("plain",)).get_content()
    assert cuerpo.startswith("SIGC · ") and f"{settings.sigc_url}/hoy" in cuerpo


async def test_stale_report_is_closed_without_mailing(institucion, make_user, monkeypatch):
    monkeypatch.setattr(settings, "smtp_host", "smtp.sigc.test")
    SmtpFalso.enviados = []
    u = await make_user(Rol.autoridad)
    async with SessionLocal() as session:
        await reporte_urgente.generar(session)
        alertas = await session.scalars(
            select(Alerta).where(Alerta.tipo == TipoAlerta.reporte_urgente)
        )
        mia = next(a for a in alertas if a.destinatarios[0]["usuario_id"] == str(u.id))
        viejo = mia.created_at - timedelta(days=2)
        await session.execute(update(Alerta).where(Alerta.id == mia.id).values(created_at=viejo))
        await session.commit()
        await enviar_pendientes(session, smtp=SmtpFalso)
        assert (await session.get(Alerta, mia.id)).enviada_at is not None
    assert [m for m in SmtpFalso.enviados if m["To"] == u.email] == []


async def test_group_post_happens_once_per_day(institucion, make_user, monkeypatch):
    await _sin_aviso_previo()
    enviados = []

    async def falso(session, texto_, claves=None, whatsapp=None):
        enviados.append(texto_)
        return "enviado"

    async def una(session):
        return [institucion.id]

    await make_user(Rol.autoridad)

    async def _hay(*a, **k):
        return True

    monkeypatch.setattr(reporte_grupo, "hay_grupo", _hay)
    monkeypatch.setattr(reporte_grupo, "enviar_estado", falso)
    monkeypatch.setattr(reporte_urgente.whatsapp, "configurado", lambda: True)
    monkeypatch.setattr(reporte_urgente, "_instituciones_con_autoridad", una)
    for _ in range(2):
        async with SessionLocal() as session:
            await reporte_urgente.correr(session)
    assert len(enviados) == 1


async def test_a_failing_institution_does_not_cost_the_others_their_report(
    institucion, make_user, monkeypatch
):
    async with SessionLocal() as s:
        otra = Entidad(nombre=f"Otra {uuid.uuid4().hex[:6]}", nivel=Alcance.nacional,
                       origen=Origen.manual)  # fmt: skip
        s.add(otra)
        await s.commit()
    u1 = await make_user(Rol.autoridad)
    u2 = await make_user(Rol.autoridad, institucion_id=otra.id)
    real = reporte_urgente._lista

    async def lista(session, inst):
        if inst == institucion.id:
            raise RuntimeError("boom")
        return await real(session, inst)

    monkeypatch.setattr(reporte_urgente, "_lista", lista)
    async with SessionLocal() as s:
        await reporte_urgente.generar(s)
    async with SessionLocal() as s:
        alertas = await s.scalars(select(Alerta).where(Alerta.tipo == TipoAlerta.reporte_urgente))
        ids = [a.destinatarios[0]["usuario_id"] for a in alertas]
    assert str(u2.id) in ids and str(u1.id) not in ids


async def _sin_aviso_previo():
    async with SessionLocal() as s:  # earlier tests leave today's post marker in the shared DB
        await s.execute(delete(Auditoria).where(Auditoria.accion.like("reporte_w%")))
        await s.commit()


async def test_whatsapp_not_repeated_the_same_day(institucion, monkeypatch):
    await _sin_aviso_previo()
    enviados = []

    async def falso(session, texto_, claves=None, whatsapp=None):
        enviados.append(texto_)
        return "enviado"

    async def una(session):
        return [institucion.id]

    monkeypatch.setattr(reporte_grupo, "enviar_estado", falso)
    monkeypatch.setattr(reporte_urgente.whatsapp, "configurado", lambda: True)
    monkeypatch.setattr(reporte_urgente, "_instituciones_con_autoridad", una)
    for esperado in (True, False):
        async with SessionLocal() as session:
            assert await reporte_urgente.enviar_whatsapp(session) is esperado
    assert len(enviados) == 1


def test_escalated_row_label_names_gabinete():
    assert reporte_urgente._otra_fila({"tipo": "escalado_en_gabinete"}) == (
        "un caso escalado a Jefatura de Gabinete"
    )


async def _con_pdf(monkeypatch, tmp_path, capturado):
    from app.services import reporte_pdf, urgencias

    def falso(html_):
        capturado.append(html_)
        return b"%PDF-1.7 prueba"

    async def lista_con_contacto(session, user, ahora_):
        return _lista(
            [
                _item(
                    "a",
                    "Llallagua corta la carretera",
                    banda="ahora",
                    textos={
                        "titulo": "Llallagua corta la carretera",
                        "que_piden": "agua; llamar al 71234567 o a dirigente@correo.bo",
                        "que_hacemos": "x",
                    },
                )
            ]
        )

    monkeypatch.setattr(settings, "reporte_urgente_pdf", True)
    monkeypatch.setattr(settings, "documentos_dir", str(tmp_path))
    monkeypatch.setattr(reporte_pdf, "a_pdf", falso)
    monkeypatch.setattr(urgencias, "armar", lista_con_contacto)


async def test_pdf_attached_to_the_report_mail(institucion, make_user, monkeypatch, tmp_path):
    capturado: list[str] = []
    await _con_pdf(monkeypatch, tmp_path, capturado)
    monkeypatch.setattr(settings, "smtp_host", "smtp.sigc.test")
    SmtpFalso.enviados = []
    u = await make_user(Rol.autoridad)
    async with SessionLocal() as session:
        await reporte_urgente.generar(session)
        await enviar_pendientes(session, smtp=SmtpFalso)
    msg = next(m for m in SmtpFalso.enviados if m["To"] == u.email)
    adjuntos = list(msg.iter_attachments())
    assert [a.get_content_type() for a in adjuntos] == ["application/pdf"]
    assert adjuntos[0].get_filename() == f"Reporte-SIGC-{hoy_la_paz():%Y-%m-%d}.pdf"
    assert adjuntos[0].get_content() == b"%PDF-1.7 prueba"
    assert msg.get_body(("html",)) is not None  # the html body still goes as today
    # rule 3 (B2-01): the attachment is built from the same contact-free list as the mail
    assert (
        capturado and "71234567" not in capturado[0] and "dirigente@correo.bo" not in capturado[0]
    )
    assert "Llallagua corta la carretera" in capturado[0]


async def test_no_pdf_when_the_switch_is_off(institucion, make_user, monkeypatch, tmp_path):
    capturado: list[str] = []
    await _con_pdf(monkeypatch, tmp_path, capturado)
    monkeypatch.setattr(settings, "reporte_urgente_pdf", False)
    u = await make_user(Rol.autoridad)
    async with SessionLocal() as session:
        await reporte_urgente.generar(session)
        alertas = (
            await session.scalars(select(Alerta).where(Alerta.tipo == TipoAlerta.reporte_urgente))
        ).all()
    d = next(a.destinatarios[0] for a in alertas if a.destinatarios[0]["usuario_id"] == str(u.id))
    assert "pdf" not in d and capturado == []


async def test_a_failing_pdf_still_sends_the_mail(
    institucion, make_user, monkeypatch, tmp_path, caplog
):
    from app.services import reporte_pdf

    await _con_pdf(monkeypatch, tmp_path, [])

    def roto(html_):
        raise RuntimeError("sin fuentes")

    monkeypatch.setattr(reporte_pdf, "a_pdf", roto)
    u = await make_user(Rol.autoridad)
    async with SessionLocal() as session:
        await reporte_urgente.generar(session)
        alertas = (
            await session.scalars(select(Alerta).where(Alerta.tipo == TipoAlerta.reporte_urgente))
        ).all()
    d = next(a.destinatarios[0] for a in alertas if a.destinatarios[0]["usuario_id"] == str(u.id))
    assert "html" in d and "pdf" not in d
    assert any(r.levelname == "ERROR" and "quedó sin PDF" in r.getMessage() for r in caplog.records)


def test_old_format_never_says_decide_and_says_which_texts_are_ai():
    """B4-23/B4-27: the fallback format also marks the AI texts, and nobody «decides» from Hoy."""
    it = _item("a", "Bloqueo en Llallagua")
    t = reporte_urgente.texto(_lista([it]), HOY)
    assert "Decidir" not in t and f"Ver más: {reporte_urgente._enlace()}" in t
    assert "nadie lo revisó" not in t  # the case's own words: nothing to mark
    it["textos"]["ia"] = True
    t = reporte_urgente.texto(_lista([it]), HOY)
    assert "Bloqueo en Llallagua (IA)" in t
    assert "IA: texto escrito por el sistema; nadie lo revisó todavía." in t


def test_old_format_marks_ai_in_the_group_post_and_press_blockades():
    """Review round: the fallback's WhatsApp text printed AI titles bare, and neither text
    marked a blockade the AI took from the press."""
    con_ia = _item("a", "Bloqueo en Llallagua")
    con_ia["textos"]["ia"] = True
    de_prensa = _item("b", "Corte en Sacaba") | {"ia": True}
    w = reporte_urgente.texto_corto(_lista([con_ia, de_prensa]), HOY)
    assert "1. Bloqueo en Llallagua (IA)" in w and "2. Corte en Sacaba (IA)" in w
    assert "IA: texto escrito por el sistema; nadie lo revisó todavía." in w
    t = reporte_urgente.texto(_lista([de_prensa]), HOY)
    assert "Corte en Sacaba (IA)" in t and "nadie lo revisó" in t
    limpio = reporte_urgente.texto_corto(_lista([_item("c", "Paro en Oruro")]), HOY)
    assert "(IA)" not in limpio and "nadie lo revisó" not in limpio


# --- format `parte` (docs/superpowers/specs/2026-11-17-reporte-parte-situacion-design.md) ---


def _parte_vacio():
    from app.services import reporte_parte

    return reporte_parte.armar([], {}, [])


def test_formato_html_no_cambia(monkeypatch):
    from app.services import reporte_partes

    monkeypatch.setattr(settings, "reporte_urgente_formato", "html")
    lista = _lista([_item("a", "Llallagua corta la carretera")])
    assert reporte_urgente._cuerpos(lista, HOY) == (
        reporte_partes.texto(lista, HOY),
        {"html": reporte_partes.html(lista, HOY)},
    )
    assert reporte_urgente._whatsapp(lista, HOY) == reporte_partes.whatsapp(lista, HOY)


def test_formato_texto_y_actual_no_cambian(monkeypatch):
    from app.services import reporte_partes

    lista = _lista([_item("a", "Llallagua corta la carretera")])
    monkeypatch.setattr(settings, "reporte_urgente_formato", "texto")
    assert reporte_urgente._cuerpos(lista, HOY) == (reporte_partes.texto(lista, HOY), {})
    monkeypatch.setattr(settings, "reporte_urgente_formato", "actual")
    assert reporte_urgente._cuerpos(lista, HOY) == (reporte_urgente.texto(lista, HOY), {})
    assert reporte_urgente._whatsapp(lista, HOY) == reporte_urgente.texto_corto(lista, HOY)


async def test_formato_parte_correo_lleva_parte_y_anexo(institucion, make_user, monkeypatch):
    from app.services import reporte_parte

    parte = _parte_vacio()

    async def cargar(*a, **k):
        return parte

    monkeypatch.setattr(settings, "reporte_urgente_formato", "parte")
    monkeypatch.setattr(reporte_parte, "cargar", cargar)
    u = await make_user(Rol.autoridad)
    async with SessionLocal() as session:
        await reporte_urgente.generar(session)
        alertas = (
            await session.scalars(select(Alerta).where(Alerta.tipo == TipoAlerta.reporte_urgente))
        ).all()
    d = next(a.destinatarios[0] for a in alertas if a.destinatarios[0]["usuario_id"] == str(u.id))
    assert d["texto"].startswith(reporte_parte.texto(parte, hoy_la_paz()))
    assert (
        "Anexo: resumen, casos y bloqueos completos" in d["texto"]
        and "Nada vence ni estalla" in d["texto"]
    )
    assert (
        parte["titular"] in d["html"]
        and "Anexo: resumen" in d["html"]
        and d["html"].count("<body") == 1
    )


async def test_falla_el_parte_el_reporte_sale_igual(institucion, make_user, monkeypatch, caplog):
    from app.services import reporte_parte

    async def roto(*a, **k):
        raise RuntimeError("sin base")

    monkeypatch.setattr(settings, "reporte_urgente_formato", "parte")
    monkeypatch.setattr(reporte_parte, "cargar", roto)
    u = await make_user(Rol.autoridad)
    async with SessionLocal() as session:
        await reporte_urgente.generar(session)
        alertas = (
            await session.scalars(select(Alerta).where(Alerta.tipo == TipoAlerta.reporte_urgente))
        ).all()
    d = next(a.destinatarios[0] for a in alertas if a.destinatarios[0]["usuario_id"] == str(u.id))
    assert "Anexo: resumen" not in d["texto"] and "html" in d  # the html format, as today
    assert any("sin parte" in r.getMessage() and "RuntimeError" in r.getMessage()
               for r in caplog.records)  # fmt: skip


async def test_whatsapp_parte_solo_con_una_institucion(institucion, monkeypatch):
    from app.services import reporte_parte

    await _sin_aviso_previo()
    parte = _parte_vacio()
    enviados, cargas = [], []

    async def falso(session, texto_, claves=None, whatsapp=None):
        enviados.append(texto_)
        return "enviado"

    async def cargar(*a, **k):
        cargas.append(1)
        return parte

    async def una(session):
        return [institucion.id]

    async def dos(session):
        return [institucion.id, institucion.id.__class__(int=1)]

    monkeypatch.setattr(settings, "reporte_urgente_formato", "parte")
    monkeypatch.setattr(reporte_parte, "cargar", cargar)
    monkeypatch.setattr(reporte_grupo, "enviar_estado", falso)
    monkeypatch.setattr(reporte_urgente.whatsapp, "configurado", lambda: True)
    monkeypatch.setattr(reporte_urgente, "_instituciones_con_autoridad", dos)
    async with SessionLocal() as session:
        assert await reporte_urgente.enviar_whatsapp(session) is False
    assert enviados == [] and cargas == []
    monkeypatch.setattr(reporte_urgente, "_instituciones_con_autoridad", una)
    async with SessionLocal() as session:
        assert await reporte_urgente.enviar_whatsapp(session) is True
    assert enviados == [reporte_parte.whatsapp(parte, hoy_la_paz())]


_TABLERO = {
    "cifras": {
        "bloqueos_activos": 7, "casos_crisis": 2, "compromisos_vencidos": 3,
        "casos_abiertos": 41, "plazos_hoy": 5, "notas_24h": 12,
    }
}  # fmt: skip


def test_tablero_mail_body_has_figures(monkeypatch):
    monkeypatch.setattr(settings, "reporte_urgente_formato", "tablero")
    cuerpo, extra = reporte_urgente._cuerpos(_lista([]), HOY, None, _TABLERO)
    assert "7 bloqueos activos" in cuerpo and "41 casos abiertos" in cuerpo
    assert reporte_urgente._enlace() in cuerpo and extra == {}


def test_tablero_whatsapp_short(monkeypatch):
    monkeypatch.setattr(settings, "reporte_urgente_formato", "tablero")
    t = reporte_urgente._whatsapp(_lista([]), HOY, None, _TABLERO)
    assert "7 bloqueos activos" in t and len(t.splitlines()) <= 9 and "PDF" not in t


def test_parte_unchanged(monkeypatch):
    from app.services import reporte_partes

    monkeypatch.setattr(settings, "reporte_urgente_formato", "parte")
    lista = _lista([_item("a", "Llallagua corta la carretera")])
    cuerpo, extra = reporte_urgente._cuerpos(lista, HOY, None, _TABLERO)
    assert cuerpo == reporte_partes.texto(lista, HOY)
    assert extra == {"html": reporte_partes.html(lista, HOY)}


def test_tablero_singular_y_plural(monkeypatch):
    t = {"cifras": {**_TABLERO["cifras"], "bloqueos_activos": 1, "plazos_hoy": 1}}
    c = reporte_urgente._texto_tablero(t, HOY)
    assert "1 bloqueo activo\n" in c and "1 plazo hoy" in c and "2 casos en crisis" in c


async def test_tablero_failure_falls_back_to_html(institucion, make_user, monkeypatch):
    from app.services import tablero_diario

    async def roto(*a, **k):
        raise RuntimeError("boom")

    monkeypatch.setattr(settings, "reporte_urgente_formato", "tablero")
    monkeypatch.setattr(tablero_diario, "armar", roto)
    u = await make_user(Rol.autoridad)
    async with SessionLocal() as session:
        await reporte_urgente.generar(session)
        alertas = (
            await session.scalars(select(Alerta).where(Alerta.tipo == TipoAlerta.reporte_urgente))
        ).all()
    d = next(a.destinatarios[0] for a in alertas if a.destinatarios[0]["usuario_id"] == str(u.id))
    assert d.get("html")


async def test_tablero_mail_and_pdf_share_one_board(institucion, make_user, monkeypatch, tmp_path):
    from app.services import reporte_pdf, tablero_diario

    llamadas = []
    htmls = []

    async def armar(*a, **k):
        llamadas.append(1)
        return _TABLERO

    def falso(html_):
        htmls.append(html_)
        return b"%PDF-x"

    monkeypatch.setattr(settings, "reporte_urgente_formato", "tablero")
    monkeypatch.setattr(settings, "reporte_urgente_pdf", True)
    monkeypatch.setattr(settings, "documentos_dir", str(tmp_path))
    monkeypatch.setattr(settings, "smtp_host", "smtp.sigc.test")
    monkeypatch.setattr(tablero_diario, "armar", armar)
    monkeypatch.setattr(reporte_pdf, "a_pdf", falso)
    monkeypatch.setattr(
        reporte_pdf, "tablero_diario_html", lambda t, h: f"N={t['cifras']['bloqueos_activos']}"
    )
    SmtpFalso.enviados = []
    u = await make_user(Rol.autoridad)
    async with SessionLocal() as session:
        await reporte_urgente.generar(session)
        await enviar_pendientes(session, smtp=SmtpFalso)
    assert len(llamadas) == 1 and htmls == ["N=7"]
    msg = next(m for m in SmtpFalso.enviados if m["To"] == u.email)
    assert "7 bloqueos activos" in msg.get_body(("plain",)).get_content()
    # the PDF rides along although the tablero mail has no html part
    assert [a.get_content_type() for a in msg.iter_attachments()] == ["application/pdf"]


async def test_tablero_attaches_board_pdf(institucion, make_user, monkeypatch, tmp_path):
    from app.services import reporte_pdf, tablero_diario

    async def armar(*a, **k):
        return _TABLERO

    async def generar_tablero(*a, **k):
        return b"%PDF-tablero"

    monkeypatch.setattr(settings, "reporte_urgente_formato", "tablero")
    monkeypatch.setattr(settings, "reporte_urgente_pdf", True)
    monkeypatch.setattr(settings, "documentos_dir", str(tmp_path))
    monkeypatch.setattr(tablero_diario, "armar", armar)
    monkeypatch.setattr(reporte_pdf, "generar_tablero", generar_tablero)
    u = await make_user(Rol.autoridad)
    async with SessionLocal() as session:
        await reporte_urgente.generar(session)
        alertas = (
            await session.scalars(select(Alerta).where(Alerta.tipo == TipoAlerta.reporte_urgente))
        ).all()
    d = next(a.destinatarios[0] for a in alertas if a.destinatarios[0]["usuario_id"] == str(u.id))
    assert "7 bloqueos activos" in d["texto"]
    assert (tmp_path / d["pdf"]).read_bytes() == b"%PDF-tablero"


async def test_tablero_text_does_not_promise_a_missing_pdf(
    institucion, make_user, monkeypatch, tmp_path
):
    from app.services import reporte_pdf, tablero_diario

    async def armar(*a, **k):
        return _TABLERO

    await _con_pdf(monkeypatch, tmp_path, [])
    monkeypatch.setattr(settings, "reporte_urgente_formato", "tablero")
    monkeypatch.setattr(tablero_diario, "armar", armar)

    def roto(html_):
        raise RuntimeError("sin fuentes")

    monkeypatch.setattr(reporte_pdf, "a_pdf", roto)
    u = await make_user(Rol.autoridad)
    async with SessionLocal() as session:
        await reporte_urgente.generar(session)
        alertas = (
            await session.scalars(select(Alerta).where(Alerta.tipo == TipoAlerta.reporte_urgente))
        ).all()
    d = next(a.destinatarios[0] for a in alertas if a.destinatarios[0]["usuario_id"] == str(u.id))
    assert "pdf" not in d and "PDF adjunto" not in d["texto"]
