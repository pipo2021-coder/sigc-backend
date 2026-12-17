"""/api/conocimiento: cited items, corrections and re-research of research cards (B2-43)."""

import asyncio
import uuid
from datetime import UTC, datetime

from sqlalchemy import select

from app.agents import llm
from app.agents.investigador import agent as investigador
from app.agents.investigador import tasks
from app.agents.investigador.schema import Respuesta
from app.api import conocimiento as api
from app.core.dates import ahora
from app.core.db import SessionLocal
from app.models import Auditoria, Cargo, CasoActor, Conocimiento, Demanda, Entidad, Persona
from app.models.base import Alcance, Calidad, Origen, Rol
from app.models.cargo import NivelCargo
from app.models.caso import RolActor
from app.services import conocimiento as memoria
from app.services.conocimiento import clave
from tests.conftest import login
from tests.test_actor_ficha import _nombre, _otra_institucion
from tests.test_actores_ranking import _caso, _org

ADMINISTRA = {"entidad": "SENASAG"}


async def _card(nombre, tipo, datos, **extra) -> Conocimiento:
    async with SessionLocal() as s:
        c = Conocimiento(
            tipo=tipo, nombre=nombre, clave=clave(nombre), origen=Origen.ia, estado="investigado",
            alias=[], datos=datos, fuentes=[{"titulo": "t", "url": "https://x.bo"}],
            campos_corregidos=[], intentos=1, confianza=0.8, resumen="Regula el riego.",
            investigado_at=datetime(2026, 11, 1, tzinfo=UTC), **extra,
        )  # fmt: skip
        s.add(c)
        await s.commit()
        return c


async def _punto(caso, numero, citas, por_que="Lo exige la norma."):
    async with SessionLocal() as s:
        s.add(Demanda(caso_id=caso.id, numero=numero, texto=f"Punto {numero}", por_que=por_que,
                      citas=citas, origen=Origen.ia))  # fmt: skip
        await s.commit()


async def _norma_citada(institucion):
    datos = {"numero": "2878", "administra": ADMINISTRA}
    norma = await _card(_nombre("Ley de Riego"), "norma", datos)
    caso = await _caso(institucion.id, [])
    await _punto(caso, 1, [str(norma.id)])
    await _punto(caso, 2, [str(norma.id), "no-uuid"])
    return norma, caso


async def _get(cid) -> Conocimiento:
    async with SessionLocal() as s:
        return await s.get(Conocimiento, cid)


async def test_cited_item_record_shows_visible_points(client, institucion, make_user):
    norma, caso = await _norma_citada(institucion)
    ajeno = await _caso((await _otra_institucion()).id, [])
    await _punto(ajeno, 1, [str(norma.id)])  # rule 8: never shown here
    await login(client, (await make_user(Rol.autoridad)).email)
    r = await client.get(f"/api/conocimiento/{norma.id}")
    assert r.status_code == 200, r.text
    d = r.json()
    assert d["id"] == str(norma.id) and d["nombre"] == norma.nombre and d["tipo"] == "norma"
    assert d["datos"] == {"numero": "2878"}
    assert d["administra"] == {**ADMINISTRA, "cargo_nombre": None, "entidad_nombre": None}
    assert d["resumen"] == "Regula el riego." and d["estado"] == "investigado"
    assert d["confianza"] == 0.8 and d["investigado_at"] and d["campos_corregidos"] == []
    assert d["fuentes"] == [{"titulo": "t", "url": "https://x.bo"}]
    caso_ref = {"id": str(caso.id), "codigo": caso.codigo, "titulo": "C"}
    assert d["puntos"] == [
        {"caso": caso_ref, "numero": 1, "texto": "Punto 1", "por_que": "Lo exige la norma."},
        {"caso": caso_ref, "numero": 2, "texto": "Punto 2", "por_que": "Lo exige la norma."},
    ]


async def test_cited_item_404_from_another_institution_and_for_actors(
    client, institucion, make_user
):
    norma, _ = await _norma_citada(institucion)
    org = await _org(_nombre("Federación Citada"))
    await _caso(institucion.id, [org])
    org_card = await _card(org.nombre_normalizado, "organizacion", {}, organizacion_id=org.id)
    sin_puntos = await _card(_nombre("Formulario 110"), "formulario", {})
    await login(client, (await make_user(Rol.analista)).email)
    for cid in (org_card.id, sin_puntos.id):
        r = await client.get(f"/api/conocimiento/{cid}")
        assert r.status_code == 404 and r.json()["detail"] == "Ficha no encontrada."
    otra = await _otra_institucion()
    await login(client, (await make_user(Rol.analista, institucion_id=otra.id)).email)
    assert (await client.get(f"/api/conocimiento/{norma.id}")).status_code == 404


async def test_cited_list_counts_cases_and_points(client, institucion, make_user):
    norma, _ = await _norma_citada(institucion)
    otro_caso = await _caso(institucion.id, [])
    await _punto(otro_caso, 1, [str(norma.id)])
    sistema = await _card(_nombre("Sistema SIRH"), "sistema", {})
    await _punto(otro_caso, 2, [str(sistema.id)])
    org = await _org(_nombre("Federación Lista"))
    org_card = await _card(org.nombre_normalizado, "organizacion", {}, organizacion_id=org.id)
    await _punto(otro_caso, 3, [str(org_card.id)])  # actors are not "cited items"
    ajeno = await _caso((await _otra_institucion()).id, [])
    await _punto(ajeno, 1, [str(sistema.id)])
    await _punto(ajeno, 2, [str(sistema.id)])
    await login(client, (await make_user(Rol.analista)).email)
    r = await client.get("/api/conocimiento/citados")
    assert r.status_code == 200, r.text
    filas = {f["id"]: f for f in r.json()}
    assert filas[str(norma.id)] == {
        "id": str(norma.id), "nombre": norma.nombre, "tipo": "norma", "casos": 2, "puntos": 3,
    }  # fmt: skip
    assert filas[str(sistema.id)]["casos"] == 1 and filas[str(sistema.id)]["puntos"] == 1
    assert str(org_card.id) not in filas
    orden = [f["id"] for f in r.json()]
    assert orden.index(str(norma.id)) < orden.index(str(sistema.id))


async def test_patch_corrects_audits_and_marks_fields(client, institucion, make_user):
    norma, _ = await _norma_citada(institucion)
    analista = await make_user(Rol.analista)
    await login(client, analista.email)
    r = await client.patch(
        f"/api/conocimiento/{norma.id}",
        json={"resumen": "Ley 2878 de riego.", "datos": {"numero": "Ley 2878"}},
    )
    assert r.status_code == 200, r.text
    d = r.json()
    assert d["resumen"] == "Ley 2878 de riego." and d["datos"] == {"numero": "Ley 2878"}
    assert d["campos_corregidos"] == ["numero", "resumen"]
    assert d["administra"] == {**ADMINISTRA, "cargo_nombre": None, "entidad_nombre": None}
    assert len(d["puntos"]) == 2
    c = await _get(norma.id)
    assert c.calidad == Calidad.validado
    async with SessionLocal() as s:
        a = await s.scalar(select(Auditoria).where(
            Auditoria.objeto_id == str(norma.id), Auditoria.accion == "actualizar"
        ))  # fmt: skip
    assert a is not None and a.usuario_id == analista.id
    assert a.despues["resumen"] == "Ley 2878 de riego."


async def test_patch_waits_for_a_research_commit_and_keeps_its_keys(client, institucion, make_user):
    norma, _ = await _norma_citada(institucion)
    await login(client, (await make_user(Rol.analista)).email)
    async with SessionLocal() as research:  # a research holds the row until it commits
        c = await research.get(Conocimiento, norma.id, with_for_update=True)
        patch = asyncio.create_task(
            client.patch(f"/api/conocimiento/{norma.id}", json={"datos": {"numero": "2879"}})
        )
        await asyncio.sleep(1)  # the correction is now waiting on the row
        c.datos = {**c.datos, "vigencia": "1999"}
        await research.commit()
    r = await asyncio.wait_for(patch, 10)
    assert r.status_code == 200, r.text
    datos = (await _get(norma.id)).datos
    assert datos["numero"] == "2879" and datos["vigencia"] == "1999"


async def test_patch_rejects_invalid_corrections(client, institucion, make_user):
    norma, _ = await _norma_citada(institucion)
    await login(client, (await make_user(Rol.analista)).email)
    for cuerpo in (
        {},
        {"datos": {"administra": "MDRyT"}},
        {"datos": {"inventado": "x"}},
        {"resumen": ""},
        {"datos": {"numero": ""}},
        {"resumen": "   "},
        {"datos": {"numero": " \t "}},
    ):
        r = await client.patch(f"/api/conocimiento/{norma.id}", json=cuerpo)
        assert r.status_code == 422, (cuerpo, r.text)
    assert (await _get(norma.id)).campos_corregidos == []


async def test_patch_person_card_only_role_fields(client, institucion, make_user):
    caso = await _caso(institucion.id, [])
    nombre = _nombre("Rosa Choque")
    async with SessionLocal() as s:
        p = Persona(nombre=nombre, nombre_normalizado=clave(nombre), origen=Origen.ia)
        s.add(p)
        await s.flush()
        s.add(CasoActor(caso_id=caso.id, persona_id=p.id, rol=RolActor.demandante))
        await s.commit()
    datos = {"cargo": "Ejecutiva", "representa": "FSUTC", "rol": "dirigente", "domicilio": "x"}
    card = await _card(nombre, "persona", datos, persona_id=p.id)
    await login(client, (await make_user(Rol.analista)).email)
    r = await client.patch(f"/api/conocimiento/{card.id}", json={"datos": {"domicilio": "y"}})
    assert r.status_code == 422
    r = await client.patch(f"/api/conocimiento/{card.id}", json={"datos": {"cargo": "Secretaria"}})
    assert r.status_code == 200, r.text
    f = r.json()  # the actor record's `ficha`
    assert f["id"] == str(card.id) and f["campos_corregidos"] == ["cargo"]
    assert f["datos"] == {"cargo": "Secretaria", "representa": "FSUTC", "rol": "dirigente"}
    a = (await client.get(f"/api/actores/{p.id}")).json()["ficha"]
    assert a["id"] == str(card.id) and a["campos_corregidos"] == ["cargo"]


async def test_authority_cannot_correct_or_reinvestigate(client, institucion, make_user):
    norma, _ = await _norma_citada(institucion)
    await login(client, (await make_user(Rol.autoridad)).email)
    r = await client.patch(f"/api/conocimiento/{norma.id}", json={"resumen": "Otro."})
    assert r.status_code == 403
    assert (await client.post(f"/api/conocimiento/{norma.id}/reinvestigar")).status_code == 403


async def test_reinvestigate_queues_and_rejects_twice(client, institucion, make_user, monkeypatch):
    norma, _ = await _norma_citada(institucion)
    await _poner(norma.id, "investigado", VENCE)
    cola = []
    _con_presupuesto(monkeypatch, cola)
    await login(client, (await make_user(Rol.analista)).email)
    r = await client.post(f"/api/conocimiento/{norma.id}/reinvestigar")
    assert r.status_code == 202 and r.json() == {"estado": "en_cola"}
    # the task gets the state to restore if it saves nothing
    assert cola == [(str(norma.id), "investigado", VENCE.isoformat())]
    assert (await _get(norma.id)).estado == "en_cola"
    r = await client.post(f"/api/conocimiento/{norma.id}/reinvestigar")
    assert r.status_code == 409 and r.json()["detail"] == "Ya está en cola para investigar."
    assert len(cola) == 1


async def test_reinvestigate_without_budget_queues_nothing(
    client, institucion, make_user, monkeypatch
):
    norma, _ = await _norma_citada(institucion)
    cola = []
    monkeypatch.setattr(tasks.reinvestigar, "delay", lambda *a: cola.append(a))

    async def agotado(session):
        return False

    monkeypatch.setattr(api, "investigador_habilitado", agotado)
    await login(client, (await make_user(Rol.analista)).email)
    r = await client.post(f"/api/conocimiento/{norma.id}/reinvestigar")
    assert r.status_code == 409 and r.json()["detail"] == "Se agotó el presupuesto de IA del mes."
    assert cola == [] and (await _get(norma.id)).estado == "investigado"


VENCE = datetime(2027, 5, 1, tzinfo=UTC)


async def _poner(card_id, estado, vence):
    async with SessionLocal() as s:
        c = await s.get(Conocimiento, card_id)
        c.estado, c.vence_at = estado, vence
        await s.commit()


async def _en_cola(card_id):
    await _poner(card_id, "en_cola", datetime(2026, 1, 1, tzinfo=UTC))


def _sin_presupuesto(valor):
    async def habilitado(session):
        return valor

    return habilitado


async def test_task_researches_one_card_and_keeps_corrections(institucion, make_user, monkeypatch):
    norma, _ = await _norma_citada(institucion)
    analista = await make_user(Rol.analista)
    async with SessionLocal() as s:
        await memoria.corregir(s, norma.id, {"resumen": "Corregido a mano."}, analista)
        await s.commit()
    await _en_cola(norma.id)
    mensajes = []

    async def web(sistema, texto, esquema, **kw):
        mensajes.append(texto)
        ficha = {"nombre": norma.nombre, "tipo": "norma", "resumen": "Nuevo resumen.",
                 "datos": {"numero": "2878", "vigencia": "1999"}, "confianza": 0.5}  # fmt: skip
        return llm.Resultado(Respuesta.model_validate({"fichas": [ficha]}), 1, 10)

    monkeypatch.setattr(llm, "completar_json", web)
    monkeypatch.setattr(investigador, "investigador_habilitado", _sin_presupuesto(True))
    monkeypatch.setattr(tasks, "investigador_habilitado", _sin_presupuesto(True))
    async with SessionLocal() as s:
        await tasks.reinvestigar_ficha(s, norma.id)
    c = await _get(norma.id)
    assert len(mensajes) == 1 and norma.nombre in mensajes[0]
    assert c.estado == "investigado" and c.vence_at > datetime(2026, 11, 1, tzinfo=UTC)
    assert c.resumen == "Corregido a mano." and c.datos["vigencia"] == "1999"


async def test_task_that_saves_nothing_restores_state_and_expiry(institucion, monkeypatch):
    norma, _ = await _norma_citada(institucion)
    await _en_cola(norma.id)
    monkeypatch.setattr(tasks, "investigador_habilitado", _sin_presupuesto(False))
    async with SessionLocal() as s:
        await tasks.reinvestigar_ficha(s, norma.id, "investigado", VENCE)
    c = await _get(norma.id)
    assert c.estado == "investigado" and c.vence_at == VENCE


async def test_task_call_failure_leaves_pending(institucion, monkeypatch):
    norma, _ = await _norma_citada(institucion)

    async def falla(*a, **kw):
        raise ConnectionError("sin internet")

    monkeypatch.setattr(llm, "completar_json", falla)
    monkeypatch.setattr(investigador, "investigador_habilitado", _sin_presupuesto(True))
    monkeypatch.setattr(tasks, "investigador_habilitado", _sin_presupuesto(True))
    await _en_cola(norma.id)
    async with SessionLocal() as s:
        await tasks.reinvestigar_ficha(s, norma.id, "investigado", VENCE)
    assert (await _get(norma.id)).estado == "pendiente"


async def test_task_marks_the_card_investigating_during_the_call(institucion, monkeypatch):
    norma, _ = await _norma_citada(institucion)
    await _en_cola(norma.id)
    vistos = []

    async def web(sistema, texto, esquema, **kw):
        vistos.append((await _get(norma.id)).estado)  # committed before the paid call
        return llm.Resultado(None, 0, 0, "x")

    monkeypatch.setattr(llm, "completar_json", web)
    monkeypatch.setattr(investigador, "investigador_habilitado", _sin_presupuesto(True))
    monkeypatch.setattr(tasks, "investigador_habilitado", _sin_presupuesto(True))
    async with SessionLocal() as s:
        await tasks.reinvestigar_ficha(s, norma.id)
    assert vistos == ["investigando"]
    async with SessionLocal() as s:  # a second run of the same queued task spends nothing
        await tasks.reinvestigar_ficha(s, norma.id)
    assert len(vistos) == 1


async def test_task_skips_a_card_locked_by_another_run(institucion, monkeypatch):
    norma, _ = await _norma_citada(institucion)
    await _en_cola(norma.id)
    llamadas = []

    async def web(*a, **kw):
        llamadas.append(1)

    monkeypatch.setattr(llm, "completar_json", web)
    monkeypatch.setattr(tasks, "investigador_habilitado", _sin_presupuesto(True))
    async with SessionLocal() as dueno:
        await dueno.get(Conocimiento, norma.id, with_for_update=True)
        async with SessionLocal() as s:  # a run that waited on the lock would hang: fail instead
            await asyncio.wait_for(tasks.reinvestigar_ficha(s, norma.id), 10)
        await dueno.rollback()
    assert llamadas == [] and (await _get(norma.id)).estado == "en_cola"


async def test_correction_made_during_the_call_survives(institucion, make_user, monkeypatch):
    norma, _ = await _norma_citada(institucion)
    analista = await make_user(Rol.analista)
    await _en_cola(norma.id)

    async def web(sistema, texto, esquema, **kw):
        async with SessionLocal() as otra:  # the analyst corrects while the web call runs
            await memoria.corregir(otra, norma.id, {"numero": "2879"}, analista)
            await otra.commit()
        ficha = {"nombre": norma.nombre, "tipo": "norma", "resumen": "Nuevo resumen.",
                 "datos": {"numero": "9999", "vigencia": "1999"}, "confianza": 0.5}  # fmt: skip
        return llm.Resultado(Respuesta.model_validate({"fichas": [ficha]}), 1, 10)

    monkeypatch.setattr(llm, "completar_json", web)
    monkeypatch.setattr(investigador, "investigador_habilitado", _sin_presupuesto(True))
    monkeypatch.setattr(tasks, "investigador_habilitado", _sin_presupuesto(True))
    async with SessionLocal() as s:
        await tasks.reinvestigar_ficha(s, norma.id)
    c = await _get(norma.id)
    assert c.estado == "investigado" and c.datos["vigencia"] == "1999"
    assert c.datos["numero"] == "2879" and "numero" in c.campos_corregidos


async def test_task_ignores_a_card_not_queued(institucion, monkeypatch):
    norma, _ = await _norma_citada(institucion)
    llamadas = []

    async def web(*a, **kw):
        llamadas.append(1)

    monkeypatch.setattr(llm, "completar_json", web)
    monkeypatch.setattr(tasks, "investigador_habilitado", _sin_presupuesto(True))
    async with SessionLocal() as s:
        await tasks.reinvestigar_ficha(s, norma.id)
    assert llamadas == [] and (await _get(norma.id)).estado == "investigado"


async def test_cited_item_names_the_post_that_applies_it(client, institucion, make_user):
    """The authority cannot read /api/cargos, so the post's name comes resolved (B2-43)."""
    async with SessionLocal() as s:
        cargo = Cargo(nombre="Dirección de Riego", nivel=NivelCargo.direccion,
                      institucion_id=institucion.id)  # fmt: skip
        s.add(cargo)
        await s.commit()
    datos = {"numero": "2878", "administra": {"cargo_id": str(cargo.id)}}
    norma = await _card(_nombre("Ley de Aguas"), "norma", datos)
    await _punto(await _caso(institucion.id, []), 1, [str(norma.id)])
    await login(client, (await make_user(Rol.autoridad)).email)
    r = await client.get(f"/api/conocimiento/{norma.id}")
    assert r.status_code == 200, r.text
    assert r.json()["administra"] == {
        "cargo_id": str(cargo.id),
        "cargo_nombre": "Dirección de Riego",
        "entidad_nombre": None,
    }


async def test_cited_item_names_the_entity_that_applies_it(client, institucion, make_user):
    sigla = "URD" + uuid.uuid4().hex[:6].upper()
    async with SessionLocal() as s:
        for padre, nombre in ((institucion.id, "Unidad de Riego"), (None, "Otra con esa sigla")):
            s.add(Entidad(nombre=nombre, sigla=sigla, nivel=Alcance.nacional, padre_id=padre,
                          bajo_tuicion=True, origen=Origen.manual))  # fmt: skip
        await s.commit()
    norma = await _card(_nombre("Ley Forestal"), "norma", {"administra": {"entidad_sigla": sigla}})
    await _punto(await _caso(institucion.id, []), 1, [str(norma.id)])
    await login(client, (await make_user(Rol.autoridad)).email)
    r = await client.get(f"/api/conocimiento/{norma.id}")
    assert r.status_code == 200, r.text
    assert r.json()["administra"] == {
        "entidad_sigla": sigla,
        "cargo_nombre": None,
        "entidad_nombre": "Unidad de Riego",
    }


async def test_patch_and_reinvestigate_404_for_a_card_of_another_institution(
    client, institucion, make_user, monkeypatch
):
    norma = await _card(_nombre("Ley Ajena"), "norma", {"numero": "1"})
    await _punto(await _caso((await _otra_institucion()).id, []), 1, [str(norma.id)])
    cola = []
    _con_presupuesto(monkeypatch, cola)
    await login(client, (await make_user(Rol.analista)).email)
    r = await client.patch(f"/api/conocimiento/{norma.id}", json={"resumen": "Otro."})
    assert r.status_code == 404
    assert (await client.post(f"/api/conocimiento/{norma.id}/reinvestigar")).status_code == 404
    assert cola == [] and (await _get(norma.id)).resumen == "Regula el riego."


def _con_presupuesto(monkeypatch, cola):
    monkeypatch.setattr(tasks.reinvestigar, "delay", lambda *a: cola.append(a))
    monkeypatch.setattr(api, "investigador_habilitado", _sin_presupuesto(True))


async def test_stale_queued_card_can_be_queued_again(client, institucion, make_user, monkeypatch):
    norma, _ = await _norma_citada(institucion)
    await _en_cola(norma.id)  # queued long ago: the worker lost it
    cola = []
    _con_presupuesto(monkeypatch, cola)
    await login(client, (await make_user(Rol.analista)).email)
    r = await client.post(f"/api/conocimiento/{norma.id}/reinvestigar")
    assert r.status_code == 202, r.text
    assert cola == [(str(norma.id), "pendiente", None)]  # what it was before is lost


async def test_investigating_card_rejects_a_new_request_until_stale(
    client, institucion, make_user, monkeypatch
):
    norma, _ = await _norma_citada(institucion)
    await _poner(norma.id, "investigando", ahora())
    cola = []
    _con_presupuesto(monkeypatch, cola)
    await login(client, (await make_user(Rol.analista)).email)
    r = await client.post(f"/api/conocimiento/{norma.id}/reinvestigar")
    assert r.status_code == 409 and r.json()["detail"] == "Ya está en cola para investigar."
    await _poner(norma.id, "investigando", datetime(2026, 1, 1, tzinfo=UTC))
    assert (await client.post(f"/api/conocimiento/{norma.id}/reinvestigar")).status_code == 202
    assert len(cola) == 1


async def test_enqueue_failure_restores_state_and_answers_503(
    client, institucion, make_user, monkeypatch
):
    norma, _ = await _norma_citada(institucion)

    def caido(*a):
        raise ConnectionError("broker caído")

    monkeypatch.setattr(tasks.reinvestigar, "delay", caido)
    monkeypatch.setattr(api, "investigador_habilitado", _sin_presupuesto(True))
    await login(client, (await make_user(Rol.analista)).email)
    r = await client.post(f"/api/conocimiento/{norma.id}/reinvestigar")
    assert r.status_code == 503
    assert r.json()["detail"] == "No se pudo encolar la investigación; intente de nuevo."
    assert (await _get(norma.id)).estado == "investigado"


async def test_fully_corrected_card_is_not_queued(client, institucion, make_user, monkeypatch):
    norma, _ = await _norma_citada(institucion)
    async with SessionLocal() as s:
        c = await s.get(Conocimiento, norma.id)
        c.campos_corregidos = ["administra", "numero"]
        await s.commit()
    cola = []
    _con_presupuesto(monkeypatch, cola)
    await login(client, (await make_user(Rol.analista)).email)
    r = await client.post(f"/api/conocimiento/{norma.id}/reinvestigar")
    assert r.status_code == 409
    assert r.json()["detail"] == (
        "Todos los datos fueron corregidos a mano; no hay nada que volver a investigar."
    )
    assert cola == [] and (await _get(norma.id)).estado == "investigado"


async def test_task_error_rolls_back_and_restores_state(institucion, monkeypatch):
    norma, _ = await _norma_citada(institucion)
    await _en_cola(norma.id)

    async def roto(session, items, institucion_id):
        c = await session.get(Conocimiento, norma.id)
        c.resumen = "a medias"  # must not survive the rollback
        await session.flush()
        raise RuntimeError("guardar_investigacion falló")

    monkeypatch.setattr(investigador, "investigar", roto)
    monkeypatch.setattr(tasks, "investigador_habilitado", _sin_presupuesto(True))
    async with SessionLocal() as s:
        await tasks.reinvestigar_ficha(s, norma.id, "investigado", VENCE)
    c = await _get(norma.id)
    assert c.estado == "investigado" and c.vence_at == VENCE
    assert c.resumen == "Regula el riego."
