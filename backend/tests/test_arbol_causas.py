import uuid

import pytest
from pydantic import ValidationError

from app.agents import llm
from app.agents.arbol_causas import agent, tasks
from app.agents.arbol_causas.schema import ArbolCausas
from app.core.db import SessionLocal
from app.models import Caso, Propuesta
from app.models.base import Alcance, Origen
from app.models.caso import TipoOrigen
from app.models.propuesta import EstadoPropuesta
from app.services.propuestas import RevisionError, revisar, validar_correccion
from tests.conftest import codigo_caso, login

CITA1 = "falta de agua potable desde hace años"
CITA2 = "cierre de la planta por el Estado"


def _salida(*causas, confianza=0.8):
    return {
        "problema": "Comunidad sin agua",
        "causas": [{"texto": t, "tipo": tipo, "cita": c} for t, tipo, c in causas],
        "confianza": confianza,
    }


BUENA = _salida(
    ("Abandono histórico del servicio", "estructural", CITA1),
    ("El Estado cerró la planta", "inmediata", CITA2),
)


@pytest.fixture
def llm_falso(monkeypatch):
    def usar(datos):
        async def fake(sistema, usuario, esquema, *, contexto=None, **_):
            try:
                return llm.Resultado(esquema.model_validate(datos), 1, 10)
            except ValidationError:
                return llm.Resultado(None, 2, 10, "no validó")

        monkeypatch.setattr(llm, "completar_json", fake)

    return usar


async def _caso(institucion) -> Caso:
    async with SessionLocal() as s:
        caso = Caso(
            id=uuid.uuid4(),
            codigo=codigo_caso(),
            tipo_origen=TipoOrigen.pliego,
            titulo="Conflicto por agua",
            descripcion=f"{CITA1.capitalize()} y {CITA2}.",
            estado="acuerdo",
            alcance=Alcance.departamental,
            institucion_propietaria_id=institucion.id,
            origen=Origen.manual,
        )
        s.add(caso)
        await s.commit()
        return caso


async def _proponer(caso_id):
    async with SessionLocal() as s:
        return await agent.proponer_arbol(s, caso_id)


@pytest.fixture
def sin_auto(monkeypatch):
    """The review path (apply with a correction) stays in the service: test it on a pending one."""

    async def nada(session, p):
        return False

    monkeypatch.setattr(agent.aprobacion_automatica, "intentar", nada)


async def _arbol(caso_id):
    async with SessionLocal() as s:
        return (await s.get(Caso, caso_id, populate_existing=True)).arbol_causas


def test_schema_needs_one_to_eight_causes():
    with pytest.raises(ValidationError):
        ArbolCausas.model_validate(_salida())
    with pytest.raises(ValidationError):
        ArbolCausas.model_validate(_salida(*[("c", "inmediata", "x")] * 9))
    with pytest.raises(ValidationError):  # closed catalog (rule 4)
        ArbolCausas.model_validate(_salida(("c", "otra", "x")))


async def test_proposal_has_content_and_drops_uncited_causes(institucion, llm_falso):
    llm_falso(
        _salida(
            ("Abandono histórico", "estructural", CITA1),
            ("Inventada", "inmediata", "una frase que el expediente no dice"),
        )
    )
    caso = await _caso(institucion)
    p = await _proponer(caso.id)
    assert (p.agente, p.objeto_tipo, p.objeto_id) == ("arbol_causas", "arbol_causas_caso", caso.id)
    assert p.version_prompt == agent.PROMPT_VERSION
    assert p.contenido["problema"] == "Comunidad sin agua"
    assert [c["texto"] for c in p.contenido["causas"]] == ["Abandono histórico"]
    assert p.contenido["descartadas"] == 1


async def test_the_tree_lands_on_the_case_without_approval(institucion, llm_falso):
    # Álvaro 05/11/2026: a complement of the ficha, never one more thing to approve.
    llm_falso(BUENA)
    caso = await _caso(institucion)
    p = await _proponer(caso.id)
    async with SessionLocal() as s:
        p = await s.get(Propuesta, p.id)
        assert p.estado == EstadoPropuesta.aprobada and p.aprobada_por_sistema
    a = await _arbol(caso.id)
    assert a["problema"] == "Comunidad sin agua" and len(a["causas"]) == 2


async def test_no_cited_cause_goes_to_review(institucion, llm_falso):
    llm_falso(_salida(("Inventada", "inmediata", "nada de esto está escrito")))
    p = await _proponer((await _caso(institucion)).id)
    assert p.estado == EstadoPropuesta.requiere_revision and "causas" not in p.contenido


async def test_invalid_output_goes_to_review(institucion, llm_falso):
    llm_falso({"problema": ""})
    p = await _proponer((await _caso(institucion)).id)
    assert p.estado == EstadoPropuesta.requiere_revision


async def test_a_second_run_replaces_the_tree(institucion, llm_falso):
    llm_falso(BUENA)
    caso = await _caso(institucion)
    await _proponer(caso.id)
    llm_falso(_salida(("Solo una causa", "inmediata", CITA2)))
    assert await _proponer(caso.id) is not None
    assert [c["texto"] for c in (await _arbol(caso.id))["causas"]] == ["Solo una causa"]


async def test_a_failed_run_does_not_block_the_next(institucion, llm_falso):
    llm_falso({"problema": ""})
    caso = await _caso(institucion)
    await _proponer(caso.id)
    llm_falso(BUENA)
    assert await _proponer(caso.id) is not None and await _arbol(caso.id)


async def test_approval_stores_the_tree_on_the_case(institucion, llm_falso, make_user, sin_auto):
    llm_falso(BUENA)
    caso = await _caso(institucion)
    p = await _proponer(caso.id)
    user = await make_user()
    async with SessionLocal() as s:
        await revisar(s, p.id, user, EstadoPropuesta.aprobada)
    a = await _arbol(caso.id)
    assert a["problema"] == "Comunidad sin agua" and len(a["causas"]) == 2
    assert a["causas"][0]["cita"] == CITA1
    assert (a["propuesta_id"], a["aprobado_por"]) == (str(p.id), str(user.id))
    assert a["fecha"]


async def test_correction_edits_and_removes(institucion, llm_falso, make_user, sin_auto):
    llm_falso(BUENA)
    caso = await _caso(institucion)
    p = await _proponer(caso.id)
    corr = {
        "problema": "Sin agua en la comunidad",
        "causas": [{"indice": 1, "texto": "Cierre de la planta", "tipo": "estructural"}],
    }
    async with SessionLocal() as s:
        await revisar(s, p.id, await make_user(), EstadoPropuesta.corregida, corr, "ajuste")
    a = await _arbol(caso.id)
    assert a["problema"] == "Sin agua en la comunidad"
    (c,) = a["causas"]  # cause 0 removed
    assert (c["texto"], c["tipo"], c["cita"]) == ("Cierre de la planta", "estructural", CITA2)


async def test_correction_cannot_add_or_point_outside(institucion, llm_falso, make_user, sin_auto):
    for malo in ({}, {"causas": [{"indice": 0}, {"indice": 0}]}, {"causas": [{"texto": "nueva"}]}):
        with pytest.raises(RevisionError):
            validar_correccion("arbol_causas_caso", malo)
    llm_falso(BUENA)
    p = await _proponer((await _caso(institucion)).id)
    async with SessionLocal() as s:
        with pytest.raises(RevisionError):
            await revisar(
                s, p.id, await make_user(), EstadoPropuesta.corregida,
                {"causas": [{"indice": 5, "texto": "x"}]}, "x",
            )  # fmt: skip


async def test_endpoint_enqueues_and_blocks_a_second_one(
    client, institucion, make_user, llm_falso, monkeypatch
):
    cola = []
    monkeypatch.setattr(tasks.generar, "delay", lambda i: cola.append(i))
    caso = await _caso(institucion)
    u = await make_user()
    await login(client, u.email)
    r = await client.post(f"/api/casos/{caso.id}/arbol-causas")
    assert r.status_code == 202 and cola == [str(caso.id)]
    llm_falso(BUENA)
    await _proponer(caso.id)
    ficha = (await client.get(f"/api/casos/{caso.id}")).json()
    assert ficha["arbol_causas_pendiente"] is False and ficha["arbol_causas"]["problema"]
    # it can be generated again (the case grew): no approval stands in the way
    assert (await client.post(f"/api/casos/{caso.id}/arbol-causas")).status_code == 202


async def test_ficha_returns_the_approved_tree(client, institucion, make_user, llm_falso):
    llm_falso(BUENA)
    caso = await _caso(institucion)
    await _proponer(caso.id)
    u = await make_user()
    await login(client, u.email)
    ficha = (await client.get(f"/api/casos/{caso.id}")).json()
    assert ficha["arbol_causas_pendiente"] is False
    assert ficha["arbol_causas"]["problema"] == "Comunidad sin agua"


async def test_other_institution_gets_404(client, institucion, make_user, monkeypatch):
    from app.models import Entidad

    monkeypatch.setattr(tasks.generar, "delay", lambda i: None)
    caso = await _caso(institucion)
    async with SessionLocal() as s:
        otra = Entidad(
            nombre=f"Otra {uuid.uuid4().hex[:6]}", nivel=Alcance.nacional, origen=Origen.manual
        )
        s.add(otra)
        await s.commit()
    u = await make_user(institucion_id=otra.id)
    await login(client, u.email)
    assert (await client.post(f"/api/casos/{caso.id}/arbol-causas")).status_code == 404


async def test_reader_cannot_generate(client, institucion, make_user):
    from app.models.base import Rol

    caso = await _caso(institucion)
    await login(client, (await make_user(Rol.autoridad)).email)
    assert (await client.post(f"/api/casos/{caso.id}/arbol-causas")).status_code == 403


async def test_only_a_waiting_tree_reaches_validacion(client, institucion, make_user, llm_falso):
    llm_falso(BUENA)
    aplicado = await _proponer((await _caso(institucion)).id)
    llm_falso({"problema": ""})
    espera = await _proponer((await _caso(institucion)).id)
    await login(client, (await make_user(institucion_id=institucion.id)).email)
    params = {"tipo": "arbol_causas_caso", "por_revisar": True, "limit": 200}
    lista = (await client.get("/api/propuestas", params=params)).json()
    assert str(espera.id) in str(lista) and str(aplicado.id) not in str(lista)
    assert (await client.get(f"/api/propuestas/{espera.id}")).status_code == 200


def test_task_registered_in_celery():
    from app.workers.celery_app import celery_app

    assert "app.agents.arbol_causas.tasks" in celery_app.conf.include


async def test_always_applied_never_batch():
    from app.services.propuestas import LOTE_TIPOS

    assert "arbol_causas_caso" not in LOTE_TIPOS


async def test_cases_without_a_tree_are_picked_once_a_week(institucion, llm_falso):
    sin, con, cerrado, fallido = [await _caso(institucion) for _ in range(4)]
    llm_falso(BUENA)
    await _proponer(con.id)
    llm_falso({"problema": ""})
    await _proponer(fallido.id)  # failed today: retried next week, not every run
    async with SessionLocal() as s:
        (await s.get(Caso, cerrado.id)).estado = "cerrado"
        await s.commit()
        elegidos = set(await agent.casos_sin_arbol(s, limite=10_000))
    assert sin.id in elegidos
    assert not {con.id, cerrado.id, fallido.id} & elegidos


async def test_reader_gets_the_tree_with_contacts_stripped(client, institucion, make_user):
    from app.models.base import Rol

    caso = await _caso(institucion)
    arbol = {
        "problema": "Llame al 71234567",
        "causas": [
            {"texto": "Escriba a juan@correo.bo", "tipo": "inmediata", "cita": "tel 70012345 ok"}
        ],
    }
    async with SessionLocal() as s:
        (await s.get(Caso, caso.id)).arbol_causas = arbol
        await s.commit()
    await login(client, (await make_user(Rol.autoridad)).email)
    f = (await client.get(f"/api/casos/{caso.id}")).json()
    dump = str(f["arbol_causas"])
    assert f["arbol_causas"]["causas"][0]["tipo"] == "inmediata"
    assert all(x not in dump for x in ("71234567", "juan@correo.bo", "70012345"))
    assert f["arbol_causas_pendiente"] is False
    await login(client, (await make_user()).email)
    f = (await client.get(f"/api/casos/{caso.id}")).json()
    assert f["arbol_causas"] == arbol  # whoever sees contacts gets it as is
    await login(client, (await make_user(Rol.admin)).email)
    f = (await client.get(f"/api/casos/{caso.id}")).json()  # admin sees contacts since 04/11/2026
    assert f["arbol_causas"] == arbol


async def test_other_institution_cannot_see_the_proposal(client, institucion, make_user, llm_falso):
    from app.models import Entidad

    llm_falso(BUENA)
    p = await _proponer((await _caso(institucion)).id)
    async with SessionLocal() as s:
        otra = Entidad(
            nombre=f"Otra {uuid.uuid4().hex[:6]}", nivel=Alcance.nacional, origen=Origen.manual
        )
        s.add(otra)
        await s.commit()
    await login(client, (await make_user(institucion_id=otra.id)).email)
    assert (await client.get(f"/api/propuestas/{p.id}")).status_code == 404
    lista = (await client.get("/api/propuestas", params={"limit": 200})).json()
    assert str(p.id) not in str(lista)


async def test_model_exception_goes_to_review(institucion, monkeypatch):
    async def cae(*a, **k):
        raise RuntimeError("proveedor caído")

    monkeypatch.setattr(llm, "completar_json", cae)
    p = await _proponer((await _caso(institucion)).id)
    assert p.estado == EstadoPropuesta.requiere_revision
    assert p.justificacion == "Error del modelo"


async def test_a_provider_outage_is_retried_within_the_hour_not_next_week(institucion):
    # Pruebas 05/11/2026: six trees failed together with InternalServerError (intentos 0) and the
    # cases would have waited a week, past the demo.
    from datetime import timedelta

    from app.core.dates import ahora
    from app.models import Propuesta
    from app.models.propuesta import EstadoPropuesta

    viejo, nuevo = await _caso(institucion), await _caso(institucion)
    async with SessionLocal() as s:
        for caso, hace in ((viejo, timedelta(hours=2)), (nuevo, timedelta(minutes=10))):
            s.add(Propuesta(
                agente=agent.AGENTE, version_prompt=agent.PROMPT_VERSION, objeto_tipo=agent.OBJETO,
                objeto_id=caso.id, justificacion="Error del modelo",
                contenido={"error": "InternalServerError", "intentos": 0, "tokens": 0},
                estado=EstadoPropuesta.requiere_revision, created_at=ahora() - hace,
            ))  # fmt: skip
        await s.commit()
        elegidos = set(await agent.casos_sin_arbol(s, limite=10_000))
    assert viejo.id in elegidos and nuevo.id not in elegidos


async def test_a_new_attempt_closes_the_failed_one_so_validacion_is_not_left_with_it(
    institucion, llm_falso
):
    from app.models import Propuesta
    from app.models.propuesta import EstadoPropuesta

    caso = await _caso(institucion)
    async with SessionLocal() as s:
        viejo = Propuesta(
            agente=agent.AGENTE, version_prompt=agent.PROMPT_VERSION, objeto_tipo=agent.OBJETO,
            objeto_id=caso.id, justificacion="Error del modelo",
            contenido={"error": "InternalServerError", "intentos": 0, "tokens": 0},
            estado=EstadoPropuesta.requiere_revision,
        )  # fmt: skip
        s.add(viejo)
        await s.commit()
    llm_falso(BUENA)
    nuevo = await _proponer(caso.id)
    async with SessionLocal() as s:
        v = await s.get(Propuesta, viejo.id)
    assert nuevo.id != viejo.id
    assert v.estado == EstadoPropuesta.rechazada and "nuevo intento" in v.motivo


async def test_invalid_or_uncited_output_waits_for_a_person(institucion, llm_falso):
    from tests.test_aprobacion_automatica import espera_salida_invalida

    llm_falso({"problema": ""})
    await espera_salida_invalida((await _proponer((await _caso(institucion)).id)).id)
    llm_falso(_salida(("Inventada", "inmediata", "nada de esto está escrito")))
    await espera_salida_invalida((await _proponer((await _caso(institucion)).id)).id)
