"""The evaluator's verdict applies by itself, point by point (automático con muestreo): an
atendido not written to the organization, or below 0.85, applies too and always goes to the
sample. Tests of the analyst's own confirmation keep the proposal pending (type switched off)."""

import uuid
from datetime import timedelta

from sqlalchemy import select

from app.agents.evaluador import agent
from app.core.dates import hoy_la_paz
from app.core.db import SessionLocal
from app.models import (
    Compromiso,
    Demanda,
    Documento,
    MuestraRevision,
    Propuesta,
    Respuesta,
    Seguimiento,
)
from app.models.base import Origen, Rol
from app.models.demanda import EstadoDemanda
from app.models.propuesta import EstadoPropuesta
from app.services import aprobacion_automatica
from app.services.propuestas import revisar
from tests import test_avances_hdr_documento as base
from tests.conftest import login
from tests.test_avances_hdr_documento import _con_texto, _evaluar, _seguimiento

_almacen, llm_falso = base._almacen, base.llm_falso  # its fixtures

TEXTO = "Remitimos la solicitud de agua potable. La inspección se hará el {fecha}."


def _punto(numero, estado, promesa=None):
    respondido = "" if estado == "no_trata" else "Se coordina el agua"
    return {"numero": numero, "respondido": respondido, "estado": estado, "promesa": promesa}


def _salida(agua, pozo="no_trata", destinatario="interno", confianza=0.9, promesa=None):
    estados = {agua, pozo}
    resultado = (
        "satisface" if estados == {"atendido"}
        else "no_trata" if estados == {"no_trata"}
        else "no_satisface" if not estados & {"atendido", "parcial"}
        else "parcial"
    )  # fmt: skip
    return {
        "puntos": [_punto(1, agua, promesa), _punto(2, pozo)],
        "resultado": resultado, "justificacion": "x", "confianza": confianza,
        "destinatario": destinatario,
    }  # fmt: skip


async def _caso_con_texto(institucion, texto="Remitimos la solicitud de agua potable."):
    caso, seg = await _seguimiento(institucion)
    doc = await _con_texto(seg, texto)
    async with SessionLocal() as s:
        d = await s.scalar(select(Demanda).where(Demanda.caso_id == caso.id))
    return caso, seg, doc, d


async def _respuestas(doc_id):
    async with SessionLocal() as s:
        return list(await s.scalars(select(Respuesta).where(Respuesta.documento_id == doc_id)))


async def _prop(pid):
    async with SessionLocal() as s:
        return await s.get(Propuesta, pid)


async def test_parcial_with_future_promise_applies_and_watches_the_promise(institucion, llm_falso):
    fecha = hoy_la_paz() + timedelta(days=20)
    caso, seg, doc, d = await _caso_con_texto(institucion, TEXTO.format(fecha=f"{fecha:%d/%m}"))
    promesa = {"texto": "Inspección", "fecha": fecha.isoformat(),
               "cita": "La inspección se hará el"}  # fmt: skip
    llm_falso(_salida("parcial", promesa=promesa))
    p = await _evaluar(seg.id)
    assert p.version_prompt == "prompt_seg_v7" and p.contenido["destinatario"] == "interno"
    p = await _prop(p.id)
    assert p.estado == EstadoPropuesta.aprobada and p.aprobada_por_sistema
    (r,) = await _respuestas(doc.id)
    assert r.demanda_id == d.id and r.evaluacion["resultado"] == "parcial"
    assert r.evaluacion["convertida"] is True
    async with SessionLocal() as s:
        (k,) = (await s.scalars(select(Compromiso).where(Compromiso.demanda_id == d.id))).all()
        assert k.texto == "Inspección" and k.fecha_limite == fecha
        assert (await s.get(Demanda, d.id)).estado == EstadoDemanda.pendiente
        sistema = await aprobacion_automatica.usuario_sistema(s)
        assert r.evaluacion["usuario_id"] == str(sistema.id)
    assert p.contenido["aplicados"] == {str(d.id): str(r.id)}


def _sin_intentar(monkeypatch):
    async def nada(session, p):
        return False

    monkeypatch.setattr(aprobacion_automatica, "intentar", nada)


async def _muestreada(pid) -> bool:
    async with SessionLocal() as s:
        return await s.get(MuestraRevision, pid) is not None


async def test_atendido_not_to_organization_applies_and_is_sampled(institucion, llm_falso):
    caso, seg, doc, d = await _caso_con_texto(institucion)
    llm_falso(_salida("atendido", destinatario="interno", confianza=0.95))
    p = await _prop((await _evaluar(seg.id)).id)
    assert p.estado == EstadoPropuesta.aprobada and p.aprobada_por_sistema
    (r,) = await _respuestas(doc.id)
    assert r.evaluacion["resultado"] == "satisface"
    assert await _muestreada(p.id)  # an atendido the rule used to hold: always reviewed


async def test_atendido_to_the_organization_closes_the_point(institucion, llm_falso):
    caso, seg, doc, d = await _caso_con_texto(institucion)
    llm_falso(_salida("atendido", destinatario="organizacion", confianza=0.9))
    p = await _prop((await _evaluar(seg.id)).id)
    assert p.estado == EstadoPropuesta.aprobada and p.aprobada_por_sistema
    (r,) = await _respuestas(doc.id)
    assert r.evaluacion["resultado"] == "satisface"
    async with SessionLocal() as s:
        assert (await s.get(Demanda, d.id)).estado == EstadoDemanda.cumplida


async def test_atendido_below_085_applies_and_is_sampled(institucion, llm_falso):
    caso, seg, doc, d = await _caso_con_texto(institucion)
    llm_falso(_salida("atendido", destinatario="organizacion", confianza=0.8))
    p = await _prop((await _evaluar(seg.id)).id)
    assert p.estado == EstadoPropuesta.aprobada and len(await _respuestas(doc.id)) == 1
    assert await _muestreada(p.id)


async def test_two_points_apply_together(institucion, llm_falso):
    caso, seg, doc, d = await _caso_con_texto(institucion)
    llm_falso(_salida("atendido", pozo="parcial", destinatario="interno"))
    p = await _prop((await _evaluar(seg.id)).id)
    assert p.estado == EstadoPropuesta.aprobada and p.aprobada_por_sistema
    rs = await _respuestas(doc.id)
    cid = next(x["compromiso_id"] for x in p.contenido["puntos"] if x.get("compromiso_id"))
    assert sorted(str(x.demanda_id or x.compromiso_id) for x in rs) == sorted([str(d.id), cid])
    assert p.contenido["aplicados"] == {str(x.demanda_id or x.compromiso_id): str(x.id) for x in rs}
    async with SessionLocal() as s:
        assert (await s.get(Demanda, d.id)).estado == EstadoDemanda.cumplida
        ev = (await s.get(Seguimiento, seg.id)).evaluacion
        assert set(ev["respuesta_ids"]) == {str(x.id) for x in rs}


async def test_aplicar_pendientes_applies_an_old_proposal_without_destinatario(
    institucion, llm_falso, monkeypatch
):
    caso, seg, doc, d = await _caso_con_texto(institucion)
    llm_falso(_salida("atendido", pozo="parcial", destinatario="organizacion", confianza=0.99))
    _sin_intentar(monkeypatch)
    p = await _evaluar(seg.id)
    monkeypatch.undo()
    async with SessionLocal() as s:  # written before prompt_seg_v4
        vieja = await s.get(Propuesta, p.id)
        vieja.contenido = {k: v for k, v in vieja.contenido.items() if k != "destinatario"}
        await s.commit()
    assert await _respuestas(doc.id) == []
    async with SessionLocal() as s:
        assert (await aprobacion_automatica.aplicar_pendientes(s))["aplicadas"] >= 1
    assert len(await _respuestas(doc.id)) == 2  # the atendido too, sampled (no destinatario)
    assert (await _prop(p.id)).estado == EstadoPropuesta.aprobada and await _muestreada(p.id)
    async with SessionLocal() as s:  # a second run converts nothing again
        await aprobacion_automatica.aplicar_pendientes(s)
    assert len(await _respuestas(doc.id)) == 2


async def _respuesta_de_unidad(d, texto="Se entregará el agua potable."):
    async with SessionLocal() as s:
        doc = Documento(
            tipo="respuesta", archivo_path="x", sha256=uuid.uuid4().hex * 2, texto_extraido=texto,
            extraccion={"metodo": "pdf_texto", "paginas": 1},
        )  # fmt: skip
        s.add(doc)
        await s.flush()
        dem = await s.get(Demanda, d.id)
        r = Respuesta(
            demanda_id=d.id, entidad_id=dem.entidad_responsable_id, fecha=hoy_la_paz(),
            origen=Origen.manual, documento_id=doc.id,
        )  # fmt: skip
        s.add(r)
        await s.commit()
        return r


def _eval_respuesta(resultado, destinatario, confianza=0.9):
    estado = {"satisface": "atendido", "parcial": "parcial"}.get(resultado, "no_atendido")
    return {
        "puntos": [{"pedido": "Agua", "respondido": "x", "estado": estado, "cita": None}],
        "resultado": resultado, "justificacion": "x", "confianza": confianza,
        "promesa": None, "destinatario": destinatario,
    }  # fmt: skip


async def test_reply_verdict_applies_whoever_it_is_written_to(institucion, llm_falso):
    caso, seg, doc, d = await _caso_con_texto(institucion)
    r = await _respuesta_de_unidad(d)
    llm_falso(_eval_respuesta("parcial", "interno"))
    async with SessionLocal() as s:
        p = await agent.evaluar_respuesta(s, r.id)
    assert p.version_prompt == "prompt_v6"
    assert (await _prop(p.id)).aprobada_por_sistema
    async with SessionLocal() as s:
        assert (await s.get(Respuesta, r.id)).evaluacion["resultado"] == "parcial"
    interna = await _respuesta_de_unidad(d)
    llm_falso(_eval_respuesta("satisface", "interno"))
    async with SessionLocal() as s:
        p = await agent.evaluar_respuesta(s, interna.id)
    assert (await _prop(p.id)).aprobada_por_sistema and await _muestreada(p.id)
    async with SessionLocal() as s:
        assert (await s.get(Respuesta, interna.id)).evaluacion["resultado"] == "satisface"
        assert (await s.get(Demanda, d.id)).estado == EstadoDemanda.cumplida


async def test_ficha_marks_a_pending_verdict(
    institucion, llm_falso, client, make_user, monkeypatch
):
    _sin_intentar(monkeypatch)  # the type switched off by its sample
    caso, seg, doc, d = await _caso_con_texto(institucion)
    llm_falso(_salida("atendido", destinatario="interno"))
    await _evaluar(seg.id)
    r = await _respuesta_de_unidad(d)
    llm_falso(_eval_respuesta("satisface", "interno"))
    async with SessionLocal() as s:
        await agent.evaluar_respuesta(s, r.id)
    await login(client, (await make_user(Rol.analista)).email)
    (punto,) = (await client.get(f"/api/casos/{caso.id}")).json()["demandas"]
    (avance,) = punto["avances"]
    assert avance["estado"] == "atendido" and avance["sin_validar"] is True
    assert avance["aplicado_por_sistema"] is False and avance["puntos_que_trata"] == 1
    (resp,) = punto["respuestas"]
    assert resp["sugerido"] == "satisface" and resp["evaluada_por_sistema"] is False


async def test_ficha_shows_the_applied_point_with_its_response(
    institucion, llm_falso, client, make_user
):
    caso, seg, doc, d = await _caso_con_texto(institucion)
    llm_falso(_salida("parcial", destinatario="interno"))
    await _evaluar(seg.id)
    (r,) = await _respuestas(doc.id)
    await login(client, (await make_user(Rol.analista)).email)
    (punto,) = (await client.get(f"/api/casos/{caso.id}")).json()["demandas"]
    (avance,) = punto["avances"]
    assert avance["aplicado_por_sistema"] is True and avance["sin_validar"] is False
    assert avance["respuesta_id"] == str(r.id) and avance["estado"] == "parcial"
    (resp,) = punto["respuestas"]
    assert resp["evaluada_por_sistema"] is True
    # The analyst corrects it by re-evaluating the response: the point follows.
    rr = await client.post(f"/api/respuestas/{r.id}/evaluar", json={"resultado": "no_satisface"})
    assert rr.status_code == 200, rr.text
    (punto,) = (await client.get(f"/api/casos/{caso.id}")).json()["demandas"]
    assert punto["avances"][0]["estado"] == "no_atendido"
    assert punto["avances"][0]["aplicado_por_sistema"] is False


async def test_applied_leaves_the_inbox_and_is_not_reverted(
    institucion, llm_falso, client, make_user
):
    caso, seg, doc, d = await _caso_con_texto(institucion)
    llm_falso(_salida("parcial"))
    p = await _evaluar(seg.id)
    await login(client, (await make_user(Rol.analista)).email)
    lista = (await client.get("/api/propuestas", params={"tipo": "evaluacion_seguimiento"})).json()
    assert str(p.id) not in {x["id"] for x in lista["items"]}
    r = await client.post(
        f"/api/propuestas/{p.id}/revertir", json={"motivo": "No era parcial, era otra cosa."}
    )
    assert r.status_code == 409, r.text
    assert len(await _respuestas(doc.id)) == 1


async def _analista_evalua(make_user, rid, resultado="satisface"):
    from app.services import respuestas as svc

    cump = {"tipo": "en_el_acto"} if resultado == "satisface" else None
    async with SessionLocal() as s:
        await svc.evaluar(s, await make_user(), rid, resultado, cump)


async def test_aplicar_pendientes_never_overrides_the_analysts_evaluation(
    institucion, llm_falso, make_user, monkeypatch
):
    caso, seg, doc, d = await _caso_con_texto(institucion)
    r = await _respuesta_de_unidad(d)
    llm_falso(_eval_respuesta("parcial", "interno"))
    _sin_intentar(monkeypatch)
    async with SessionLocal() as s:
        p = await agent.evaluar_respuesta(s, r.id)
    monkeypatch.undo()
    await _analista_evalua(make_user, r.id)
    async with SessionLocal() as s:
        await aprobacion_automatica.aplicar_pendientes(s)
    async with SessionLocal() as s:
        assert (await s.get(Respuesta, r.id)).evaluacion["resultado"] == "satisface"
    # B2-13: the analyst's own verdict already decided it, so nothing is left to apply
    assert (await _prop(p.id)).estado == EstadoPropuesta.corregida


async def test_analyst_evaluating_during_the_model_call_wins(institucion, make_user, monkeypatch):
    from app.agents import llm
    from app.agents.evaluador.schema import Evaluacion

    caso, seg, doc, d = await _caso_con_texto(institucion)
    r = await _respuesta_de_unidad(d)

    async def lento(sistema, usuario, esquema, *, contexto=None, **_):
        await _analista_evalua(make_user, r.id)  # meanwhile, in the ficha
        return llm.Resultado(Evaluacion.model_validate(_eval_respuesta("parcial", "interno"),
                                                       context=contexto), 1, 10)  # fmt: skip

    monkeypatch.setattr(llm, "completar_json", lento)
    async with SessionLocal() as s:
        p = await agent.evaluar_respuesta(s, r.id)
    async with SessionLocal() as s:
        assert (await s.get(Respuesta, r.id)).evaluacion["resultado"] == "satisface"
    assert not (await _prop(p.id)).aprobada_por_sistema


async def test_a_point_the_analyst_re_evaluated_is_never_applied_again(
    institucion, llm_falso, make_user
):
    caso, seg, doc, d = await _caso_con_texto(institucion)
    llm_falso(_salida("parcial", destinatario="interno"))
    p = await _evaluar(seg.id)
    (r,) = await _respuestas(doc.id)
    await _analista_evalua(make_user, r.id, "no_satisface")
    async with SessionLocal() as s:  # as if the system had lost track of it, still pending
        fila = await s.get(Propuesta, p.id)
        fila.contenido = {k: v for k, v in fila.contenido.items() if k != "aplicados"}
        fila.estado, fila.aprobada_por_sistema = EstadoPropuesta.pendiente, False
        await s.commit()
    async with SessionLocal() as s:
        await aprobacion_automatica.aplicar_pendientes(s)
    (r,) = await _respuestas(doc.id)
    assert r.evaluacion["resultado"] == "no_satisface"


async def test_application_failure_leaves_the_proposal_for_review(institucion, make_user):
    """A reply the system closed, on a case now in vigilancia: reopening it is refused (409)
    inside the system's savepoint; the proposal survives for a person and nothing crashes."""
    caso, seg, doc, d = await _caso_con_texto(institucion)
    r = await _respuesta_de_unidad(d)
    async with SessionLocal() as s:
        sistema = await aprobacion_automatica.usuario_sistema(s)
        fila = await s.get(Respuesta, r.id)
        fila.evaluacion = {"resultado": "satisface", "usuario_id": str(sistema.id)}
        (await s.get(Demanda, d.id)).estado = EstadoDemanda.cumplida
        from app.models import Caso

        (await s.get(Caso, caso.id)).estado = "vigilancia"
        p = Propuesta(
            agente="evaluador", version_prompt="prompt_v6", objeto_tipo="evaluacion_respuesta",
            objeto_id=r.id, confianza=0.9, justificacion="x", estado=EstadoPropuesta.pendiente,
            contenido={"caso_id": str(caso.id), **_eval_respuesta("parcial", "interno")},
        )  # fmt: skip
        s.add(p)
        await s.commit()
    async with SessionLocal() as s:
        await aprobacion_automatica.aplicar_pendientes(s)
    p = await _prop(p.id)
    assert p.estado == EstadoPropuesta.requiere_revision
    assert "fallo_aplicar" in p.contenido["revision"] and p.contenido["fallo_aplicar_motivo"]
    async with SessionLocal() as s:
        assert (await s.get(Respuesta, r.id)).evaluacion["resultado"] == "satisface"
        assert (await s.get(Caso, caso.id)).estado == "vigilancia"


async def test_a_commitment_point_with_a_promise_creates_no_commitment(institucion, llm_falso):
    fecha = hoy_la_paz() + timedelta(days=20)
    caso, seg, doc, d = await _caso_con_texto(institucion, TEXTO.format(fecha=f"{fecha:%d/%m}"))
    promesa = {"texto": "Inspección", "fecha": fecha.isoformat(),
               "cita": "La inspección se hará el"}  # fmt: skip
    salida = _salida("no_trata", pozo="parcial")
    salida["puntos"][1]["promesa"] = promesa
    llm_falso(salida)
    from app.models import Acuerdo

    async def compromisos():
        async with SessionLocal() as s:
            q = select(Compromiso.id).join(Acuerdo).where(Acuerdo.caso_id == caso.id)
            return set(await s.scalars(q)) | set(
                await s.scalars(select(Compromiso.id).where(Compromiso.demanda_id == d.id))
            )

    antes = await compromisos()
    await _evaluar(seg.id)
    (r,) = await _respuestas(doc.id)
    assert r.compromiso_id is not None and r.evaluacion["resultado"] == "parcial"
    assert await compromisos() == antes


async def test_aplicar_pendientes_does_not_open_a_second_escalation(
    institucion, llm_falso, monkeypatch
):
    from app.models.escalamiento import MotivoEscalamiento
    from tests.test_escalamiento import _esc
    from tests.test_escalamiento import _escenario as _con_escalera
    from tests.test_evaluador import _respuesta

    caso, dem, *_ = await _con_escalera(institucion)
    r = await _respuesta(caso, dem.id)
    llm_falso(_eval_respuesta("parcial", "interno"))
    _sin_intentar(monkeypatch)
    async with SessionLocal() as s:
        p = await agent.evaluar_respuesta(s, r.id)
    monkeypatch.undo()
    assert await _esc(r.id, MotivoEscalamiento.respuesta_incompleta) == []  # B2-04: pending
    async with SessionLocal() as s:
        await aprobacion_automatica.aplicar_pendientes(s)
    assert (await _prop(p.id)).aprobada_por_sistema
    assert len(await _esc(r.id, MotivoEscalamiento.respuesta_incompleta)) == 1


async def test_a_pending_reply_is_confirmed_through_its_proposal(
    institucion, llm_falso, client, make_user, monkeypatch
):
    _sin_intentar(monkeypatch)  # the type switched off by its sample
    caso, seg, doc, d = await _caso_con_texto(institucion)
    r = await _respuesta_de_unidad(d)
    llm_falso(_eval_respuesta("satisface", "interno"))
    async with SessionLocal() as s:
        p = await agent.evaluar_respuesta(s, r.id)
    await login(client, (await make_user(Rol.analista)).email)
    (punto,) = (await client.get(f"/api/casos/{caso.id}")).json()["demandas"]
    (resp,) = [x for x in punto["respuestas"] if x["id"] == str(r.id)]
    assert resp["sugerido_propuesta_id"] == str(p.id) and resp["validado"] is False
    body = {"correccion": {"resultado": "satisface", "cumplimiento": {"tipo": "en_el_acto"}},
            "motivo": "Validado desde la ficha del caso."}  # fmt: skip
    rr = await client.post(f"/api/propuestas/{p.id}/corregir", json=body)
    assert rr.status_code == 200, rr.text
    assert (await _prop(p.id)).estado == EstadoPropuesta.aprobada  # B2-03: same verdict
    lista = (
        await client.get(
            "/api/propuestas", params={"tipo": "evaluacion_respuesta", "estado": "pendiente"}
        )
    ).json()
    assert str(p.id) not in {x["id"] for x in lista["items"]}
    (punto,) = (await client.get(f"/api/casos/{caso.id}")).json()["demandas"]
    (resp,) = [x for x in punto["respuestas"] if x["id"] == str(r.id)]
    assert resp["validado"] is True and resp["sugerido_propuesta_id"] is None


async def test_re_evaluating_a_system_verdict_corrects_its_proposal(
    institucion, llm_falso, client, make_user
):
    from app.models import Etiqueta

    caso, seg, doc, d = await _caso_con_texto(institucion)
    r = await _respuesta_de_unidad(d)
    llm_falso(_eval_respuesta("parcial", "interno"))
    async with SessionLocal() as s:
        p = await agent.evaluar_respuesta(s, r.id)
    await login(client, (await make_user(Rol.analista)).email)
    rr = await client.post(f"/api/respuestas/{r.id}/evaluar", json={"resultado": "no_satisface"})
    assert rr.status_code == 200, rr.text
    p = await _prop(p.id)
    assert p.estado == EstadoPropuesta.corregida and p.correccion["resultado"] == "no_satisface"
    async with SessionLocal() as s:
        e = await s.scalar(select(Etiqueta).where(Etiqueta.propuesta_id == p.id))
        assert e is not None and e.correcta is False
    (punto,) = (await client.get(f"/api/casos/{caso.id}")).json()["demandas"]
    (resp,) = [x for x in punto["respuestas"] if x["id"] == str(r.id)]
    assert resp["validado"] is True and resp["evaluada_por_sistema"] is False


async def test_re_evaluating_an_applied_point_corrects_the_seguimiento_proposal(
    institucion, llm_falso, client, make_user
):
    caso, seg, doc, d = await _caso_con_texto(institucion)
    llm_falso(_salida("parcial"))
    p = await _evaluar(seg.id)
    (r,) = await _respuestas(doc.id)
    await login(client, (await make_user(Rol.analista)).email)
    (punto,) = (await client.get(f"/api/casos/{caso.id}")).json()["demandas"]
    assert punto["avances"][0]["validado"] is False
    rr = await client.post(f"/api/respuestas/{r.id}/evaluar", json={"resultado": "no_satisface"})
    assert rr.status_code == 200, rr.text
    p = await _prop(p.id)
    assert p.estado == EstadoPropuesta.corregida
    assert p.correccion["puntos"] == [{"demanda_id": str(d.id), "resultado": "no_satisface"}]
    (punto,) = (await client.get(f"/api/casos/{caso.id}")).json()["demandas"]
    assert punto["avances"][0]["validado"] is True


async def test_a_partly_applied_proposal_cannot_be_rejected(institucion, llm_falso, make_user):
    import pytest

    from app.services.propuestas import RevisionError

    caso, seg, doc, d = await _caso_con_texto(institucion)
    llm_falso(_salida("atendido", pozo="parcial", destinatario="interno"))
    p = await _evaluar(seg.id)
    async with SessionLocal() as s:  # partly applied before automático con muestreo: still open
        fila = await s.get(Propuesta, p.id)
        fila.estado, fila.aprobada_por_sistema = EstadoPropuesta.pendiente, False
        await s.commit()
    with pytest.raises(RevisionError) as e:
        async with SessionLocal() as s:
            await revisar(s, p.id, await make_user(), EstadoPropuesta.rechazada, motivo="no")
    assert e.value.status_code == 409
    assert e.value.detail == "Corrija la evaluación desde la ficha del caso."


async def test_ficha_carries_the_reply_promise_for_cumple_en_parte(
    institucion, llm_falso, client, make_user
):
    caso, seg, doc, d = await _caso_con_texto(institucion)
    r = await _respuesta_de_unidad(d, "Se perforará el pozo. La inspección será el 20/12.")
    fecha = (hoy_la_paz() + timedelta(days=30)).isoformat()
    salida = _eval_respuesta("satisface", "interno")
    salida["promesa"] = {"texto": "Inspección", "fecha": fecha, "cita": "La inspección será el"}
    llm_falso(salida)
    async with SessionLocal() as s:
        await agent.evaluar_respuesta(s, r.id)
    await login(client, (await make_user(Rol.analista)).email)
    (punto,) = (await client.get(f"/api/casos/{caso.id}")).json()["demandas"]
    (resp,) = [x for x in punto["respuestas"] if x["id"] == str(r.id)]
    assert resp["promesa"]["texto"] == "Inspección" and resp["promesa"]["fecha"] == fecha
    (otra,) = [x for x in punto["respuestas"] if x["id"] != str(r.id)] or [{"promesa": None}]
    assert otra["promesa"] is None


async def test_ficha_links_a_point_a_person_converted_to_its_response(
    institucion, llm_falso, client, make_user, monkeypatch
):
    # Pucarani drill: the analyst validated the point; correcting it later must reach the reply.
    _sin_intentar(monkeypatch)  # the type switched off by its sample
    caso, seg, doc, d = await _caso_con_texto(institucion)
    llm_falso(_salida("atendido", destinatario="interno"))
    p = await _evaluar(seg.id)
    async with SessionLocal() as s:
        await revisar(
            s, p.id, await make_user(), EstadoPropuesta.corregida,
            {"demanda_id": str(d.id), "resultado": "parcial"}, "Validado desde la ficha del caso.",
        )  # fmt: skip
    (r,) = await _respuestas(doc.id)
    await login(client, (await make_user(Rol.analista)).email)
    (punto,) = (await client.get(f"/api/casos/{caso.id}")).json()["demandas"]
    (avance,) = punto["avances"]
    assert avance["respuesta_id"] == str(r.id) and avance["validado"] is True


async def test_an_acta_commitment_attends_the_point_without_a_duplicate(institucion, llm_falso):
    # E12 (Álvaro, 05/11/2026): the acta's own commitment fulfils the point it answers.
    from tests.test_avances_hdr_documento import _acta_del_documento

    caso, seg, doc, d = await _caso_con_texto(institucion, "ACTA. Perforar el pozo.")
    k = await _acta_del_documento(seg, doc)
    salida = _salida("atendido", destinatario="organizacion", confianza=0.9)
    salida["puntos"][0]["compromiso"] = 1
    llm_falso(salida)
    p = await _prop((await _evaluar(seg.id)).id)
    assert p.estado == EstadoPropuesta.aprobada and p.aprobada_por_sistema
    (r,) = await _respuestas(doc.id)
    assert r.demanda_id == d.id and r.evaluacion["resultado"] == "satisface"
    async with SessionLocal() as s:
        assert (await s.get(Demanda, d.id)).estado == EstadoDemanda.atendida
        (kk,) = (await s.scalars(select(Compromiso).where(Compromiso.demanda_id == d.id))).all()
        assert kk.id == k.id  # linked, no fulfilment commitment of its own


async def test_analyst_confirming_an_acta_point_links_its_commitment(
    institucion, llm_falso, make_user, monkeypatch
):
    _sin_intentar(monkeypatch)  # the type switched off by its sample
    caso, seg, doc, d = await _caso_con_texto(institucion, "ACTA. Perforar el pozo.")
    from tests.test_avances_hdr_documento import _acta_del_documento

    k = await _acta_del_documento(seg, doc)
    salida = _salida("atendido", destinatario="interno", confianza=0.9)
    salida["puntos"][0]["compromiso"] = 1
    llm_falso(salida)
    p = await _evaluar(seg.id)
    async with SessionLocal() as s:
        await revisar(
            s, p.id, await make_user(Rol.analista), EstadoPropuesta.corregida,
            {"puntos": [{"demanda_id": str(d.id), "resultado": "satisface"}]}, "confirmo",
        )  # fmt: skip
    async with SessionLocal() as s:
        assert (await s.get(Demanda, d.id)).estado == EstadoDemanda.atendida
        assert (await s.get(Compromiso, k.id)).demanda_id == d.id
