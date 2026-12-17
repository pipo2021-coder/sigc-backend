from app.models.base import Rol
from tests.conftest import login


async def _get(client, make_user, rol, ruta):
    await login(client, (await make_user(rol)).email)
    return await client.get(ruta)


async def test_hoy_route_admin_ok(client, make_user):
    r = await _get(client, make_user, Rol.admin, "/api/urgente/tablero-diario")
    assert r.status_code == 200 and "cifras" in r.json()


async def test_pantalla_gets_sala_board(client, make_user):
    assert (await _get(client, make_user, Rol.pantalla, "/api/sala/tablero")).status_code == 200


async def test_pantalla_denied_hoy_route(client, make_user):
    r = await _get(client, make_user, Rol.pantalla, "/api/urgente/tablero-diario")
    assert r.status_code == 403


async def test_entidad_denied_both(client, make_user, institucion):
    await login(client, (await make_user(Rol.entidad, entidad_id=institucion.id)).email)
    assert (await client.get("/api/urgente/tablero-diario")).status_code == 403
    assert (await client.get("/api/sala/tablero")).status_code == 403


async def test_same_payload(client, make_user):
    await login(client, (await make_user(Rol.admin)).email)
    a = await client.get("/api/urgente/tablero-diario")
    b = await client.get("/api/sala/tablero")
    assert a.json() == b.json()


async def test_sala_board_only_for_pantalla_and_ver_urgente(client, make_user):
    for rol, esperado in [
        (Rol.consulta, 403), (Rol.pantalla, 200), (Rol.analista, 200), (Rol.autoridad, 200),
    ]:  # fmt: skip
        r = await _get(client, make_user, rol, "/api/sala/tablero")
        assert r.status_code == esperado, rol
