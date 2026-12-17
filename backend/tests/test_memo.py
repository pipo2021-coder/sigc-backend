from app.core import memo as m
from app.models.base import Rol
from tests.conftest import login


async def test_memo_reuses_within_ttl_and_recomputes_after(monkeypatch):
    llamadas = []

    async def calc():
        llamadas.append(1)
        return len(llamadas)

    reloj = [100.0]
    monkeypatch.setattr(m.time, "monotonic", lambda: reloj[0])
    assert await m.memo(("k",), 30, calc) == 1
    reloj[0] += 29
    assert await m.memo(("k",), 30, calc) == 1
    reloj[0] += 2
    assert await m.memo(("k",), 30, calc) == 2
    assert await m.memo(("otra",), 30, calc) == 3


async def test_proyectos_map_is_computed_once_per_window(client, make_user, monkeypatch):
    from app.api import mapa

    n = []

    async def falso(session, user, departamento, solo_trabados):
        n.append(1)
        return []

    monkeypatch.setattr(mapa.svc, "proyectos", falso)
    await login(client, (await make_user(Rol.analista)).email)
    for _ in range(3):
        assert (await client.get("/api/mapa/proyectos")).status_code == 200
    assert len(n) == 1
    await client.get("/api/mapa/proyectos", params={"departamento": "Oruro"})
    assert len(n) == 2  # another filter is another entry


async def test_lifted_blockades_cached_but_the_default_list_is_not(client, make_user, monkeypatch):
    from app.api import bloqueos

    n = []

    async def falso(session, user, levantados):
        n.append(levantados)
        return []

    monkeypatch.setattr(bloqueos.bloqueos, "listar", falso)
    await login(client, (await make_user(Rol.analista)).email)
    for _ in range(2):
        await client.get("/api/bloqueos", params={"levantados": "true"})
        await client.get("/api/bloqueos")
    assert n == [True, False, False]
