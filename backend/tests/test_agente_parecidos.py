import pytest
from sqlalchemy import update

from app.agents import llm
from app.agents.parecidos import agent, tasks
from app.agents.riesgo import agent as riesgo_agent
from app.core.db import SessionLocal
from app.models import Demanda, Entidad
from app.models.base import Alcance, Origen, Rol
from tests.conftest import login
from tests.test_parecidos_desenlace import nuevo_caso, vec


@pytest.fixture
def llm_falso(monkeypatch):
    llamadas = []

    def usar(fn):
        async def fake(sistema, usuario, esquema, *, contexto=None, **_):
            llamadas.append(usuario)
            return llm.Resultado(esquema.model_validate(fn()), 1, 10)

        monkeypatch.setattr(llm, "completar_json", fake)
        return llamadas

    return usar


@pytest.fixture
def cola(monkeypatch):
    ids: list[str] = []
    monkeypatch.setattr(tasks.lecciones, "delay", ids.append)
    return ids


async def _con_desenlaces(institucion, cerrados=2):
    base = await nuevo_caso(institucion.id, [vec(0)])
    otros = [await nuevo_caso(institucion.id, [vec(0)], estado="cerrado") for _ in range(cerrados)]
    return base, otros


async def _generar(caso_id):
    async with SessionLocal() as s:
        return await agent.generar(s, caso_id)


def test_prompt_version_constant():
    assert agent.PROMPT_VERSION == "prompt_v1"


async def test_no_lessons_with_fewer_than_two_outcomes(institucion, llm_falso):
    llamadas = llm_falso(lambda: {"funciono": [], "no_funciono": []})
    base, _ = await _con_desenlaces(institucion, cerrados=1)
    assert await _generar(base.id) is None
    assert llamadas == []


async def test_lesson_citing_unknown_case_is_dropped(institucion, llm_falso):
    base, otros = await _con_desenlaces(institucion)
    bueno, falso = otros[0].codigo, "SIGC-1999-99999"
    llm_falso(
        lambda: {
            "funciono": [
                {"texto": "Mesa técnica en sitio.", "casos": [bueno]},
                {"texto": "Inventada.", "casos": [bueno, falso]},
            ],
            "no_funciono": [{"texto": "Sin cita válida.", "casos": [falso]}],
        }
    )
    fila = await _generar(base.id)
    assert fila.version_prompt == "prompt_v1"
    assert fila.lecciones == {
        "funciono": [{"texto": "Mesa técnica en sitio.", "casos": [bueno]}],
        "no_funciono": [],
    }
    assert len(fila.casos) == 2 and fila.huella


async def test_endpoint_generando_then_listo(client, make_user, institucion, llm_falso, cola):
    base, otros = await _con_desenlaces(institucion)
    await login(client, (await make_user(Rol.analista)).email)
    r = await client.get(f"/api/casos/{base.id}/parecidos")
    d = r.json()
    assert (d["estado"], d["lecciones"], d["total"], d["resueltos"]) == ("generando", None, 2, 2)
    assert d["medidas_de_hecho"] == 0 and len(d["casos"]) == 2
    assert cola == [str(base.id)]

    llm_falso(
        lambda: {"funciono": [{"texto": "Diálogo.", "casos": [otros[0].codigo]}], "no_funciono": []}
    )
    await _generar(base.id)
    d = (await client.get(f"/api/casos/{base.id}/parecidos")).json()
    assert d["estado"] == "listo"
    assert d["lecciones"]["funciono"][0]["texto"] == "Diálogo."
    assert cola == [str(base.id)]  # nothing new queued

    await nuevo_caso(institucion.id, [vec(0)], estado="cerrado")  # huella changes
    d = (await client.get(f"/api/casos/{base.id}/parecidos")).json()
    assert (d["estado"], d["lecciones"]) == ("generando", None)
    assert len(cola) == 2


async def test_endpoint_sin_parecidos_and_scoping(client, make_user, institucion, cola):
    solo = await nuevo_caso(institucion.id, [vec(7)])
    await login(client, (await make_user(Rol.analista)).email)
    d = (await client.get(f"/api/casos/{solo.id}/parecidos")).json()
    assert (d["estado"], d["total"], d["casos"], d["lecciones"]) == ("sin_parecidos", 0, [], None)
    assert cola == []
    r = await client.get("/api/casos/00000000-0000-0000-0000-000000000000/parecidos")
    assert r.status_code == 404


async def test_risk_agent_receives_similar_cases(institucion, monkeypatch):
    base, otros = await _con_desenlaces(institucion)
    vistos = []

    async def fake(sistema, usuario, esquema, *, contexto=None, **_):
        vistos.append(usuario)
        return llm.Resultado(None, 1, 1, "no validó")

    monkeypatch.setattr(llm, "completar_json", fake)
    async with SessionLocal() as s:
        p = await riesgo_agent.evaluar_riesgo(s, base.id)
    assert p is not None
    assert otros[0].codigo in vistos[0] and "resuelto" in vistos[0]


async def test_entidad_sees_only_visible_cases_and_no_lessons(
    client, make_user, institucion, llm_falso, cola
):
    base, otros = await _con_desenlaces(institucion)
    async with SessionLocal() as s:
        ent = Entidad(nombre="Unidad X", nivel=Alcance.nacional, origen=Origen.manual)
        s.add(ent)
        await s.flush()
        for caso in (base, otros[0]):  # the unit is assigned to the base case and one similar
            await s.execute(
                update(Demanda)
                .where(Demanda.caso_id == caso.id)
                .values(entidad_responsable_id=ent.id)
            )
        await s.commit()
    await login(client, (await make_user(Rol.entidad, entidad_id=ent.id)).email)
    d = (await client.get(f"/api/casos/{base.id}/parecidos")).json()
    assert [c["codigo"] for c in d["casos"]] == [otros[0].codigo]
    assert (d["total"], d["lecciones"]) == (1, None)
    assert cola == []


async def test_lessons_task_is_queued_once_per_huella(client, make_user, institucion, cola):
    base, _ = await _con_desenlaces(institucion)
    await login(client, (await make_user(Rol.analista)).email)
    for _ in range(3):
        d = (await client.get(f"/api/casos/{base.id}/parecidos")).json()
        assert d["estado"] == "generando"
    assert cola == [str(base.id)]


async def test_risk_agent_survives_failing_similar_search(institucion, monkeypatch):
    base, _ = await _con_desenlaces(institucion)

    async def roto(session, caso):
        raise RuntimeError("db")

    async def fake(sistema, usuario, esquema, *, contexto=None, **_):
        return llm.Resultado(None, 1, 1, "no validó")

    monkeypatch.setattr(riesgo_agent, "buscar_parecidos", roto)
    monkeypatch.setattr(llm, "completar_json", fake)
    async with SessionLocal() as s:
        assert await riesgo_agent.evaluar_riesgo(s, base.id) is not None
