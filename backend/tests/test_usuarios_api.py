from datetime import UTC, datetime, timedelta

from sqlalchemy import select

from app.core.config import settings
from app.core.db import SessionLocal
from app.models import Auditoria, Invitacion, Usuario
from app.models.base import Rol
from tests.conftest import SmtpFalso, login


async def _admin(client, make_user, **extra):
    admin = await make_user(Rol.admin, **extra)
    await login(client, admin.email)
    return admin


async def _sin_password(user: Usuario) -> None:
    async with SessionLocal() as session:
        (await session.get(Usuario, user.id)).password_hash = None
        await session.commit()


async def _por_email(email: str) -> Usuario | None:
    async with SessionLocal() as session:
        return await session.scalar(select(Usuario).where(Usuario.email == email))


async def test_create_analyst_sends_invitation(client, make_user, institucion, monkeypatch):
    monkeypatch.setattr(settings, "smtp_host", "smtp.sigc.test")
    monkeypatch.setattr("app.services.invitaciones.smtplib.SMTP", SmtpFalso, raising=False)
    monkeypatch.setattr("app.services.enlaces.smtplib.SMTP", SmtpFalso)
    SmtpFalso.enviados.clear()
    await _admin(client, make_user)
    r = await client.post(
        "/api/usuarios",
        json={"email": "Nuevo.Analista@mre.local", "nombre": "Ana", "rol": "analista"},
    )
    assert r.status_code == 201
    u = await _por_email("nuevo.analista@mre.local")
    assert u.rol == Rol.analista and u.password_hash is None
    assert u.institucion_id == institucion.id and u.entidad_id is None
    async with SessionLocal() as session:
        assert await session.scalar(select(Invitacion).where(Invitacion.usuario_id == u.id))
    assert len(SmtpFalso.enviados) == 1


async def test_cannot_create_admin_or_liaison(client, make_user):
    await _admin(client, make_user)
    for rol in ("admin", "entidad"):
        r = await client.post(
            "/api/usuarios", json={"email": f"{rol}@mre.local", "nombre": "X", "rol": rol}
        )
        assert r.status_code == 422


async def test_duplicate_email_other_case_409(client, make_user):
    await _admin(client, make_user)
    existente = await make_user(Rol.analista)
    r = await client.post(
        "/api/usuarios",
        json={"email": existente.email.upper(), "nombre": "X", "rol": "consulta"},
    )
    assert r.status_code == 409 and r.json()["detail"] == "Ese correo no está disponible."


async def test_send_failure_502_user_stays(client, make_user, monkeypatch):
    import smtplib

    class Roto(SmtpFalso):
        def send_message(self, msg):
            raise smtplib.SMTPException("boom")

    monkeypatch.setattr(settings, "smtp_host", "smtp.sigc.test")
    monkeypatch.setattr("app.services.enlaces.smtplib.SMTP", Roto)
    await _admin(client, make_user)
    r = await client.post(
        "/api/usuarios", json={"email": "roto-usr@mre.local", "nombre": "R", "rol": "autoridad"}
    )
    assert r.status_code == 502
    assert await _por_email("roto-usr@mre.local") is not None


async def test_only_admin_lists(client, make_user):
    a = await make_user(Rol.analista)
    await login(client, a.email)
    assert (await client.get("/api/usuarios")).status_code == 403


async def test_list_includes_liaison_and_pending_invitation(client, make_user, institucion):
    await _admin(client, make_user)
    enlace = await make_user(Rol.entidad, entidad_id=institucion.id)
    await _sin_password(enlace)
    await client.post(
        "/api/usuarios", json={"email": "pend-usr@mre.local", "nombre": "P", "rol": "analista"}
    )
    items = (await client.get("/api/usuarios")).json()
    por_email = {i["email"]: i for i in items}
    assert por_email[enlace.email]["entidad"]["id"] == str(institucion.id)
    assert por_email["pend-usr@mre.local"]["invitacion_pendiente"] is True
    assert por_email["pend-usr@mre.local"]["bloqueado"] is False
    assert [i["rol"] for i in items] == sorted(i["rol"] for i in items)


async def test_unblock_audited_and_no_password_hash_leak(client, make_user):
    await _admin(client, make_user)
    u = await make_user(
        Rol.analista, bloqueado_hasta=datetime.now(UTC) + timedelta(minutes=30), intentos_fallidos=5
    )
    items = (await client.get("/api/usuarios")).json()
    assert next(i for i in items if i["id"] == str(u.id))["bloqueado"] is True
    r = await client.patch(f"/api/usuarios/{u.id}", json={"desbloquear": True})
    assert r.status_code == 200 and r.json()["bloqueado"] is False
    async with SessionLocal() as session:
        fresco = await session.get(Usuario, u.id)
        assert fresco.intentos_fallidos == 0 and fresco.bloqueado_hasta is None
        filas = (
            await session.scalars(select(Auditoria).where(Auditoria.objeto_id == str(u.id)))
        ).all()
        assert any(a.accion == "desbloquear" and a.objeto_tipo == "usuario" for a in filas)
        assert all("password_hash" not in str(a.antes) + str(a.despues) for a in filas)


async def test_deactivate_self_400_and_other_ok(client, make_user):
    admin = await _admin(client, make_user)
    r = await client.patch(f"/api/usuarios/{admin.id}", json={"activo": False})
    assert r.status_code == 400 and r.json()["detail"] == "No puede desactivarse a sí mismo."
    otro = await make_user(Rol.consulta)
    r = await client.patch(f"/api/usuarios/{otro.id}", json={"activo": False})
    assert r.status_code == 200 and r.json()["activo"] is False


async def test_other_institution_404(client, make_user):
    from app.core.db import SessionLocal as S
    from app.models import Entidad
    from app.models.base import Alcance, Origen

    await _admin(client, make_user)
    async with S() as session:
        otra = Entidad(nombre="Otra inst", nivel=Alcance.nacional, origen=Origen.manual)
        session.add(otra)
        await session.commit()
    ajeno = await make_user(Rol.analista, institucion_id=otra.id)
    assert (
        await client.patch(f"/api/usuarios/{ajeno.id}", json={"activo": False})
    ).status_code == 404
    assert (await client.post(f"/api/usuarios/{ajeno.id}/invitacion")).status_code == 404
    assert ajeno.email not in {i["email"] for i in (await client.get("/api/usuarios")).json()}


async def test_resend_invitation_204(client, make_user, monkeypatch):
    monkeypatch.setattr(settings, "smtp_host", "smtp.sigc.test")
    monkeypatch.setattr("app.services.enlaces.smtplib.SMTP", SmtpFalso)
    SmtpFalso.enviados.clear()
    await _admin(client, make_user)
    u = await make_user(Rol.analista)
    await _sin_password(u)
    assert (await client.post(f"/api/usuarios/{u.id}/invitacion")).status_code == 204
    assert len(SmtpFalso.enviados) == 1


async def test_resend_guards(client, make_user):
    admin = await _admin(client, make_user)
    otro_admin = await make_user(Rol.admin)
    inactivo = await make_user(Rol.analista, activo=False)
    await _sin_password(inactivo)

    for objetivo in (admin, otro_admin):
        r = await client.post(f"/api/usuarios/{objetivo.id}/invitacion")
        assert (r.status_code, r.json()["detail"]) == (400, "No se invita a un administrador.")
    r = await client.post(f"/api/usuarios/{inactivo.id}/invitacion")
    assert (r.status_code, r.json()["detail"]) == (
        409,
        "Active la cuenta antes de reenviar la invitación.",
    )
