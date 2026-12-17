"""Block 6, module 2 (B6-05..B6-11): account recovery, login hardening, sessions, edits, audit."""

import re
from datetime import UTC, datetime, timedelta

from httpx import ASGITransport, AsyncClient
from sqlalchemy import select

from app.core.config import settings
from app.core.db import SessionLocal
from app.main import app
from app.models import Auditoria, Invitacion, Usuario
from app.models.base import Rol
from tests.conftest import PASSWORD, SmtpFalso, login

NUEVA = "otra-clave-larga-456"
IP = {"X-Real-IP": "203.0.113.9"}


async def _admin(client, make_user):
    admin = await make_user(Rol.admin)
    assert (await login(client, admin.email)).status_code == 200
    return admin


async def _otro_cliente() -> AsyncClient:
    return AsyncClient(transport=ASGITransport(app=app), base_url="https://test")


async def _filas(**filtros) -> list[Auditoria]:
    async with SessionLocal() as session:
        return list(await session.scalars(select(Auditoria).filter_by(**filtros)))


def _smtp(monkeypatch):
    monkeypatch.setattr(settings, "smtp_host", "smtp.sigc.test")
    monkeypatch.setattr("app.services.enlaces.smtplib.SMTP", SmtpFalso)
    monkeypatch.setattr("app.services.invitaciones.smtplib.SMTP", SmtpFalso, raising=False)
    SmtpFalso.enviados = []


# ---- B6-05: a new link for an ACTIVE account ----------------------------------------------


async def test_admin_sends_new_link_to_active_account(client, make_user, monkeypatch):
    _smtp(monkeypatch)
    await _admin(client, make_user)
    u = await make_user(Rol.analista)
    r = await client.post(f"/api/usuarios/{u.id}/invitacion")
    assert r.status_code == 204 and len(SmtpFalso.enviados) == 1
    cuerpo = SmtpFalso.enviados[0].get_content()
    token = re.search(r"#t=(\S+)", cuerpo).group(1)
    # the old password keeps working until the new one is set
    async with await _otro_cliente() as otro:
        assert (await login(otro, u.email)).status_code == 200
        assert (
            await otro.post("/api/auth/activar", json={"token": token, "password": NUEVA})
        ).status_code == 204
    async with await _otro_cliente() as otro:
        assert (await login(otro, u.email)).status_code == 401
        assert (await login(otro, u.email, NUEVA)).status_code == 200


async def test_new_link_still_refuses_admin_and_inactive(client, make_user, monkeypatch):
    _smtp(monkeypatch)
    admin = await _admin(client, make_user)
    r = await client.post(f"/api/usuarios/{admin.id}/invitacion")
    assert (r.status_code, r.json()["detail"]) == (400, "No se invita a un administrador.")
    inactivo = await make_user(Rol.analista, activo=False)
    r = await client.post(f"/api/usuarios/{inactivo.id}/invitacion")
    assert r.status_code == 409


async def test_activating_with_a_link_revokes_old_sessions(client, make_user, monkeypatch):
    _smtp(monkeypatch)
    await _admin(client, make_user)
    u = await make_user(Rol.analista)
    async with await _otro_cliente() as vieja:
        assert (await login(vieja, u.email)).status_code == 200
        await client.post(f"/api/usuarios/{u.id}/invitacion")
        token = re.search(r"#t=(\S+)", SmtpFalso.enviados[0].get_content()).group(1)
        await vieja.post("/api/auth/activar", json={"token": token, "password": NUEVA})
        assert (await vieja.get("/api/auth/me")).status_code == 401


# ---- B6-06: same answer for unknown, locked and wrong ---------------------------------------


async def test_locked_account_answers_like_an_unknown_one(client, make_user):
    u = await make_user()
    for _ in range(settings.max_login_attempts):
        await login(client, u.email, "incorrecta")
    bloqueada = await login(client, u.email)  # right password, still refused
    desconocida = await login(client, "nadie@sigc.test", "x")
    assert (bloqueada.status_code, bloqueada.json()) == (
        desconocida.status_code,
        desconocida.json(),
    )
    assert bloqueada.status_code == 401


# ---- B6-07: deactivating revokes sessions -------------------------------------------------


async def test_deactivate_revokes_sessions_and_reactivate_does_not_revive(client, make_user):
    await _admin(client, make_user)
    u = await make_user(Rol.analista)
    async with await _otro_cliente() as sesion:
        assert (await login(sesion, u.email)).status_code == 200
        assert (
            await client.patch(f"/api/usuarios/{u.id}", json={"activo": False})
        ).status_code == 200
        assert (await sesion.get("/api/auth/me")).status_code == 401
        assert (
            await client.patch(f"/api/usuarios/{u.id}", json={"activo": True})
        ).status_code == 200
        assert (await sesion.get("/api/auth/me")).status_code == 401
        assert (await login(sesion, u.email)).status_code == 200


# ---- B6-08: role, name, e-mail; own password -------------------------------------------------


async def test_admin_changes_role_name_and_email(client, make_user):
    await _admin(client, make_user)
    u = await make_user(Rol.analista)
    r = await client.patch(
        f"/api/usuarios/{u.id}",
        json={"rol": "autoridad", "nombre": "  Nuevo Nombre ", "email": "Nuevo.Correo@SIGC.test"},
    )
    assert r.status_code == 200
    async with SessionLocal() as session:
        f = await session.get(Usuario, u.id)
    assert (f.rol, f.nombre, f.email) == (Rol.autoridad, "Nuevo Nombre", "nuevo.correo@sigc.test")
    cambios = [a for a in await _filas(objeto_id=str(u.id)) if a.accion == "actualizar"]
    assert any(a.despues.get("rol") == "autoridad" for a in cambios)


async def test_role_change_is_limited_and_revokes_sessions(client, make_user, institucion):
    admin = await _admin(client, make_user)
    for destino in ("admin", "entidad", "no-existe"):
        u = await make_user(Rol.analista)
        assert (await client.patch(f"/api/usuarios/{u.id}", json={"rol": destino})).status_code in (
            400,
            422,
        )
    otro_admin = await make_user(Rol.admin)
    enlace = await make_user(Rol.entidad, entidad_id=institucion.id)
    for u in (admin, otro_admin, enlace):  # never from admin or entidad
        r = await client.patch(f"/api/usuarios/{u.id}", json={"rol": "analista"})
        assert r.status_code == 400, u.rol
    u = await make_user(Rol.analista)
    async with await _otro_cliente() as sesion:
        await login(sesion, u.email)
        await client.patch(f"/api/usuarios/{u.id}", json={"rol": "consulta"})
        assert (await sesion.get("/api/auth/me")).status_code == 401


async def test_email_change_is_unique_and_generic(client, make_user):
    await _admin(client, make_user)
    a, b = await make_user(Rol.analista), await make_user(Rol.analista)
    r = await client.patch(f"/api/usuarios/{a.id}", json={"email": b.email.upper()})
    assert r.status_code == 409
    # unchanged own e-mail is not a clash with itself
    assert (await client.patch(f"/api/usuarios/{a.id}", json={"email": a.email})).status_code == 200


async def test_other_admin_is_not_editable(client, make_user):
    await _admin(client, make_user)
    otro = await make_user(Rol.admin)
    r = await client.patch(f"/api/usuarios/{otro.id}", json={"nombre": "X", "email": "x@sigc.test"})
    assert r.status_code == 400


async def test_edit_needs_some_field(client, make_user):
    await _admin(client, make_user)
    u = await make_user(Rol.analista)
    assert (await client.patch(f"/api/usuarios/{u.id}", json={})).status_code == 422


async def test_change_own_password_revokes_other_sessions(client, make_user):
    u = await make_user(Rol.analista)
    assert (await login(client, u.email)).status_code == 200
    async with await _otro_cliente() as otra:
        await login(otra, u.email)
        r = await client.post("/api/auth/password", json={"actual": PASSWORD, "nueva": NUEVA})
        assert r.status_code == 204
        assert (await otra.get("/api/auth/me")).status_code == 401
    assert (await client.get("/api/auth/me")).status_code == 200  # this session survives
    async with await _otro_cliente() as nueva:
        assert (await login(nueva, u.email, PASSWORD)).status_code == 401
        assert (await login(nueva, u.email, NUEVA)).status_code == 200
    filas = await _filas(accion="cambiar_password", objeto_id=str(u.id))
    assert len(filas) == 1 and filas[0].usuario_id == u.id
    assert "password" not in str(filas[0].despues).lower().replace("cambiar_password", "")


async def test_own_password_change_voids_a_pending_link(client, make_user, monkeypatch):
    # a link sent before must not reset the password the user just chose
    _smtp(monkeypatch)
    u = await make_user(Rol.analista)
    admin = await make_user(Rol.admin)
    async with await _otro_cliente() as adm:
        await login(adm, admin.email)
        await adm.post(f"/api/usuarios/{u.id}/invitacion")
    token = re.search(r"#t=(\S+)", SmtpFalso.enviados[0].get_content()).group(1)
    await login(client, u.email)
    await client.post("/api/auth/password", json={"actual": PASSWORD, "nueva": NUEVA})
    r = await client.post("/api/auth/activar", json={"token": token, "password": "tercera-clave-1"})
    assert r.status_code == 400
    async with await _otro_cliente() as nueva:
        assert (await login(nueva, u.email, NUEVA)).status_code == 200


async def test_change_password_checks_current_and_length(client, make_user):
    u = await make_user(Rol.analista)
    await login(client, u.email)
    r = await client.post("/api/auth/password", json={"actual": "mal", "nueva": NUEVA})
    assert r.status_code == 400 and "actual" in r.json()["detail"]  # 400, not 401: stays logged in
    assert (await client.get("/api/auth/me")).status_code == 200
    r = await client.post("/api/auth/password", json={"actual": PASSWORD, "nueva": "corta12"})
    assert r.status_code == 422
    assert (
        await client.post("/api/auth/password", json={"actual": PASSWORD, "nueva": NUEVA})
    ).status_code == 204


async def test_change_password_needs_login(client):
    r = await client.post("/api/auth/password", json={"actual": "x", "nueva": NUEVA})
    assert r.status_code == 401


# ---- B6-09: access trail --------------------------------------------------------------------


async def test_login_and_logout_are_audited_with_ip(client, make_user):
    u = await make_user(Rol.analista)
    await client.post("/api/auth/login", json={"email": u.email, "password": PASSWORD}, headers=IP)
    await client.post("/api/auth/logout", headers=IP)
    filas = {
        a.accion: a for a in await _filas(objeto_id=str(u.id)) if a.accion in ("login", "logout")
    }
    assert set(filas) == {"login", "logout"}
    for a in filas.values():
        assert a.usuario_id == u.id and a.despues["ip"] == IP["X-Real-IP"]


async def test_failed_logins_and_lockout_are_not_attributed_to_the_victim(client, make_user):
    u = await make_user(Rol.analista)
    for _ in range(settings.max_login_attempts):
        await client.post(
            "/api/auth/login", json={"email": u.email, "password": "incorrecta"}, headers=IP
        )
    filas = [a for a in await _filas(objeto_id=str(u.id)) if a.accion != "crear"]
    assert [a.accion for a in filas].count("login_fallido") == settings.max_login_attempts
    assert [a.accion for a in filas].count("bloqueo") == 1
    assert "actualizar" not in {a.accion for a in filas}  # the counter is not a "change"
    assert all(a.usuario_id is None for a in filas)  # the victim did not act
    assert all(a.despues["ip"] == IP["X-Real-IP"] for a in filas)
    assert all("incorrecta" not in str(a.despues) for a in filas)


async def test_unknown_email_failure_leaves_a_row_without_the_address(client):
    await client.post(
        "/api/auth/login", json={"email": "fantasma-xyz@sigc.test", "password": "x"}, headers=IP
    )
    async with SessionLocal() as session:
        filas = list(
            await session.scalars(
                select(Auditoria).where(
                    Auditoria.accion == "login_fallido", Auditoria.objeto_id.is_(None)
                )
            )
        )
    assert filas and "fantasma-xyz" not in str([a.despues for a in filas])


async def test_unblock_leaves_a_row(client, make_user):
    admin = await _admin(client, make_user)
    u = await make_user(
        Rol.analista, bloqueado_hasta=datetime.now(UTC) + timedelta(minutes=30), intentos_fallidos=5
    )
    await client.patch(f"/api/usuarios/{u.id}", json={"desbloquear": True})
    filas = [a for a in await _filas(objeto_id=str(u.id)) if a.accion == "desbloquear"]
    assert len(filas) == 1 and filas[0].usuario_id == admin.id


# ---- B6-10: generic duplicate ---------------------------------------------------------------


async def test_duplicate_email_says_nothing_about_who_has_it(client, make_user, institucion):
    await _admin(client, make_user)
    existente = await make_user(Rol.analista)
    r = await client.post(
        "/api/usuarios", json={"email": existente.email, "nombre": "X", "rol": "consulta"}
    )
    assert r.status_code == 409
    assert "existe" not in r.json()["detail"].lower()


# ---- B6-11: unit column ---------------------------------------------------------------------


async def test_created_analyst_gets_no_unit(client, make_user, monkeypatch):
    _smtp(monkeypatch)
    await _admin(client, make_user)
    r = await client.post(
        "/api/usuarios", json={"email": "sin.unidad@mre.local", "nombre": "Ana", "rol": "analista"}
    )
    assert r.status_code == 201
    async with SessionLocal() as session:
        u = await session.get(Usuario, __import__("uuid").UUID(r.json()["id"]))
    assert u.entidad_id is None
    fila = next(i for i in (await client.get("/api/usuarios")).json() if i["id"] == r.json()["id"])
    assert fila["entidad"] is None


async def test_list_shows_unit_only_for_liaisons(client, make_user, institucion):
    await _admin(client, make_user)
    viejo = await make_user(Rol.analista, entidad_id=institucion.id)  # created before the fix
    enlace = await make_user(Rol.entidad, entidad_id=institucion.id)
    items = {i["id"]: i for i in (await client.get("/api/usuarios")).json()}
    assert items[str(viejo.id)]["entidad"] is None
    assert items[str(enlace.id)]["entidad"]["id"] == str(institucion.id)


async def test_invitation_rows_survive_sanity(client, make_user, monkeypatch):
    # a link to an active account leaves exactly one unused invitation, voiding earlier ones
    _smtp(monkeypatch)
    await _admin(client, make_user)
    u = await make_user(Rol.analista)
    for _ in range(2):
        await client.post(f"/api/usuarios/{u.id}/invitacion")
    async with SessionLocal() as session:
        sin_usar = list(
            await session.scalars(
                select(Invitacion).where(
                    Invitacion.usuario_id == u.id, Invitacion.usada_at.is_(None)
                )
            )
        )
    assert len(sin_usar) == 1
