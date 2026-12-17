from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import select

from app.core.dates import hoy_la_paz
from app.core.db import SessionLocal
from app.models import Auditoria, Caso, Compromiso, Demanda, Respuesta
from app.models.base import Origen, Rol
from app.models.demanda import EstadoCompromiso, EstadoDemanda
from tests.conftest import login
from tests.test_asignacion import _caso, _unidad


async def _escenario(institucion, estado="respondido"):
    """Caso con demanda y compromiso asignados, cada uno con una respuesta sin evaluar."""
    unidad = await _unidad((await _unidad(institucion.id)).id)
    caso, demanda, compromiso = await _caso(institucion, estado=estado)
    resp = {}
    async with SessionLocal() as s:
        for tipo, cls, obj in (
            ("demanda", Demanda, demanda),
            ("compromiso", Compromiso, compromiso),
        ):
            o = await s.get(cls, obj.id)
            o.entidad_responsable_id = unidad.id
            o.asignado_at = datetime.now(UTC) - timedelta(days=3)
            r = Respuesta(
                entidad_id=unidad.id, fecha=hoy_la_paz(), cite=f"CITE-{tipo}",
                origen=Origen.codice, **{f"{tipo}_id": obj.id},
            )  # fmt: skip
            s.add(r)
            await s.flush()
            resp[tipo] = r.id
        await s.commit()
    return caso, demanda, compromiso, resp


async def _evaluar(client, rid, resultado):
    cuerpo = {"resultado": resultado}
    if resultado == "satisface":  # a partial one takes only a pending promise
        cuerpo["cumplimiento"] = {"tipo": "en_el_acto"}
    return await client.post(f"/api/respuestas/{rid}/evaluar", json=cuerpo)


async def _estados(caso_id, demanda_id, compromiso_id):
    async with SessionLocal() as s:
        d, c = await s.get(Demanda, demanda_id), await s.get(Compromiso, compromiso_id)
        return (await s.get(Caso, caso_id)).estado, d, c


async def test_satisface_closes_demand_and_commitment(client, make_user, institucion):
    a = await make_user(Rol.analista)
    await login(client, a.email)
    caso, d, c, resp = await _escenario(institucion)
    r = await _evaluar(client, resp["demanda"], "satisface")
    assert r.status_code == 200
    j = r.json()
    assert j["item_estado"] == "cumplida" and j["caso_estado"] == "respondido"
    assert j["respuesta"]["evaluacion"]["resultado"] == "satisface"
    assert j["respuesta"]["evaluacion"]["usuario_id"] == str(a.id)
    assert (await _evaluar(client, resp["compromiso"], "satisface")).json()[
        "item_estado"
    ] == "cumplido"
    _, dem, comp = await _estados(caso.id, d.id, c.id)
    assert dem.estado == EstadoDemanda.cumplida and dem.fecha_atencion == hoy_la_paz()
    assert comp.estado == EstadoCompromiso.cumplido
    async with SessionLocal() as s:
        acc = await s.scalars(
            select(Auditoria.accion).where(Auditoria.objeto_id == str(resp["demanda"]))
        )
        assert "actualizar" in set(acc)


async def test_no_satisface_derives_case_then_satisface_returns_it(client, make_user, institucion):
    await login(client, (await make_user(Rol.analista)).email)
    caso, d, c, resp = await _escenario(institucion)
    r = await _evaluar(client, resp["demanda"], "no_satisface")
    assert r.json()["item_estado"] == "pendiente" and r.json()["caso_estado"] == "en_atencion"
    estado, dem, _ = await _estados(caso.id, d.id, c.id)
    assert estado == "en_atencion" and dem.estado == EstadoDemanda.pendiente
    r = await _evaluar(client, resp["demanda"], "satisface")
    assert r.json()["item_estado"] == "cumplida"
    assert (await _estados(caso.id, d.id, c.id))[0] == "respondido"


async def test_reevaluating_a_closing_satisface_reopens_the_item(client, make_user, institucion):
    await login(client, (await make_user(Rol.analista)).email)
    caso, d, c, resp = await _escenario(institucion)
    await _evaluar(client, resp["demanda"], "satisface")
    r = await _evaluar(client, resp["demanda"], "parcial")
    assert r.json()["item_estado"] == "pendiente"
    _, dem, _ = await _estados(caso.id, d.id, c.id)
    assert dem.estado == EstadoDemanda.pendiente and dem.fecha_atencion is None


async def test_item_closed_for_another_reason_keeps_its_state(client, make_user, institucion):
    await login(client, (await make_user(Rol.analista)).email)
    caso, d, c, resp = await _escenario(institucion)
    async with SessionLocal() as s:
        (await s.get(Demanda, d.id)).estado = EstadoDemanda.rechazada
        await s.commit()
    r = await _evaluar(client, resp["demanda"], "no_satisface")
    assert r.status_code == 200 and r.json()["item_estado"] == "rechazada"
    assert (await _evaluar(client, resp["demanda"], "satisface")).json()[
        "item_estado"
    ] == "rechazada"


async def test_invalid_result_is_422(client, make_user, institucion):
    await login(client, (await make_user(Rol.analista)).email)
    _, _, _, resp = await _escenario(institucion)
    assert (await _evaluar(client, resp["demanda"], "bien")).status_code == 422


async def test_entity_role_forbidden(client, make_user, institucion):
    unidad = await _unidad(institucion.id)
    await login(client, (await make_user(Rol.entidad, entidad_id=unidad.id)).email)
    _, _, _, resp = await _escenario(institucion)
    assert (await _evaluar(client, resp["demanda"], "satisface")).status_code == 403


async def test_other_institution_is_404(client, make_user, institucion):
    _, _, _, resp = await _escenario(institucion)
    otra = await _unidad(None)
    await login(client, (await make_user(Rol.analista, institucion_id=otra.id)).email)
    assert (await _evaluar(client, resp["demanda"], "satisface")).status_code == 404


async def test_ficha_lists_responses_with_evaluation(client, make_user, institucion):
    await login(client, (await make_user(Rol.analista)).email)
    caso, d, c, resp = await _escenario(institucion)
    await _evaluar(client, resp["demanda"], "parcial")
    f = (await client.get(f"/api/casos/{caso.id}")).json()
    (r,) = f["demandas"][0]["respuestas"]
    assert r["cite"] == "CITE-demanda" and r["evaluacion"]["resultado"] == "parcial"
    assert set(r["entidad"]) == {"id", "nombre"}
    (rc,) = f["acuerdos"][0]["compromisos"][0]["respuestas"]
    assert rc["evaluacion"] is None


@pytest.mark.parametrize("campo", ["fecha"])
async def test_evaluacion_fecha_is_iso_datetime(client, make_user, institucion, campo):
    await login(client, (await make_user(Rol.analista)).email)
    _, _, _, resp = await _escenario(institucion)
    ev = (await _evaluar(client, resp["demanda"], "parcial")).json()["respuesta"]["evaluacion"]
    assert datetime.fromisoformat(ev[campo]).utcoffset() == timedelta(hours=-4)


async def test_two_satisface_one_changed_keeps_item_closed(client, make_user, institucion):
    await login(client, (await make_user(Rol.analista)).email)
    caso, d, c, resp = await _escenario(institucion)
    async with SessionLocal() as s:
        otra = Respuesta(
            entidad_id=(await s.get(Respuesta, resp["demanda"])).entidad_id, fecha=hoy_la_paz(),
            cite="CITE-2", origen=Origen.codice, demanda_id=d.id,
        )  # fmt: skip
        s.add(otra)
        await s.commit()
        otra_id = otra.id
    await _evaluar(client, resp["demanda"], "satisface")
    await _evaluar(client, otra_id, "satisface")
    r = await _evaluar(client, resp["demanda"], "parcial")
    assert r.json()["item_estado"] == "cumplida"
    assert (await _evaluar(client, otra_id, "no_satisface")).json()["item_estado"] == "pendiente"


async def test_satisface_on_stale_response_does_not_close(client, make_user, institucion):
    await login(client, (await make_user(Rol.analista)).email)
    caso, d, c, resp = await _escenario(institucion)
    nueva = await _unidad(institucion.id)
    async with SessionLocal() as s:
        (await s.get(Demanda, d.id)).entidad_responsable_id = nueva.id
        await s.commit()
    r = await _evaluar(client, resp["demanda"], "satisface")
    assert r.status_code == 200 and r.json()["item_estado"] == "pendiente"


async def test_missing_response_is_404(client, make_user):
    import uuid

    await login(client, (await make_user(Rol.analista)).email)
    assert (await _evaluar(client, uuid.uuid4(), "satisface")).status_code == 404


async def _parcial(client, rid, cumplimiento):
    cuerpo = {"resultado": "parcial", "cumplimiento": cumplimiento}
    return await client.post(f"/api/respuestas/{rid}/evaluar", json=cuerpo)


async def _de_cumplimiento(demanda_id):
    async with SessionLocal() as s:
        return list(await s.scalars(select(Compromiso).where(Compromiso.demanda_id == demanda_id)))


async def test_parcial_with_dated_promise_creates_one_watched_commitment(
    client, make_user, institucion
):
    await login(client, (await make_user(Rol.analista)).email)
    caso, d, _, resp = await _escenario(institucion)
    fecha = hoy_la_paz() + timedelta(days=10)
    promesa = {"tipo": "pendiente", "texto": "Asfaltar el tramo", "fecha_limite": fecha.isoformat()}
    r = await _parcial(client, resp["demanda"], promesa)
    assert r.status_code == 200 and r.json()["item_estado"] == "pendiente"
    (k,) = await _de_cumplimiento(d.id)
    assert k.texto == "Asfaltar el tramo" and k.fecha_limite == fecha
    assert k.estado == EstadoCompromiso.pendiente
    # the same reply re-evaluated as parcial does not duplicate the promise
    assert (await _parcial(client, resp["demanda"], promesa)).status_code == 200
    assert len(await _de_cumplimiento(d.id)) == 1
    async with SessionLocal() as s:
        dem = await s.get(Demanda, d.id)
        ev = (await s.get(Respuesta, resp["demanda"])).evaluacion
    assert dem.estado == EstadoDemanda.pendiente
    assert ev["promesa_compromiso_id"] == str(k.id)


async def test_parcial_with_en_el_acto_is_422(client, make_user, institucion):
    await login(client, (await make_user(Rol.analista)).email)
    _, d, _, resp = await _escenario(institucion)
    r = await _parcial(client, resp["demanda"], {"tipo": "en_el_acto"})
    assert r.status_code == 422
    assert r.json()["detail"] == "Una respuesta parcial solo puede dejar una promesa pendiente."
    assert await _de_cumplimiento(d.id) == []
    async with SessionLocal() as s:
        assert (await s.get(Respuesta, resp["demanda"])).evaluacion is None


def _promesa(dias=10):
    fecha = hoy_la_paz() + timedelta(days=dias)
    return {"tipo": "pendiente", "texto": "Asfaltar el tramo", "fecha_limite": fecha.isoformat()}


async def test_parcial_again_after_satisface_pendiente_keeps_one_live_promise(
    client, make_user, institucion
):
    await login(client, (await make_user(Rol.analista)).email)
    _, d, _, resp = await _escenario(institucion)
    rid = resp["demanda"]
    assert (await _parcial(client, rid, _promesa())).status_code == 200
    cuerpo = {"resultado": "satisface", "cumplimiento": _promesa(5)}
    r = await client.post(f"/api/respuestas/{rid}/evaluar", json=cuerpo)
    assert r.status_code == 200 and r.json()["item_estado"] == "atendida"
    assert (await _parcial(client, rid, _promesa())).status_code == 200
    (k,) = await _de_cumplimiento(d.id)  # `descartar` dropped both; the promise is made again
    async with SessionLocal() as s:
        ev = (await s.get(Respuesta, rid)).evaluacion
    assert ev["promesa_compromiso_id"] == str(k.id)


async def test_satisface_en_el_acto_drops_the_unstarted_promise(client, make_user, institucion):
    await login(client, (await make_user(Rol.analista)).email)
    _, d, _, resp = await _escenario(institucion)
    rid = resp["demanda"]
    assert (await _parcial(client, rid, _promesa())).status_code == 200
    assert len(await _de_cumplimiento(d.id)) == 1
    r = await _evaluar(client, rid, "satisface")
    assert r.status_code == 200 and r.json()["item_estado"] == "cumplida"
    assert await _de_cumplimiento(d.id) == []


async def test_undoing_satisface_keeps_the_promise_of_another_reply(client, make_user, institucion):
    await login(client, (await make_user(Rol.analista)).email)
    _, d, _, resp = await _escenario(institucion)
    r1 = resp["demanda"]
    async with SessionLocal() as s:
        r2 = Respuesta(
            entidad_id=(await s.get(Respuesta, r1)).entidad_id, fecha=hoy_la_paz(),
            cite="CITE-2", origen=Origen.codice, demanda_id=d.id,
        )  # fmt: skip
        s.add(r2)
        await s.commit()
        r2 = r2.id
    assert (await _parcial(client, r1, _promesa())).status_code == 200
    (k1,) = await _de_cumplimiento(d.id)
    cuerpo = {"resultado": "satisface", "cumplimiento": {**_promesa(5), "texto": "Otro resto"}}
    assert (await client.post(f"/api/respuestas/{r2}/evaluar", json=cuerpo)).status_code == 200
    assert len(await _de_cumplimiento(d.id)) == 2
    r = await client.post(f"/api/respuestas/{r2}/evaluar", json={"resultado": "parcial"})
    assert r.status_code == 200
    assert [k.id for k in await _de_cumplimiento(d.id)] == [k1.id]
