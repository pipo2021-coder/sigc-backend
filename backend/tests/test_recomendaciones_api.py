from sqlalchemy import select

from app.core.config import settings
from app.core.dates import ahora
from app.core.db import SessionLocal
from app.models import Auditoria, RecomendacionCaso
from app.models.base import Rol
from tests.conftest import login
from tests.test_urgencias import _add, _caso, _ev

CONTENIDO = {
    "textos": {
        "titulo": "Bloqueo en Llallagua",
        "que_piden": "Piden reunión con el ministro",
        "que_hacemos": "Se propone una reunión esta semana",
        "boton": "Decidir",
    },
    "que_viene": None,
    "decision": {
        "texto": "Autorizar la reunión",
        "opciones": ["Sí", "No"],
        "sustento": {"casos": [], "datos": ["Bloqueo de 3 días"]},
    },  # fmt: skip
    "recomendaciones": [
        {
            "accion": "Reunirse",
            "por_que": "Baja la tensión",
            "sustento": {"casos": [], "datos": ["x"]},
            "plazo_sugerido": "hoy",
        },  # fmt: skip
    ],
}


async def _con_cache(inst, **kw):
    caso = await _caso(inst)
    await _add(RecomendacionCaso(caso_id=caso.id, huella="h", version_prompt="v1",
                                 contenido=CONTENIDO, **kw))  # fmt: skip
    return caso


async def test_get_without_cache_has_no_content(client, institucion, make_user):
    caso = await _caso(institucion)
    await login(client, (await make_user(Rol.analista)).email)
    r = await client.get(f"/api/casos/{caso.id}/recomendaciones")
    assert r.status_code == 200 and r.json()["contenido"] is None  # B2-20: it still says `activo`
    cache = await _con_cache(institucion)
    r = await client.get(f"/api/casos/{cache.id}/recomendaciones")
    assert r.status_code == 200 and r.json()["contenido"]["textos"]["boton"] == "Decidir"


async def test_valorar_records_user_and_audits(client, institucion, make_user):
    caso = await _con_cache(institucion)
    u = await make_user(Rol.analista)
    await login(client, u.email)
    url = f"/api/casos/{caso.id}/recomendaciones/valorar"
    async with SessionLocal() as s:
        antes = (await s.get(RecomendacionCaso, caso.id)).actualizado_at
    assert (await client.post(url, json={"indice": 0, "util": True})).status_code == 200
    r = await client.post(url, json={"indice": 0, "util": False})  # same user+index: updated
    [v] = r.json()["valoraciones"]
    assert (v["indice"], v["util"], v["usuario_id"]) == (0, False, str(u.id))
    assert (await client.post(url, json={"indice": 5, "util": True})).status_code == 422
    async with SessionLocal() as s:
        filas = list(
            await s.scalars(
                select(Auditoria).where(
                    Auditoria.objeto_tipo == "recomendacion_caso",
                    Auditoria.accion == "actualizar",
                    Auditoria.objeto_id == str(caso.id),
                )
            )
        )
    assert len(filas) == 2 and all(f.usuario_id == u.id for f in filas)
    async with SessionLocal() as s:  # a rating is not a fresh AI output
        assert (await s.get(RecomendacionCaso, caso.id)).actualizado_at == antes


async def test_confirm_decision_route_is_gone(client, institucion, make_user):
    caso = await _con_cache(institucion)
    await login(client, (await make_user(Rol.analista)).email)
    r = await client.post(f"/api/casos/{caso.id}/recomendaciones/decision/confirmar")
    assert r.status_code in (404, 405)
    async with SessionLocal() as s:
        assert (await s.get(RecomendacionCaso, caso.id)).decision_confirmada_at is None


async def test_urgente_row_without_recommendation_falls_back_to_case_texts(
    client, institucion, make_user
):
    caso = await _caso(institucion, titulo="Cierre de ruta")
    await _add(_ev(institucion, caso, inicio=ahora()))
    await login(client, (await make_user(Rol.autoridad)).email)
    body = (await client.get("/api/urgente")).json()
    [item] = [i for i in body["items"] if i["caso"] and i["caso"]["id"] == str(caso.id)]
    assert item["textos"]["titulo"] == "Cierre de ruta"
    assert item["que_hacemos"] is None
    assert item["boton"] == {"verbo": "Ver caso", "accion": "ver"}


async def _caso_ajeno():
    from app.models import Entidad  # noqa: PLC0415
    from app.models.base import Alcance, Origen  # noqa: PLC0415

    async with SessionLocal() as s:
        otra = Entidad(nombre="Otra", nivel=Alcance.nacional, origen=Origen.manual)
        s.add(otra)
        await s.commit()
    return await _con_cache(otra)


async def test_other_institution_case_is_404(client, institucion, make_user):
    ajeno = await _caso_ajeno()
    await login(client, (await make_user(Rol.analista)).email)
    assert (await client.get(f"/api/casos/{ajeno.id}/recomendaciones")).status_code == 404
    r = await client.post(f"/api/casos/{ajeno.id}/recomendaciones/valorar",
                          json={"indice": 0, "util": True})  # fmt: skip
    assert r.status_code == 404


async def test_valorar_needs_validar_permission(client, institucion, make_user):
    caso = await _con_cache(institucion)
    await login(client, (await make_user(Rol.autoridad)).email)
    r = await client.post(f"/api/casos/{caso.id}/recomendaciones/valorar",
                          json={"indice": 0, "util": True})  # fmt: skip
    assert r.status_code == 403


async def test_generar_enqueues_with_string_id(client, institucion, make_user, monkeypatch):
    from app.agents.recomendador import tasks  # noqa: PLC0415

    llamadas = []
    monkeypatch.setattr(tasks.caso, "delay", lambda *a: llamadas.append(a))
    monkeypatch.setattr(settings, "recomendador_activo", True)
    caso = await _caso(institucion)
    u = await make_user(Rol.analista)
    await login(client, u.email)
    r = await client.post(f"/api/casos/{caso.id}/recomendaciones/generar")
    assert r.status_code == 202 and llamadas == [(str(caso.id), str(u.id))]  # B4-28: who asked


async def test_generar_is_409_while_off(client, institucion, make_user, monkeypatch):
    from app.agents.recomendador import tasks  # noqa: PLC0415

    llamadas = []
    monkeypatch.setattr(tasks.caso, "delay", lambda *a: llamadas.append(a))
    monkeypatch.setattr(settings, "recomendador_activo", False)
    caso = await _caso(institucion)
    await login(client, (await make_user(Rol.analista)).email)
    r = await client.post(f"/api/casos/{caso.id}/recomendaciones/generar")
    assert r.status_code == 409 and llamadas == []
    assert r.json()["detail"] == "Las recomendaciones automáticas están apagadas."


async def test_entidad_cannot_read_the_forecast(client, institucion, make_user):
    from tests.test_asignacion import _unidad  # noqa: PLC0415

    caso = await _con_cache(institucion)
    unidad = await _unidad(None)
    await login(client, (await make_user(Rol.entidad, entidad_id=unidad.id)).email)
    assert (await client.get(f"/api/casos/{caso.id}/recomendaciones")).status_code == 403


async def test_generar_is_409_at_the_monthly_ai_cap(client, institucion, make_user, monkeypatch):
    from app.agents.recomendador import tasks  # noqa: PLC0415
    from app.services import gasto_ia  # noqa: PLC0415

    llamadas = []
    monkeypatch.setattr(tasks.caso, "delay", lambda *a: llamadas.append(a))
    monkeypatch.setattr(settings, "recomendador_activo", True)

    async def agotado(session):
        return False

    monkeypatch.setattr(gasto_ia, "presupuesto_disponible", agotado)
    caso = await _caso(institucion)
    await login(client, (await make_user(Rol.analista)).email)
    r = await client.post(f"/api/casos/{caso.id}/recomendaciones/generar")
    assert r.status_code == 409 and llamadas == []
    assert "tope mensual" in r.json()["detail"]
