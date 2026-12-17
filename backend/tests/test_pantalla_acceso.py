"""B2-02: the pantalla role (crisis-room TVs) reaches only what /sala/1..3 call; the rest is 403."""

import uuid

from fastapi.routing import APIRoute

from app.api.deps import PANTALLA_RUTAS
from app.main import app
from app.models.base import Rol
from tests.conftest import login

# Routes without a session by design: they never see the user, so the role cannot matter.
# Hand-kept on purpose: a new public route must be added here deliberately, after review.
PUBLICAS = {
    ("GET", "/api/health"),
    ("POST", "/api/auth/login"),
    ("POST", "/api/auth/logout"),
    ("POST", "/api/auth/activar"),
}


def _url(route: APIRoute) -> str:
    valores = {
        p.name: "1" if p.field_info.annotation is int else str(uuid.uuid4())
        for p in route.dependant.path_params
    }
    return route.path.format(**valores)


def _rutas():
    for route in app.routes:
        if not isinstance(route, APIRoute):
            continue  # /api/docs and /api/openapi.json: static schema, no data
        for method in sorted(route.methods):
            yield method, route


async def test_pantalla_gets_403_outside_the_crisis_room(client, make_user):
    await login(client, (await make_user(Rol.pantalla)).email)
    abiertas = []
    for method, route in _rutas():
        if (method, route.path) in PANTALLA_RUTAS | PUBLICAS:
            continue
        r = await client.request(method, _url(route))
        if r.status_code != 403:  # a 401 would mean the session died mid-walk, not the guard
            abiertas.append(f"{method} {route.path} -> {r.status_code}")
    assert not abiertas, "\n".join(abiertas)
    assert (await client.get("/api/auth/me")).status_code == 200  # the session survived the walk


async def test_pantalla_keeps_the_crisis_room_routes(client, make_user):
    await login(client, (await make_user(Rol.pantalla)).email)
    rutas = {(m, r.path): r for m, r in _rutas()}
    assert PANTALLA_RUTAS <= rutas.keys(), PANTALLA_RUTAS - rutas.keys()  # no stale entry
    for clave in sorted(PANTALLA_RUTAS):
        r = await client.request(clave[0], _url(rutas[clave]))
        assert r.status_code not in (401, 403), f"{clave} -> {r.status_code}"


async def test_other_roles_are_not_restricted_by_the_allowlist(client, make_user):
    await login(client, (await make_user(Rol.analista)).email)
    assert (await client.get("/api/casos")).status_code == 200
