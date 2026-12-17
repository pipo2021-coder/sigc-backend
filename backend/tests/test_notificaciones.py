import smtplib
import uuid

from sqlalchemy import select

from app.core.config import settings
from app.core.db import SessionLocal
from app.models import Alerta, Caso
from app.models.alerta import NivelAlerta, TipoAlerta
from app.services.notificaciones import enviar_pendientes
from tests.conftest import SmtpFalso
from tests.test_deadlines import _caso


class SmtpCaido(SmtpFalso):
    def send_message(self, msg):
        raise smtplib.SMTPServerDisconnected("sin conexión")


async def _alerta(institucion):
    async with SessionLocal() as session:
        vencida, _ = await _caso(session, institucion.id, None)
        alerta = Alerta(
            tipo=TipoAlerta.vencido,
            nivel=NivelAlerta.critica,
            objeto_tipo="demanda",
            objeto_id=vencida.id,
            destinatarios=[
                {"usuario_id": str(uuid.uuid4()), "email": "entidad@sigc.test", "nombre": "E"},
                {"usuario_id": str(uuid.uuid4()), "email": "analista@sigc.test", "nombre": "A"},
            ],
        )
        session.add(alerta)
        await session.commit()
        codigo = await session.scalar(select(Caso.codigo).where(Caso.id == vencida.caso_id))
        return alerta.id, codigo


async def test_each_recipient_gets_one_mail_with_the_case_and_it_is_marked_sent(
    institucion, monkeypatch
):
    monkeypatch.setattr(settings, "smtp_host", "smtp.sigc.test")
    SmtpFalso.enviados = []
    alerta_id, codigo = await _alerta(institucion)

    async with SessionLocal() as session:
        assert (await enviar_pendientes(session, smtp=SmtpFalso))["enviadas"] >= 1
        assert (await enviar_pendientes(session, smtp=SmtpFalso))["enviadas"] == 0
        enviada = (await session.get(Alerta, alerta_id)).enviada_at

    mios = [m for m in SmtpFalso.enviados if codigo in m["Subject"]]
    # One mail per person: nobody sees the other recipients' addresses.
    assert sorted(m["To"] for m in mios) == ["analista@sigc.test", "entidad@sigc.test"]
    cuerpo = mios[0].get_content()
    assert mios[0]["Subject"] == f"[SIGC] Demanda vencida: {codigo}"  # gender agrees
    assert "Vencida y pendiente" in cuerpo and "07/03/2026" in cuerpo  # HOY - 3 days
    assert enviada is not None


async def test_a_failed_send_stays_pending_for_the_next_run(institucion, monkeypatch):
    monkeypatch.setattr(settings, "smtp_host", "smtp.sigc.test")
    alerta_id, _ = await _alerta(institucion)
    async with SessionLocal() as session:
        await enviar_pendientes(session, smtp=SmtpCaido)
        assert (await session.get(Alerta, alerta_id)).enviada_at is None


async def test_without_smtp_configured_nothing_is_sent_or_marked(institucion, monkeypatch):
    monkeypatch.setattr(settings, "smtp_host", None)
    monkeypatch.setattr(settings, "evolution_api_url", None)
    SmtpFalso.enviados = []
    alerta_id, _ = await _alerta(institucion)
    async with SessionLocal() as session:
        assert await enviar_pendientes(session, smtp=SmtpFalso) == {"enviadas": 0}
        assert (await session.get(Alerta, alerta_id)).enviada_at is None
    assert SmtpFalso.enviados == []


class SmtpRechazaAnalista(SmtpFalso):
    """Refuses the second recipient's address, like a mailbox that does not exist."""

    def send_message(self, msg):
        if msg["To"] == "analista@sigc.test":
            raise smtplib.SMTPRecipientsRefused({"analista@sigc.test": (550, b"no existe")})
        super().send_message(msg)


async def test_a_refused_recipient_does_not_resend_to_the_others(institucion, monkeypatch):
    monkeypatch.setattr(settings, "smtp_host", "smtp.sigc.test")
    alerta_id, codigo = await _alerta(institucion)
    SmtpFalso.enviados = []
    async with SessionLocal() as session:
        await enviar_pendientes(session, smtp=SmtpRechazaAnalista)
        assert (await session.get(Alerta, alerta_id)).enviada_at is None  # someone is missing
        await enviar_pendientes(session, smtp=SmtpRechazaAnalista)  # still inside the wait (B6-01)
        alerta = await session.get(Alerta, alerta_id)  # the wait runs out
        alerta.destinatarios = [
            {k: v for k, v in d.items() if k != "no_antes"} for d in alerta.destinatarios
        ]
        await session.commit()
        await enviar_pendientes(session, smtp=SmtpFalso)  # the mailbox works again
        assert (await session.get(Alerta, alerta_id)).enviada_at is not None
    mios = sorted(m["To"] for m in SmtpFalso.enviados if codigo in m["Subject"])
    # The entity got it once despite three runs; the analyst once, when it finally worked.
    assert mios == ["analista@sigc.test", "entidad@sigc.test"]


async def test_riesgo_alto_is_mailed_with_readable_text(institucion, monkeypatch):
    from app.models.alerta import TipoAlerta as T
    from app.services import notificaciones

    assert T.riesgo_alto in notificaciones._CON_MENSAJE
    monkeypatch.setattr(settings, "smtp_host", "smtp.sigc.test")
    SmtpFalso.enviados = []
    async with SessionLocal() as session:
        d, _ = await _caso(session, institucion.id, None)
        caso = await session.get(Caso, d.caso_id)
        session.add(
            Alerta(
                tipo=T.riesgo_alto, nivel=NivelAlerta.critica, objeto_tipo="caso",
                objeto_id=caso.id,
                destinatarios=[{"usuario_id": str(uuid.uuid4()), "email": "r@sigc.test",
                                "nombre": "R"}],
            )
        )  # fmt: skip
        await session.commit()
        await enviar_pendientes(session, smtp=SmtpFalso)
    (m,) = [m for m in SmtpFalso.enviados if caso.codigo in m["Subject"]]
    # B3-25: nobody validated it: the system applied it (no "por" on the recipient).
    assert m["Subject"] == f"[SIGC] Riesgo Crítico aplicado por el sistema en el caso {caso.codigo}"
    assert "Riesgo Crítico aplicado por el sistema en el caso" in m.get_content()


def test_b3_25_riesgo_alto_text_says_who_set_it():
    from types import SimpleNamespace

    from app.services.notificaciones import texto_riesgo_alto

    alto = SimpleNamespace(nivel=NivelAlerta.advertencia)
    assert (
        texto_riesgo_alto(alto, "C-1", "Ana Pérez")
        == "Riesgo Alto validado por Ana Pérez en el caso C-1"
    )
    assert (
        texto_riesgo_alto(alto, "C-1", None) == "Riesgo Alto aplicado por el sistema en el caso C-1"
    )


async def test_group_copy_goes_out_even_without_smtp(institucion, monkeypatch):
    """Álvaro (01/11): every alert is also posted, as a clear text, to the WhatsApp group."""
    from app.services import reporte_grupo

    textos = []

    async def falso(session, texto, claves=None, whatsapp=None):
        textos.append(texto)
        return True

    monkeypatch.setattr(settings, "smtp_host", None)
    monkeypatch.setattr(settings, "evolution_api_url", "http://evo.test")
    monkeypatch.setattr(reporte_grupo, "enviar", falso)
    from app.services import reporte_urgente

    async def solo_esta(_session):  # rule 8: one institution with authorities (B3-23)
        return [institucion.id]

    monkeypatch.setattr(reporte_urgente, "_instituciones_con_autoridad", solo_esta)
    alerta_id, codigo = await _alerta(institucion)
    async with SessionLocal() as session:
        assert (await enviar_pendientes(session, smtp=SmtpFalso))["enviadas"] >= 1
        assert (await session.get(Alerta, alerta_id)).enviada_at is not None
    mios = [t for t in textos if codigo in t]
    assert len(mios) == 1 and mios[0].startswith("🔴 ALERTA · Plazo vencido\n")
    assert "Venció: 07/03/2026" in mios[0] and "Qué hacer:" in mios[0]


async def test_group_copy_goes_out_once_even_when_the_mail_server_fails(institucion, monkeypatch):
    """The group must not wait on SMTP: one copy, while the mail keeps retrying."""
    from app.services import reporte_grupo, reporte_urgente

    textos = []

    async def falso(session, texto, claves=None, whatsapp=None):
        textos.append(texto)
        return True

    async def solo_esta(_session):
        return [institucion.id]

    monkeypatch.setattr(settings, "smtp_host", "smtp.sigc.test")
    monkeypatch.setattr(settings, "evolution_api_url", "http://evo.test")
    monkeypatch.setattr(reporte_grupo, "enviar", falso)
    monkeypatch.setattr(reporte_urgente, "_instituciones_con_autoridad", solo_esta)
    alerta_id, codigo = await _alerta(institucion)
    async with SessionLocal() as session:
        await enviar_pendientes(session, smtp=SmtpCaido)
        await enviar_pendientes(session, smtp=SmtpCaido)  # the retry must not repeat the group
        assert (await session.get(Alerta, alerta_id)).enviada_at is None
        assert len([t for t in textos if codigo in t]) == 1
        await enviar_pendientes(session, smtp=SmtpFalso)  # the mail finally leaves: no 2nd copy
        assert (await session.get(Alerta, alerta_id)).enviada_at is not None
    assert len([t for t in textos if codigo in t]) == 1


def test_project_at_risk_mail_links_to_the_projects_page_with_the_id():
    from types import SimpleNamespace

    from app.services.notificaciones import _mensaje_proyecto_en_riesgo

    pid = uuid.uuid4()
    msg = _mensaje_proyecto_en_riesgo(
        {"proyecto": SimpleNamespace(id=pid, nombre="Obra X")}, {"email": "a@x.bo", "motivo": "m"}
    )
    cuerpo = msg.get_content()
    assert f"/proyectos?id={pid}" in cuerpo and f"/proyectos/{pid}" not in cuerpo


async def test_b3_07_deadline_alerts_wait_for_office_hours(institucion, monkeypatch):
    """«Demanda vencida» and «por vencer» follow the ladder's calendar: business days, office
    hours of La Paz, holidays from the catalog. What falls outside goes out once at the next
    opening; an alert about a pressure event is not held."""
    from datetime import date, datetime

    from app.core import dates
    from app.core.dates import LA_PAZ
    from app.services import calendario

    monkeypatch.setattr(settings, "smtp_host", "smtp.sigc.test")
    monkeypatch.setattr(settings, "escalamiento_solo_habil", True)
    monkeypatch.setattr(calendario, "_catalogo", (float("inf"), frozenset({date(2026, 11, 2)})))
    SmtpFalso.enviados = []
    vencida_id, codigo = await _alerta(institucion)
    async with SessionLocal() as session:
        por_vencer = Alerta(
            tipo=TipoAlerta.por_vencer, nivel=NivelAlerta.advertencia, objeto_tipo="demanda",
            objeto_id=(await session.get(Alerta, vencida_id)).objeto_id,
            destinatarios=[{"usuario_id": str(uuid.uuid4()), "email": "pv@sigc.test"}],
        )  # fmt: skip
        bloqueo = Alerta(  # a pressure event: never held
            tipo=TipoAlerta.bloqueo_anunciado, nivel=NivelAlerta.critica, objeto_tipo="evento",
            objeto_id=uuid.uuid4(), destinatarios=[],
        )  # fmt: skip
        session.add_all([por_vencer, bloqueo])
        await session.commit()
        ids = {"vencida": vencida_id, "por_vencer": por_vencer.id, "bloqueo": bloqueo.id}

    async def _enviadas(momento) -> set[str]:
        monkeypatch.setattr(dates, "ahora", lambda: momento)
        async with SessionLocal() as session:
            await enviar_pendientes(session, smtp=SmtpFalso)
            return {k for k, i in ids.items() if (await session.get(Alerta, i)).enviada_at}

    fuera = [
        datetime(2026, 10, 31, 6, 0, tzinfo=LA_PAZ),  # Saturday, the 06:00 run
        datetime(2026, 11, 2, 10, 0, tzinfo=LA_PAZ),  # Monday, a holiday
        datetime(2026, 11, 3, 6, 0, tzinfo=LA_PAZ),  # Tuesday, before the office opens
    ]
    for momento in fuera:
        assert await _enviadas(momento) == {"bloqueo"}
    assert [m for m in SmtpFalso.enviados if codigo in m["Subject"]] == []
    abre = datetime(2026, 11, 3, 8, 0, tzinfo=LA_PAZ)
    assert await _enviadas(abre) == {"vencida", "por_vencer", "bloqueo"}
    antes = len(SmtpFalso.enviados)
    await _enviadas(abre.replace(hour=9))
    assert len(SmtpFalso.enviados) == antes  # once


async def test_every_active_analyst_of_the_institution_gets_a_copy(
    institucion, make_user, monkeypatch
):
    from app.models.base import Rol

    monkeypatch.setattr(settings, "smtp_host", "smtp.sigc.test")
    SmtpFalso.enviados = []
    analista = await make_user(Rol.analista)
    destinatario = await make_user(Rol.autoridad)
    async with SessionLocal() as session:
        vencida, _ = await _caso(session, institucion.id, None)
        session.add(
            Alerta(
                tipo=TipoAlerta.vencido,
                nivel=NivelAlerta.critica,
                objeto_tipo="demanda",
                objeto_id=vencida.id,
                destinatarios=[
                    {"usuario_id": str(destinatario.id), "email": destinatario.email, "nombre": "D"}
                ],
            )
        )
        await session.commit()
        await enviar_pendientes(session, smtp=SmtpFalso)
    para = sorted(m["To"] for m in SmtpFalso.enviados)
    assert analista.email in para and destinatario.email in para
