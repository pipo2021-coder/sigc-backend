import hashlib
import re
from datetime import UTC, datetime, timedelta

from sqlalchemy import select

from app.core.config import settings
from app.core.db import SessionLocal
from app.models import Invitacion, Usuario
from app.models.base import Rol
from app.services.invitaciones import crear_invitacion
from tests.conftest import SmtpFalso, login

NUEVA = "una-clave-larga-123"


async def _invitar(user, monkeypatch) -> str:
    monkeypatch.setattr(settings, "smtp_host", "smtp.sigc.test")
    SmtpFalso.enviados = []
    async with SessionLocal() as session:
        await crear_invitacion(session, await session.get(Usuario, user.id), smtp=SmtpFalso)
    cuerpo = SmtpFalso.enviados[-1].get_content()
    assert "#t=" in cuerpo and "?t=" not in cuerpo
    return re.search(r"#t=(\S+)", cuerpo).group(1)


async def _enlace(make_user, entidad_id):
    user = await make_user(Rol.entidad, entidad_id=entidad_id)
    async with SessionLocal() as session:
        (await session.get(Usuario, user.id)).password_hash = None
        await session.commit()
    return user


async def _activar(client, token, password=NUEVA):
    return await client.post("/api/auth/activar", json={"token": token, "password": password})


async def test_invite_then_activate(client, make_user, institucion, monkeypatch):
    user = await _enlace(make_user, institucion.id)
    token = await _invitar(user, monkeypatch)
    assert SmtpFalso.enviados[-1]["Subject"] == "[SIGC] Active su cuenta"
    assert (await login(client, user.email, NUEVA)).status_code == 401
    assert (await _activar(client, token)).status_code == 204
    assert (await login(client, user.email, NUEVA)).status_code == 200


async def test_token_cannot_be_reused(client, make_user, institucion, monkeypatch):
    token = await _invitar(await _enlace(make_user, institucion.id), monkeypatch)
    assert (await _activar(client, token)).status_code == 204
    r = await _activar(client, token)
    assert r.status_code == 400 and r.json()["detail"] == "El enlace no es válido o ya venció."


async def test_expired_token_rejected(client, make_user, institucion, monkeypatch):
    user = await _enlace(make_user, institucion.id)
    token = await _invitar(user, monkeypatch)
    async with SessionLocal() as session:
        inv = await session.scalar(select(Invitacion).where(Invitacion.usuario_id == user.id))
        inv.expira_at = datetime.now(UTC) - timedelta(minutes=1)
        await session.commit()
    assert (await _activar(client, token)).status_code == 400


async def test_new_invitation_voids_previous(client, make_user, institucion, monkeypatch):
    user = await _enlace(make_user, institucion.id)
    viejo = await _invitar(user, monkeypatch)
    nuevo = await _invitar(user, monkeypatch)
    assert (await _activar(client, viejo)).status_code == 400
    assert (await _activar(client, nuevo)).status_code == 204


async def test_short_password_rejected(client, make_user, institucion, monkeypatch):
    token = await _invitar(await _enlace(make_user, institucion.id), monkeypatch)
    assert (await _activar(client, token, "corta")).status_code == 422
    assert (await _activar(client, token)).status_code == 204


async def test_inactive_user_token_rejected(client, make_user, institucion, monkeypatch):
    user = await _enlace(make_user, institucion.id)
    token = await _invitar(user, monkeypatch)
    async with SessionLocal() as session:
        (await session.get(Usuario, user.id)).activo = False
        await session.commit()
    assert (await _activar(client, token)).status_code == 400


async def test_without_smtp_nothing_is_sent(make_user, institucion, monkeypatch):
    user = await _enlace(make_user, institucion.id)
    monkeypatch.setattr(settings, "smtp_host", None)
    SmtpFalso.enviados = []
    async with SessionLocal() as session:
        await crear_invitacion(session, await session.get(Usuario, user.id), smtp=SmtpFalso)
    assert SmtpFalso.enviados == []


async def test_other_unused_invitation_voided_on_activation(
    client, make_user, institucion, monkeypatch
):
    user = await _enlace(make_user, institucion.id)
    a = await _invitar(user, monkeypatch)
    # Concurrent resend: a second live token inserted without voiding the first.
    async with SessionLocal() as session:
        session.add(
            Invitacion(
                usuario_id=user.id,
                token_hash=hashlib.sha256(
                    b"otro-token-suficientemente-largo-0123456789"
                ).hexdigest(),
                expira_at=datetime.now(UTC) + timedelta(hours=1),
            )
        )
        await session.commit()
    assert (await _activar(client, a)).status_code == 204
    r = await _activar(client, "otro-token-suficientemente-largo-0123456789")
    assert r.status_code == 400 and r.json()["detail"] == "El enlace no es válido o ya venció."


async def test_password_minimum_is_eight_characters(client, make_user, institucion, monkeypatch):
    # Álvaro, 2026-11-05: length is the only rule, kept short for the room's TV users.
    user = await _enlace(make_user, institucion.id)
    token = await _invitar(user, monkeypatch)
    assert (await _activar(client, token, "corta12")).status_code == 422  # 7 characters
    assert (await _activar(client, token, "clave123")).status_code == 204  # 8 characters
    assert (await login(client, user.email, "clave123")).status_code == 200
