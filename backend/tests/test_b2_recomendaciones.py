"""B2-19, B2-20: the ficha's recommendations — ratings across regenerations and the switched-off
agent. B2-14/B2-17: the authority's decision is no longer in the ficha."""

from app.agents.recomendador import agent
from app.core.config import settings
from app.core.dates import ahora
from app.core.db import SessionLocal
from app.models import RecomendacionCaso
from app.models.base import Rol
from tests.conftest import login
from tests.test_recomendaciones_api import CONTENIDO, _con_cache


def _url(caso, s=""):
    return f"/api/casos/{caso.id}/recomendaciones{s}"


# B2-14, B2-17: the authority's decision left the ficha (Álvaro, 11/11) ----------------------


async def test_get_sends_no_decision(client, institucion, make_user):
    caso = await _con_cache(institucion, decision_confirmada_at=ahora())
    for rol in (Rol.analista, Rol.autoridad):
        await login(client, (await make_user(rol)).email)
        body = (await client.get(_url(caso))).json()
        assert "decision" not in body["contenido"]
        assert not {"decision_confirmada_at", "decision_confirmada_por", "decidida_at"} & set(body)
        assert body["contenido"]["recomendaciones"]  # the rest stays


async def test_retirar_is_gone(client, institucion, make_user):
    caso = await _con_cache(institucion, decision_confirmada_at=ahora())
    await login(client, (await make_user(Rol.analista)).email)
    assert (await client.post(_url(caso, "/decision/retirar"))).status_code in (404, 405)


# B2-19 -------------------------------------------------------------------------------------


def test_regenerating_clears_the_ratings():
    fila = RecomendacionCaso(caso_id=1, contenido=CONTENIDO, valoraciones=[{"indice": 0}])
    agent._aplicar(fila, "h2", CONTENIDO)
    assert fila.valoraciones == []


# B2-20 -------------------------------------------------------------------------------------


async def test_get_says_whether_the_recommender_is_on(client, institucion, make_user, monkeypatch):
    caso = await _con_cache(institucion)
    vacio = await _con_cache(institucion)
    async with SessionLocal() as s:  # a case without recommendations yet
        await s.delete(await s.get(RecomendacionCaso, vacio.id))
        await s.commit()
    await login(client, (await make_user(Rol.analista)).email)
    monkeypatch.setattr(settings, "recomendador_activo", False)
    assert (await client.get(_url(caso))).json()["activo"] is False
    r = await client.get(_url(vacio))
    assert r.status_code == 200 and r.json() == {"contenido": None, "activo": False}
    monkeypatch.setattr(settings, "recomendador_activo", True)
    assert (await client.get(_url(vacio))).json()["activo"] is True
