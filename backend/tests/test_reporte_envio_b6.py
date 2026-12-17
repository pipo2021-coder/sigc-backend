"""Block 6: how the daily report (and any alert) leaves by mail, and what is left on record when it
does not (B6-01, B6-02, B6-04, B6-15)."""

import smtplib
import uuid
from datetime import timedelta

from sqlalchemy import select, update

from app.core import dates
from app.core.config import settings
from app.core.db import SessionLocal
from app.models import Alerta, Usuario
from app.models.alerta import NivelAlerta, TipoAlerta
from app.models.base import Rol
from app.services import reporte_urgente, salud
from app.services.notificaciones import enviar_pendientes
from tests.conftest import SmtpFalso


class SmtpRechaza(SmtpFalso):
    """The server refuses some recipients (a mailbox that does not exist) and counts the tries."""

    rechazados: set = set()
    intentos: list = []

    def send_message(self, msg):
        if msg["To"] in self.rechazados:
            SmtpRechaza.intentos.append(msg["To"])
            raise smtplib.SMTPRecipientsRefused({msg["To"]: (550, b"no such user")})
        super().send_message(msg)


async def _solo(*usuarios):
    """Only these authorities exist for the report: the database is shared by every test."""
    async with SessionLocal() as s:
        await s.execute(
            update(Usuario)
            .where(Usuario.rol == Rol.autoridad, Usuario.id.not_in([u.id for u in usuarios]))
            .values(activo=False)
        )
        await s.commit()


async def _alerta_de(u) -> Alerta:
    async with SessionLocal() as s:
        todas = await s.scalars(select(Alerta).where(Alerta.tipo == TipoAlerta.reporte_urgente))
        return next(a for a in todas if a.destinatarios[0]["usuario_id"] == str(u.id))


async def _ronda() -> dict:
    async with SessionLocal() as s:
        return await enviar_pendientes(s, smtp=SmtpRechaza)


async def _sin_espera(alerta_id):
    """Moves the clock past the wait without touching the real one."""
    async with SessionLocal() as s:
        a = await s.get(Alerta, alerta_id)
        a.destinatarios = [{k: v for k, v in d.items() if k != "no_antes"} for d in a.destinatarios]
        await s.commit()


# --- B6-01: a refused recipient is cut after three tries and the admin is told ------------------


async def test_a_refused_recipient_is_cut_at_three_tries_and_the_admin_is_told(
    institucion, make_user, monkeypatch
):
    monkeypatch.setattr(settings, "smtp_host", "smtp.sigc.test")
    ok, malo, admin = (
        await make_user(Rol.autoridad),
        await make_user(Rol.autoridad),
        await make_user(Rol.admin),
    )
    await _solo(ok, malo)
    SmtpFalso.enviados, SmtpRechaza.intentos = [], []
    SmtpRechaza.rechazados = {malo.email}
    async with SessionLocal() as s:
        await reporte_urgente.generar(s)
    alerta = await _alerta_de(malo)

    await _ronda()
    para = [m["To"] for m in SmtpFalso.enviados]  # (other tests' pending reports go out too)
    assert ok.email in para and malo.email not in para
    await _ronda()  # still inside the wait: not even tried
    assert len(SmtpRechaza.intentos) == 1
    for esperado in (2, 3):
        await _sin_espera(alerta.id)
        await _ronda()
        assert len(SmtpRechaza.intentos) == esperado
    async with SessionLocal() as s:
        cerrada = await s.get(Alerta, alerta.id)
        assert cerrada.enviada_at is not None  # closed: nobody retries it for ever
        assert cerrada.destinatarios[0]["no_enviado"] == "rechazado"
        avisos = list(
            await s.scalars(
                select(Alerta).where(
                    Alerta.tipo == TipoAlerta.integracion_caida,
                    Alerta.destinatarios.contains([{"usuario_id": str(admin.id)}]),
                )
            )
        )
    assert len(avisos) == 1 and malo.email in avisos[0].destinatarios[0]["detalle"]
    await _sin_espera(alerta.id)
    await _ronda()
    assert len(SmtpRechaza.intentos) == 3  # a fourth never happens


async def test_a_refusal_does_not_cost_the_others_their_mail(institucion, make_user, monkeypatch):
    monkeypatch.setattr(settings, "smtp_host", "smtp.sigc.test")
    ok, malo = await make_user(Rol.autoridad), await make_user(Rol.autoridad)
    await _solo(ok, malo)
    SmtpFalso.enviados, SmtpRechaza.intentos = [], []
    SmtpRechaza.rechazados = {malo.email}
    async with SessionLocal() as s:
        await reporte_urgente.generar(s)
    await _ronda()
    assert (await _alerta_de(ok)).enviada_at is not None
    assert (await _alerta_de(malo)).enviada_at is None  # waits for its next try


# --- B6-02: the report leaves until the retry hour; after it, it is dropped ----------------------


async def test_a_report_armed_before_the_retry_hour_is_dropped_after_it(
    institucion, make_user, monkeypatch
):
    monkeypatch.setattr(settings, "smtp_host", "smtp.sigc.test")
    monkeypatch.setattr(settings, "reporte_reintento_hasta_hora", 12)
    u = await make_user(Rol.autoridad)
    await _solo(u)
    SmtpFalso.enviados = []
    async with SessionLocal() as s:
        await reporte_urgente.generar(s)
    alerta = await _alerta_de(u)
    # armed at 07:00 of today (La Paz); it is 14:00 when the mail server comes back
    siete = dates.ahora().astimezone(dates.LA_PAZ).replace(hour=7, minute=0, second=0)
    async with SessionLocal() as s:
        await s.execute(update(Alerta).where(Alerta.id == alerta.id).values(created_at=siete))
        await s.commit()
    catorce = siete.replace(hour=14)
    monkeypatch.setattr(dates, "ahora", lambda: catorce)
    async with SessionLocal() as s:
        res = await enviar_pendientes(s, smtp=SmtpFalso)
    assert [m for m in SmtpFalso.enviados if m["To"] == u.email] == []
    cerrada = await _alerta_de(u)
    assert cerrada.enviada_at is not None
    assert cerrada.destinatarios[0]["no_enviado"] == "vencido"
    assert res["no_enviadas"] >= 1


async def test_a_report_armed_before_the_retry_hour_still_goes_before_it(
    institucion, make_user, monkeypatch
):
    monkeypatch.setattr(settings, "smtp_host", "smtp.sigc.test")
    monkeypatch.setattr(settings, "reporte_reintento_hasta_hora", 12)
    u = await make_user(Rol.autoridad)
    await _solo(u)
    SmtpFalso.enviados = []
    async with SessionLocal() as s:
        await reporte_urgente.generar(s)
    alerta = await _alerta_de(u)
    siete = dates.ahora().astimezone(dates.LA_PAZ).replace(hour=7, minute=0, second=0)
    async with SessionLocal() as s:
        await s.execute(update(Alerta).where(Alerta.id == alerta.id).values(created_at=siete))
        await s.commit()
    monkeypatch.setattr(dates, "ahora", lambda: siete.replace(hour=11, minute=45))
    async with SessionLocal() as s:
        await enviar_pendientes(s, smtp=SmtpFalso)
    assert [m["To"] for m in SmtpFalso.enviados if m["To"] == u.email] == [u.email]


# --- B6-15: an alert whose context vanished is not «enviada» -------------------------------------


async def test_an_alert_without_context_is_not_counted_as_sent(
    institucion, make_user, monkeypatch, caplog
):
    monkeypatch.setattr(settings, "smtp_host", "smtp.sigc.test")
    u = await make_user(Rol.analista)
    SmtpFalso.enviados = []
    async with SessionLocal() as s:
        s.add(
            Alerta(
                tipo=TipoAlerta.por_vencer,
                nivel=NivelAlerta.advertencia,
                objeto_tipo="demanda",
                objeto_id=uuid.uuid4(),  # the demand is gone
                destinatarios=[{"usuario_id": str(u.id), "email": u.email, "nombre": "x"}],
            )
        )
        await s.commit()
    oficina = _dia_habil_de_oficina()
    monkeypatch.setattr(dates, "ahora", lambda: oficina)
    caplog.set_level("INFO", logger="sigc.notificaciones")
    async with SessionLocal() as s:
        res = await enviar_pendientes(s, smtp=SmtpFalso)
    assert res["no_enviadas"] >= 1
    assert [m for m in SmtpFalso.enviados if m["To"] == u.email] == []
    assert "sin contexto" in caplog.text
    async with SessionLocal() as s:
        mias = await s.scalars(
            select(Alerta).where(Alerta.destinatarios.contains([{"usuario_id": str(u.id)}]))
        )
        [a] = list(mias)
    assert a.enviada_at is not None  # closed, so it is not retried...
    assert a.destinatarios[0]["no_enviado"] == "sin_contexto"  # ...and not passed for sent


def _dia_habil_de_oficina():
    """A Tuesday at 10:00 La Paz, inside office hours whatever day the suite runs."""
    hoy = dates.ahora().astimezone(dates.LA_PAZ)
    martes = hoy + timedelta(days=(1 - hoy.weekday()) % 7)
    return martes.replace(hour=10, minute=0, second=0, microsecond=0)


# --- B6-04: the «Reporte diario» row of Integraciones says what went out -------------------------


async def _fila_reporte() -> dict:
    async with SessionLocal() as s:
        return next(f for f in await salud.resumen(s) if f["sistema"] == "reporte_diario")


async def test_the_report_row_says_how_many_got_it_and_when(institucion, make_user, monkeypatch):
    monkeypatch.setattr(settings, "smtp_host", "smtp.sigc.test")
    ok, malo = await make_user(Rol.autoridad), await make_user(Rol.autoridad)
    await _solo(ok, malo)
    SmtpFalso.enviados, SmtpRechaza.intentos = [], []
    SmtpRechaza.rechazados = set()
    async with SessionLocal() as s:
        await reporte_urgente.generar(s)
        await enviar_pendientes(s, smtp=SmtpRechaza)
    enviada = (await _alerta_de(ok)).enviada_at.astimezone(dates.LA_PAZ)
    fila = await _fila_reporte()
    assert fila["detalle"] == f"Enviado a 2 de 2 a las {enviada:%H:%M}"


async def test_the_report_row_turns_red_when_a_mail_was_refused(
    institucion, make_user, monkeypatch
):
    monkeypatch.setattr(settings, "smtp_host", "smtp.sigc.test")
    ok, malo = await make_user(Rol.autoridad), await make_user(Rol.autoridad)
    await _solo(ok, malo)
    SmtpFalso.enviados, SmtpRechaza.intentos = [], []
    SmtpRechaza.rechazados = {malo.email}
    async with SessionLocal() as s:
        await reporte_urgente.generar(s)
    alerta = await _alerta_de(malo)
    for _ in range(3):
        await _sin_espera(alerta.id)
        await _ronda()
    async with SessionLocal() as s:
        await reporte_urgente._registrar_estado(s, dates.ahora().astimezone(dates.LA_PAZ))
    fila = await _fila_reporte()
    assert fila["detalle"].startswith("Enviado a 1 de 2 a las ")
    assert "1 sin enviar" in fila["detalle"]
    assert fila["estado"] == "con_error"
