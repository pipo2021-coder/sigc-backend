"""B2-16 / B2-36 / B2-40: the cause tree's mark, Confirmar and Corregir; what the ficha promises
about a tree still to come; the project reading closed to the entity."""

import uuid

import pytest
from sqlalchemy import select, update

from app.core.db import SessionLocal
from app.models import (
    Auditoria,
    Caso,
    Demanda,
    Entidad,
    Etiqueta,
    MuestraRevision,
    Propuesta,
    Seguimiento,
    Usuario,
)
from app.models.aprendizaje import FuenteEtiqueta
from app.models.base import Alcance, Origen, Rol
from app.models.propuesta import EstadoPropuesta
from app.services import aprobacion_automatica as aa
from app.services import lectura_proyectos as lp
from tests.conftest import login
from tests.test_arbol_causas import CITA1, CITA2, _caso
from tests.test_b2_riesgo import _nombrado, encendida
from tests.test_lectura_proyectos import cola  # noqa: F401 (fixture: no Redis, no Celery)
from tests.test_riesgo_automatico import _Siempre

ARBOL = {
    "problema": "Comunidad sin agua",
    "causas": [
        {"texto": "Abandono histórico del servicio", "tipo": "estructural", "cita": CITA1},
        {"texto": "El Estado cerró la planta", "tipo": "inmediata", "cita": CITA2},
    ],
}
NO_APLICADA = "La propuesta no está aplicada."


@pytest.fixture(autouse=True)
async def _arbol_encendido():
    async with encendida("arbol_causas", "arbol_causas_caso"):
        yield


async def _propuesta(caso):
    """A pending tree, flushed in an open session the caller closes."""
    s = SessionLocal()
    p = Propuesta(
        agente="arbol_causas", objeto_tipo="arbol_causas_caso", objeto_id=caso.id,
        version_prompt="prompt_v1", contenido=dict(ARBOL), confianza=0.8,
        estado=EstadoPropuesta.pendiente,
    )  # fmt: skip
    s.add(p)
    await s.flush()
    return p, s


async def _aplicada(caso) -> Propuesta:
    """A tree the system applied, drawn into the sample."""
    p, s = await _propuesta(caso)
    async with s:
        assert await aa.intentar(s, p, _Siempre())
        await s.commit()
        return p


async def _ficha(client, caso):
    r = await client.get(f"/api/casos/{caso.id}")
    assert r.status_code == 200, r.text
    return r.json()


async def _corregir(client, caso, body, pid=None):
    """Posts as the ficha does: with the id of the tree it showed (by default, the one in force)."""
    if pid is None:
        async with SessionLocal() as s:
            pid = ((await s.get(Caso, caso.id)).arbol_causas or {}).get("propuesta_id")
    pid = pid or str(uuid.uuid4())
    return await client.post(
        f"/api/casos/{caso.id}/arbol-causas/corregir", json={"propuesta_id": pid, **body}
    )


# --- B2-16: mark, Confirmar, Corregir ---


async def test_ficha_marks_the_tree_the_system_applied(client, institucion, make_user):
    caso = await _caso(institucion)
    p = await _aplicada(caso)
    analista = await _nombrado(make_user, "Ana Árbol")
    await login(client, analista.email)
    f = await _ficha(client, caso)
    assert f["arbol_aplicado_por_sistema"] is True
    assert (f["arbol_validado_por"], f["arbol_validado_at"]) == (None, None)
    assert f["arbol_propuesta_id"] == str(p.id) and f["arbol_causas"]["fecha"]

    await login(client, (await make_user(Rol.autoridad)).email)
    f = await _ficha(client, caso)
    assert f["arbol_aplicado_por_sistema"] is True
    assert f["arbol_propuesta_id"] is None  # only who may validate gets the id

    await login(client, analista.email)
    assert (await client.post(f"/api/propuestas/{p.id}/confirmar")).status_code == 200
    f = await _ficha(client, caso)
    assert f["arbol_aplicado_por_sistema"] is False
    assert f["arbol_validado_por"] == "Ana Árbol" and f["arbol_validado_at"]
    assert f["arbol_propuesta_id"] is None


async def test_a_tree_approved_in_validacion_says_who(client, institucion, make_user):
    caso = await _caso(institucion)
    p, s = await _propuesta(caso)
    async with s:
        await s.commit()
    analista = await _nombrado(make_user, "Vera Valida")
    await login(client, analista.email)
    assert (await client.post(f"/api/propuestas/{p.id}/aprobar")).status_code == 200
    f = await _ficha(client, caso)
    assert f["arbol_aplicado_por_sistema"] is False and f["arbol_propuesta_id"] is None
    assert f["arbol_validado_por"] == "Vera Valida"


async def test_correct_the_system_tree(client, institucion, make_user):
    caso = await _caso(institucion)
    p = await _aplicada(caso)
    analista = await _nombrado(make_user, "Coral Corrige")
    await login(client, analista.email)
    causas = [{"indice": 1, "texto": "Cerraron la planta"}]
    body = {"problema": "Sin agua potable", "causas": causas}
    r = await _corregir(client, caso, body)
    assert r.status_code == 200, r.text
    f = r.json()
    assert f["arbol_causas"]["problema"] == "Sin agua potable"
    (c,) = f["arbol_causas"]["causas"]  # cause 0 left out: removed
    assert (c["texto"], c["tipo"], c["cita"]) == ("Cerraron la planta", "inmediata", CITA2)
    assert f["arbol_aplicado_por_sistema"] is False and f["arbol_propuesta_id"] is None
    assert f["arbol_validado_por"] == "Coral Corrige" and f["arbol_validado_at"]
    async with SessionLocal() as s:
        q = await s.get(Propuesta, p.id)
        e = await s.scalar(select(Etiqueta).where(Etiqueta.propuesta_id == p.id))
        m = await s.get(MuestraRevision, p.id)
        k = await s.get(Caso, caso.id)
        auditada = await s.scalar(
            select(Auditoria).where(
                Auditoria.objeto_tipo == "caso", Auditoria.objeto_id == str(caso.id),
                Auditoria.accion == "actualizar", Auditoria.usuario_id == analista.id,
            )
        )  # fmt: skip
    assert (q.estado, q.revisor_id) == (EstadoPropuesta.corregida, analista.id)
    # the correction stays in the tree's schema (it feeds the agent's examples)
    assert q.correccion == {
        "problema": "Sin agua potable", "causas": [{"indice": 1, "texto": "Cerraron la planta"}]
    }  # fmt: skip
    assert (e.fuente, e.correcta) == (FuenteEtiqueta.analista, False)
    assert (m.revisada, m.acierto, m.revisor_id) == (True, False, analista.id)
    assert k.arbol_causas["aprobado_por"] == str(analista.id)
    assert auditada.despues["arbol_causas"]["problema"] == "Sin agua potable"
    r = await _corregir(client, caso, {"problema": "Otra vez"})
    assert (r.status_code, r.json()["detail"]) == (409, "Ya fue validado.")


async def test_correct_is_refused_where_it_must_be(client, institucion, make_user):
    caso = await _caso(institucion)
    await _aplicada(caso)
    await login(client, (await make_user(Rol.autoridad)).email)
    assert (await _corregir(client, caso, {"problema": "x"})).status_code == 403
    async with SessionLocal() as s:  # rule 8
        otra = Entidad(nombre=f"Otra {uuid.uuid4().hex[:6]}", nivel=Alcance.nacional,
                       origen=Origen.manual)  # fmt: skip
        s.add(otra)
        await s.commit()
    await login(client, (await make_user(Rol.analista, institucion_id=otra.id)).email)
    assert (await _corregir(client, caso, {"problema": "x"})).status_code == 404
    await login(client, (await make_user(Rol.analista)).email)
    assert (await _corregir(client, caso, {})).status_code == 422
    r = await _corregir(client, caso, {"causas": [{"indice": 7, "texto": "x"}]})
    assert r.status_code == 422
    sin = await _caso(institucion)
    r = await _corregir(client, sin, {"problema": "x"})
    assert (r.status_code, r.json()["detail"]) == (409, "El caso no tiene un árbol para corregir.")
    async with SessionLocal() as s:
        await s.execute(update(Caso).where(Caso.id == caso.id).values(estado="cerrado"))
        await s.commit()
    assert (await _corregir(client, caso, {"problema": "x"})).status_code == 409


async def test_a_corrected_tree_hides_contacts_from_readers(client, institucion, make_user):
    caso = await _caso(institucion)
    await _aplicada(caso)
    await login(client, (await make_user(Rol.analista)).email)
    r = await _corregir(client, caso, {"problema": "Llame al 71234567 o a juan@correo.bo"})
    assert r.status_code == 200, r.text
    await login(client, (await make_user(Rol.autoridad)).email)
    dump = str((await _ficha(client, caso))["arbol_causas"])
    assert "71234567" not in dump and "juan@correo.bo" not in dump


async def test_confirm_refuses_a_tree_no_longer_in_force(client, institucion, make_user):
    """Carry-over: a replaced or superseded tree is not «Ya fue validado.» but not applied."""
    caso = await _caso(institucion)
    vieja = await _aplicada(caso)
    await _aplicada(caso)  # «Generar de nuevo»: the new tree replaces it on the case
    await login(client, (await make_user(Rol.analista)).email)
    r = await client.post(f"/api/propuestas/{vieja.id}/confirmar")
    assert (r.status_code, r.json()["detail"]) == (409, NO_APLICADA)
    otro = await _caso(institucion)
    p = await _aplicada(otro)
    async with SessionLocal() as s:
        (await s.get(Propuesta, p.id)).estado = EstadoPropuesta.reemplazada
        await s.commit()
    r = await client.post(f"/api/propuestas/{p.id}/confirmar")
    assert (r.status_code, r.json()["detail"]) == (409, NO_APLICADA)


async def test_confirm_works_on_the_locked_fresh_row(institucion, make_user):
    """Carry-over: `confirmar_aplicado` decides on the row it locked, not on a stale copy."""
    caso = await _caso(institucion)
    p = await _aplicada(caso)
    analista = await make_user(Rol.analista)
    async with SessionLocal() as s:
        viejo = await s.get(Propuesta, p.id)
        async with SessionLocal() as otra:  # meanwhile someone else replaced it
            (await otra.get(Propuesta, p.id)).estado = EstadoPropuesta.reemplazada
            await otra.commit()
        s.expunge(viejo)  # a detached copy that still says `aprobada`
        with pytest.raises(aa.RevisionError) as e:
            await aa.confirmar_aplicado(s, viejo, await s.get(Usuario, analista.id))
    assert (e.value.status_code, e.value.detail) == (409, NO_APLICADA)


# --- B2-36: what the ficha promises ---


async def test_a_tree_waiting_for_a_person_is_en_validacion(client, institucion, make_user):
    caso = await _caso(institucion)
    p, s = await _propuesta(caso)  # the type switched off by quality: it waits in Validación
    async with s:
        await s.commit()
    await login(client, (await make_user(Rol.analista)).email)
    f = await _ficha(client, caso)
    assert f["arbol_causas_estado"] == "en_validacion"
    await login(client, (await make_user(Rol.autoridad)).email)
    assert (await _ficha(client, caso))["arbol_causas_estado"] is None  # no Validación for them


async def test_generando_only_when_the_sweep_will_make_it(client, institucion, make_user):
    activo, vigilancia, cerrado, con_arbol, fallido = [await _caso(institucion) for _ in range(5)]
    async with SessionLocal() as s:
        for c, estado in ((vigilancia, "vigilancia"), (cerrado, "cerrado")):
            (await s.get(Caso, c.id)).estado = estado
        s.add(
            Propuesta(
                agente="arbol_causas",
                objeto_tipo="arbol_causas_caso",
                objeto_id=fallido.id,
                version_prompt="prompt_v1",
                contenido={"error": "x", "intentos": 2},
                estado=EstadoPropuesta.requiere_revision,
            )
        )  # fmt: skip  (failed today: retried next week)
        await s.commit()
    await _aplicada(con_arbol)
    await login(client, (await make_user(Rol.autoridad)).email)
    estados = [
        (await _ficha(client, c))["arbol_causas_estado"]
        for c in (activo, vigilancia, cerrado, con_arbol, fallido)
    ]
    assert estados == ["generando", None, None, None, None]


# --- B2-40: the project reading ---


async def _lectura(caso, papel="negociacion"):
    from app.models.analisis import AnalisisProyectos
    from tests.test_panorama import _proyecto

    proyecto = await _proyecto(nombre="RIEGO CHUÑAVI")
    sug = {"proyecto_id": str(proyecto.id), "papel": papel, "porque": "Cerca."}
    async with SessionLocal() as s:
        h = await lp.huella(s, await s.get(Caso, caso.id), {})
        s.add(AnalisisProyectos(
            caso_id=caso.id, huella=h, foto={}, version_prompt="prompt_v1",
            lectura={"jugada": "Ofrecer el riego.", "puntos": [{"numero": 1, "proyectos": [sug]}]},
        ))  # fmt: skip
        await s.commit()
    return proyecto


async def _de_la_entidad(institucion, make_user):
    """A case whose only point a liaison unit attends, the liaison, and a follow-up on the
    project the reading calls a bargaining chip."""
    from datetime import date

    caso = await _caso(institucion)
    async with SessionLocal() as s:
        unidad = Entidad(nombre=f"Unidad {uuid.uuid4().hex[:6]}", nivel=Alcance.nacional,
                         origen=Origen.manual, padre_id=institucion.id)  # fmt: skip
        s.add(unidad)
        await s.flush()
        d = Demanda(caso_id=caso.id, numero=1, texto="Riego", entidad_responsable_id=unidad.id,
                    origen=Origen.manual)  # fmt: skip
        s.add(d)
        await s.commit()
    proyecto = await _lectura(caso)  # after the point: the reading's footprint counts it
    async with SessionLocal() as s:
        seg = Seguimiento(caso_id=caso.id, fecha=date(2026, 11, 1), situacion="x",
                          origen=Origen.manual)  # fmt: skip
        s.add(seg)
        await s.flush()
        punto = {"demanda_id": str(d.id), "estado": "parcial", "proyecto": str(proyecto.id)}
        s.add(Propuesta(
            agente="evaluador", objeto_tipo="evaluacion_seguimiento", objeto_id=seg.id,
            contenido={"puntos": [punto]}, estado=EstadoPropuesta.aprobada,
        ))  # fmt: skip
        await s.commit()
    entidad = await make_user(Rol.entidad, entidad_id=unidad.id)
    return caso, entidad


@pytest.mark.usefixtures("cola")
async def test_the_entity_does_not_read_the_project_reading(client, institucion, make_user):
    caso, entidad = await _de_la_entidad(institucion, make_user)
    await login(client, entidad.email)
    assert (await client.get(f"/api/casos/{caso.id}")).status_code == 200  # sees the case
    assert (await client.get(f"/api/casos/{caso.id}/lectura-proyectos")).status_code == 403
    await login(client, (await make_user(Rol.autoridad)).email)
    r = await client.get(f"/api/casos/{caso.id}/lectura-proyectos")
    assert r.status_code == 200 and r.json()["estado"] == "listo"
    assert r.json()["actualizado_at"]  # for the «IA · generado por el sistema · {fecha}» mark


async def test_the_entity_ficha_does_not_carry_the_suggested_role(client, institucion, make_user):
    """The reading's role of a project («sirve para negociar») reaches the ficha's points too."""
    caso, entidad = await _de_la_entidad(institucion, make_user)
    await login(client, (await make_user(Rol.analista)).email)
    (punto,) = (await _ficha(client, caso))["demandas"]
    assert punto["avances"][0]["proyecto"]["papel"] == "negociacion"
    await login(client, entidad.email)
    f = await _ficha(client, caso)
    assert "negociacion" not in str(f)


async def test_correct_refuses_a_tree_that_changed_meanwhile(client, institucion, make_user):
    """Fix round 1: the ficha sends the tree it showed; «Generar de nuevo» may have replaced it."""
    caso = await _caso(institucion)
    vieja = await _aplicada(caso)
    nueva = await _aplicada(caso)
    await login(client, (await make_user(Rol.analista)).email)
    r = await _corregir(client, caso, {"problema": "x"}, pid=str(vieja.id))
    assert (r.status_code, r.json()["detail"]) == (409, "El árbol cambió: vuelva a abrirlo.")
    async with SessionLocal() as s:
        assert (await s.get(Propuesta, nueva.id)).estado == EstadoPropuesta.aprobada
        assert (await s.get(Caso, caso.id)).arbol_causas["problema"] == ARBOL["problema"]
    r = await client.post(f"/api/casos/{caso.id}/arbol-causas/corregir", json={"problema": "x"})
    assert r.status_code == 422  # the tree's id is required


async def test_correct_with_every_cause_listed_some_without_text(client, institucion, make_user):
    """Fix round 1: the body the ficha sends — every index, `texto` only on the changed ones."""
    caso = await _caso(institucion)
    p = await _aplicada(caso)
    await login(client, (await make_user(Rol.analista)).email)
    causas = [{"indice": 0}, {"indice": 1, "texto": "Cerraron la planta"}]
    r = await _corregir(client, caso, {"causas": causas}, pid=str(p.id))
    assert r.status_code == 200, r.text
    a = r.json()["arbol_causas"]
    assert a["problema"] == ARBOL["problema"]
    assert [(c["texto"], c["cita"]) for c in a["causas"]] == [
        (ARBOL["causas"][0]["texto"], CITA1), ("Cerraron la planta", CITA2),
    ]  # fmt: skip
    async with SessionLocal() as s:
        assert (await s.get(Propuesta, p.id)).correccion == {"causas": causas}
