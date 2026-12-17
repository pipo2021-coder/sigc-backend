import asyncio

from app.core.config import settings
from tests.conftest import login


async def test_login_sets_secure_httponly_cookie(client, make_user):
    user = await make_user()
    resp = await login(client, user.email)
    assert resp.status_code == 200
    assert resp.json()["email"] == user.email
    cookie = resp.headers["set-cookie"].lower()
    assert settings.session_cookie in cookie
    assert "httponly" in cookie and "secure" in cookie and "samesite=lax" in cookie

    me = await client.get("/api/auth/me")
    assert me.status_code == 200 and me.json()["rol"] == "analista"


async def test_wrong_password_is_rejected(client, make_user):
    user = await make_user()
    resp = await login(client, user.email, "incorrecta")
    assert resp.status_code == 401
    assert (await client.get("/api/auth/me")).status_code == 401


async def test_unknown_email_gets_same_error(client, make_user):
    resp = await login(client, "nadie@sigc.test", "x")
    assert resp.status_code == 401
    assert resp.json()["detail"] == "Correo o contraseña incorrectos."


async def test_locked_after_five_failed_attempts(client, make_user):
    user = await make_user()
    for _ in range(settings.max_login_attempts):
        assert (await login(client, user.email, "incorrecta")).status_code == 401
    # Even the right password is refused while locked, with the answer of an unknown account.
    resp = await login(client, user.email)
    assert resp.status_code == 401


async def test_parallel_failed_attempts_still_lock(client, make_user):
    user = await make_user()
    intentos = [login(client, user.email, "incorrecta") for _ in range(10)]
    codigos = [r.status_code for r in await asyncio.gather(*intentos)]
    # Each attempt is counted, so the account locks after five instead of never.
    assert codigos == [401] * 10
    assert (await login(client, user.email)).status_code == 401  # locked: right password refused


async def test_success_resets_failed_attempts(client, make_user):
    user = await make_user()
    for _ in range(settings.max_login_attempts - 1):
        await login(client, user.email, "incorrecta")
    assert (await login(client, user.email)).status_code == 200
    assert (await login(client, user.email, "incorrecta")).status_code == 401
    assert (await login(client, user.email)).status_code == 200


async def test_logout_invalidates_session(client, make_user):
    user = await make_user()
    await login(client, user.email)
    token = client.cookies.get(settings.session_cookie)
    assert (await client.post("/api/auth/logout")).status_code == 204
    client.cookies.set(settings.session_cookie, token)  # replaying the old cookie must fail
    assert (await client.get("/api/auth/me")).status_code == 401


async def test_inactive_user_cannot_login(client, make_user):
    user = await make_user(activo=False)
    assert (await login(client, user.email)).status_code == 401
