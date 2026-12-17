from app.core.permissions import PERMISOS, puede
from app.models.base import Rol
from tests.conftest import PASSWORD, login


async def test_pantalla_login_sets_long_cookie(client, make_user):
    u = await make_user(Rol.pantalla)
    r = await client.post("/api/auth/login", json={"email": u.email, "password": PASSWORD})
    assert r.status_code == 200
    assert "max-age=2592000" in r.headers["set-cookie"].lower()


async def test_analista_login_keeps_default_ttl(client, make_user):
    u = await make_user(Rol.analista)
    r = await client.post("/api/auth/login", json={"email": u.email, "password": PASSWORD})
    assert "max-age=28800" in r.headers["set-cookie"].lower()


def test_permisos_sala():
    assert puede(Rol.admin, "controlar_sala") and puede(Rol.analista, "controlar_sala")
    assert not puede(Rol.pantalla, "controlar_sala")
    assert not any(puede(Rol.pantalla, p) for p in PERMISOS)


async def test_admin_can_create_pantalla_user(client, make_user, monkeypatch):
    from app.core.config import settings
    from tests.conftest import SmtpFalso, login

    monkeypatch.setattr(settings, "smtp_host", "smtp.sigc.test")
    monkeypatch.setattr("app.services.invitaciones.smtplib.SMTP", SmtpFalso, raising=False)
    monkeypatch.setattr("app.services.enlaces.smtplib.SMTP", SmtpFalso)
    await login(client, (await make_user(Rol.admin)).email)
    r = await client.post(
        "/api/usuarios", json={"email": "tv@mre.local", "nombre": "TV", "rol": "pantalla"}
    )
    assert r.status_code == 201


async def _ttl_de(client) -> int:
    from app.core.config import settings
    from app.core.security import redis

    return await redis.ttl(f"session:{client.cookies.get(settings.session_cookie)}")


async def test_pantalla_session_renews_when_less_than_half_left(client, make_user):
    from app.core.config import settings
    from app.core.security import redis

    u = await make_user(Rol.pantalla)
    await client.post("/api/auth/login", json={"email": u.email, "password": PASSWORD})
    token = client.cookies.get(settings.session_cookie)
    await redis.expire(f"session:{token}", 10 * 24 * 3600)  # 10 days left
    r = await client.get("/api/sala")
    assert r.status_code == 200
    assert "max-age=2592000" in r.headers["set-cookie"].lower()
    assert await _ttl_de(client) > 29 * 24 * 3600


async def test_pantalla_session_not_renewed_while_fresh(client, make_user):
    u = await make_user(Rol.pantalla)
    await client.post("/api/auth/login", json={"email": u.email, "password": PASSWORD})
    r = await client.get("/api/sala")
    assert "set-cookie" not in r.headers


async def test_other_roles_never_renew(client, make_user):
    from app.core.config import settings
    from app.core.security import redis

    u = await make_user(Rol.analista)
    await client.post("/api/auth/login", json={"email": u.email, "password": PASSWORD})
    token = client.cookies.get(settings.session_cookie)
    await redis.expire(f"session:{token}", 60)
    r = await client.get("/api/sala")
    assert "set-cookie" not in r.headers
    assert await _ttl_de(client) <= 60


async def test_b4_10_pantalla_may_read_the_room_figures(client, make_user):
    await login(client, (await make_user(Rol.pantalla)).email)
    r = await client.get("/api/sala/cifras")
    assert r.status_code == 200
    assert set(r.json()) == {"bloqueos_activos", "compromisos_vencidos"}
