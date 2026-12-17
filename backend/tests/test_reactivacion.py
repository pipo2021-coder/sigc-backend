import uuid
from datetime import UTC, datetime, timedelta

from sqlalchemy import select

from app.agents.deadlines.agent import _DEMANDA_ABIERTA
from app.core.config import settings
from app.core.dates import hoy_la_paz
from app.core.db import SessionLocal
from app.models import (
    Acuerdo,
    Auditoria,
    Caso,
    CasoHdr,
    Compromiso,
    Demanda,
    Respuesta,
    Seguimiento,
)
from app.models.alerta import TipoAlerta
from app.models.base import Origen, Rol
from app.models.demanda import EstadoCompromiso, EstadoDemanda
from app.services.asignacion import plazo_sugerido
from app.services.notificaciones import enviar_pendientes
from app.services.respuestas import LA_PAZ
from app.services.riesgo import riesgo_vigente
from tests.conftest import SmtpFalso, login
from tests.test_asignacion import _alertas, _caso, _unidad
from tests.test_cumplimiento import _documento
from tests.test_respuestas import FUENTE, _doc, _of, _registrar, _resps

HACE = timedelta(days=10)


async def _vigilante(institucion, cumplimiento=False):
    """Case in vigilancia: demand and commitment fulfilled, assigned to a CÓDICE unit, with HDR.
    With `cumplimiento`, the commitment is the demand's fulfilment commitment (with evidence)."""
    unidad = await _unidad(institucion.id, codice_fuente=FUENTE, codice_oficina_id=_of())
    caso, demanda, compromiso = await _caso(institucion, estado="vigilancia", fase="manifiesta")
    nur = f"NUR-{uuid.uuid4().hex[:8]}"
    doc = await _documento(caso.id) if cumplimiento else None
    async with SessionLocal() as s:
        d = await s.get(Demanda, demanda.id)
        k = await s.get(Compromiso, compromiso.id)
        if cumplimiento:
            (await s.get(Acuerdo, k.acuerdo_id)).es_cumplimiento = True
            k.demanda_id, k.evidencia_documento_id = d.id, doc
        for o in (d, k):
            o.entidad_responsable_id = unidad.id
            o.asignado_at = datetime.now(UTC) - HACE
        d.estado, d.fecha_atencion = EstadoDemanda.cumplida, hoy_la_paz()
        k.estado = EstadoCompromiso.cumplido
        s.add(CasoHdr(caso_id=caso.id, fuente=FUENTE, nur=nur, origen="manual"))
        await s.commit()
    return caso, demanda, compromiso, unidad, nur, doc


async def _seguimiento(client, caso_id):
    r = await client.post(
        f"/api/casos/{caso_id}/seguimientos",
        json={"fecha": "2026-10-20", "situacion": "Vuelven a bloquear", "fuente_tipo": "prensa"},
    )
    assert r.status_code == 201, r.text
    return r.json()["id"]


async def _reactivar(client, caso_id, incumplidos, **ids):
    return await client.post(
        f"/api/casos/{caso_id}/reactivar",
        json={**{k: str(v) for k, v in ids.items()}, "incumplidos": incumplidos},
    )


def _inc(tipo, item, motivo="no_ejecutado"):
    return {"tipo": tipo, "id": str(item.id), "motivo": motivo}


async def _get(cls, i):
    async with SessionLocal() as s:
        return await s.get(cls, i)


async def test_reactivation_from_a_follow_up_reopens_the_demand(
    client, institucion, make_user, monkeypatch
):
    caso, demanda, compromiso, unidad, _, _ = await _vigilante(institucion)
    async with SessionLocal() as s:  # no phase floor, so the reincidence shows in the sum
        c = await s.get(Caso, caso.id)
        c.fase, c.tendencia = None, "crece"
        await s.commit()
    enlace = await make_user(Rol.entidad, entidad_id=unidad.id)
    await login(client, (await make_user(Rol.analista)).email)
    seg_id = await _seguimiento(client, caso.id)
    antes = (await _get(Caso, caso.id)).riesgo_calculado
    inicio = datetime.now(UTC)
    r = await _reactivar(client, caso.id, [_inc("demanda", demanda)], seguimiento_id=seg_id)
    assert r.status_code == 200, r.text
    assert r.json() == {"caso_estado": "en_atencion"}
    c = await _get(Caso, caso.id)
    assert c.estado == "en_atencion" and c.riesgo_calculado > antes  # reincidence raises it
    d = await _get(Demanda, demanda.id)
    assert d.estado == EstadoDemanda.incumplida and d.fecha_atencion is None
    assert d.asignado_at >= inicio
    assert d.plazo_interno == plazo_sugerido(riesgo_vigente(c), None, hoy_la_paz())[0]
    assert (await _get(Compromiso, compromiso.id)).estado == EstadoCompromiso.cumplido
    assert (await _get(Seguimiento, uuid.UUID(seg_id))).reactiva is True
    (alerta,) = await _alertas(demanda.id, TipoAlerta.incumplido)
    (dest,) = alerta.destinatarios
    assert dest["usuario_id"] == str(enlace.id) and dest["motivo"] == "no_ejecutado"
    async with SessionLocal() as s:
        detalles = list(
            await s.scalars(select(Auditoria.despues).where(Auditoria.accion == "incumplir"))
        )
    assert any(x.get("objeto_id") == str(demanda.id) and x["motivo"] == "no_ejecutado"
               for x in detalles)  # fmt: skip
    # The liaison sees it in the inbox and gets the mail.
    await login(client, enlace.email)
    items = (await client.get("/api/alertas")).json()["items"]
    (a,) = [i for i in items if i["tipo"] == "incumplido"]
    assert a["motivo"] == "No se ejecutó" and a["caso"]["id"] == str(caso.id)
    monkeypatch.setattr(settings, "smtp_host", "smtp.sigc.test")
    SmtpFalso.enviados = []
    async with SessionLocal() as s:
        await enviar_pendientes(s, smtp=SmtpFalso)
    (m,) = [m for m in SmtpFalso.enviados if m["To"] == enlace.email]
    assert m["Subject"] == f"[SIGC] Elemento no cumplido: {caso.codigo}"
    assert "Motivo: No se ejecutó" in m.get_content()


async def test_reactivation_from_a_clash_goes_to_conflicto(client, institucion, make_user):
    caso, _, compromiso, _, _, _ = await _vigilante(institucion)
    await login(client, (await make_user(Rol.analista)).email)
    r = await client.post(
        f"/api/casos/{caso.id}/eventos", json={"tipo_evento": "enfrentamiento", "estado": "activo"}
    )
    evento_id = r.json()["id"]
    r = await _reactivar(client, caso.id, [_inc("compromiso", compromiso)], evento_id=evento_id)
    assert r.status_code == 200, r.text
    assert r.json()["caso_estado"] == "conflicto"
    async with SessionLocal() as s:
        (seg,) = await s.scalars(select(Seguimiento).where(Seguimiento.caso_id == caso.id))
    assert seg.reactiva and seg.evento_id == uuid.UUID(evento_id)
    assert seg.situacion.startswith("Reactivado por Enfrentamiento")
    assert (await _get(Compromiso, compromiso.id)).estado == EstadoCompromiso.incumplido


async def test_reactivation_refusals_change_nothing(client, institucion, make_user):
    caso, demanda, _, _, _, _ = await _vigilante(institucion)
    otro, ajena, _ = await _caso(institucion, estado="vigilancia")
    activo, _, _ = await _caso(institucion, estado="en_atencion")
    await login(client, (await make_user(Rol.analista)).email)
    seg_id = await _seguimiento(client, caso.id)
    inc = _inc("demanda", demanda)

    r = await _reactivar(
        client, activo.id, [inc], seguimiento_id=await _seguimiento(client, activo.id)
    )
    assert r.status_code == 409
    assert r.json()["detail"] == "Solo un caso en vigilancia se puede reactivar."
    r = await _reactivar(client, caso.id, [inc, _inc("demanda", ajena)], seguimiento_id=seg_id)
    assert r.status_code == 422
    r = await _reactivar(client, caso.id, [], seguimiento_id=seg_id)
    assert r.status_code == 422
    assert r.json()["detail"] == "Marque al menos un ítem no cumplido."
    r = await _reactivar(client, caso.id, [{**inc, "motivo": "inventado"}], seguimiento_id=seg_id)
    assert r.status_code == 422
    r = await _reactivar(client, otro.id, [inc], seguimiento_id=seg_id)  # follow-up of another case
    assert r.status_code == 422
    assert (await _reactivar(client, caso.id, [inc])).status_code == 422  # no trigger
    assert (await _get(Caso, caso.id)).estado == "vigilancia"
    assert (await _get(Demanda, demanda.id)).estado == EstadoDemanda.cumplida
    assert (await _get(Seguimiento, uuid.UUID(seg_id))).reactiva is False


async def test_fulfilment_commitment_reopens_its_demand_and_closes_it_again(
    client, institucion, make_user
):
    caso, demanda, compromiso, _, _, doc = await _vigilante(institucion, cumplimiento=True)
    await login(client, (await make_user(Rol.analista)).email)
    seg_id = await _seguimiento(client, caso.id)
    r = await _reactivar(
        client, caso.id, [_inc("compromiso", compromiso, "ejecutado_en_parte")],
        seguimiento_id=seg_id,
    )  # fmt: skip
    assert r.status_code == 200, r.text
    k = await _get(Compromiso, compromiso.id)
    assert k.estado == EstadoCompromiso.incumplido and k.evidencia_documento_id == doc
    assert (await _get(Demanda, demanda.id)).estado == EstadoDemanda.incumplida
    r = await client.post(f"/api/compromisos/{k.id}/cumplir", json={"documento_id": str(doc)})
    assert r.status_code == 200, r.text
    assert r.json()["caso_estado"] == "vigilancia"
    assert (await _get(Demanda, demanda.id)).estado == EstadoDemanda.cumplida
    assert len(await _alertas(caso.id, TipoAlerta.cerrar_codice)) == 1


async def test_satisfying_the_reopened_fulfilment_commitment_closes_its_demand(
    client, institucion, make_user
):
    caso, demanda, compromiso, unidad, _, _ = await _vigilante(institucion, cumplimiento=True)
    await login(client, (await make_user(Rol.analista)).email)
    seg_id = await _seguimiento(client, caso.id)
    r = await _reactivar(client, caso.id, [_inc("compromiso", compromiso)], seguimiento_id=seg_id)
    assert r.status_code == 200, r.text
    async with SessionLocal() as s:
        resp = Respuesta(
            entidad_id=unidad.id, fecha=hoy_la_paz(), cite="CITE-nuevo",
            origen=Origen.codice, compromiso_id=compromiso.id,
        )  # fmt: skip
        s.add(resp)
        await s.commit()
    r = await client.post(f"/api/respuestas/{resp.id}/evaluar", json={"resultado": "satisface"})
    assert r.status_code == 200, r.text
    assert (await _get(Demanda, demanda.id)).estado == EstadoDemanda.cumplida
    assert r.json()["caso_estado"] == "vigilancia"


async def test_sync_picks_up_only_replies_after_the_reopening(client, institucion, make_user):
    caso, demanda, _, unidad, nur, _ = await _vigilante(institucion)
    await login(client, (await make_user(Rol.analista)).email)
    seg_id = await _seguimiento(client, caso.id)
    assert (
        await _reactivar(client, caso.id, [_inc("demanda", demanda)], seguimiento_id=seg_id)
    ).status_code == 200

    def fecha(delta):
        return (datetime.now(UTC) + delta).astimezone(LA_PAZ).strftime("%Y-%m-%d %H:%M:%S")

    of = unidad.codice_oficina_id
    await _registrar(
        [
            _doc(_of(), nur, of, fecha(-timedelta(days=2))),  # before the reopening
            _doc(_of(), nur, of, fecha(timedelta(minutes=5)), codigo="CITE-NUEVO"),
        ]
    )
    (r,) = await _resps(caso.id)
    assert r.cite == "CITE-NUEVO" and r.demanda_id == demanda.id


async def test_incumplida_demand_is_open_for_deadlines():
    assert EstadoDemanda.incumplida in _DEMANDA_ABIERTA


async def test_demand_reopened_through_its_commitment_gets_a_new_window(
    client, institucion, make_user
):
    caso, demanda, compromiso, unidad, nur, _ = await _vigilante(institucion, cumplimiento=True)
    async with SessionLocal() as s:  # the demand's old reply, satisfying, before the reopening
        vieja = Respuesta(
            entidad_id=unidad.id, fecha=hoy_la_paz() - timedelta(days=2), cite="CITE-viejo",
            origen=Origen.manual, demanda_id=demanda.id,
            evaluacion={"resultado": "satisface", "usuario_id": None, "fecha": None},
        )  # fmt: skip
        s.add(vieja)
        await s.commit()
    await login(client, (await make_user(Rol.analista)).email)
    seg_id = await _seguimiento(client, caso.id)
    inicio = datetime.now(UTC)
    r = await _reactivar(client, caso.id, [_inc("compromiso", compromiso)], seguimiento_id=seg_id)
    assert r.status_code == 200, r.text
    d, k = await _get(Demanda, demanda.id), await _get(Compromiso, compromiso.id)
    assert d.asignado_at == k.asignado_at and d.asignado_at >= inicio
    assert d.plazo_interno == k.plazo_interno is not None
    assert await _alertas(demanda.id, TipoAlerta.incumplido) == []

    def fecha(delta):
        return (datetime.now(UTC) + delta).astimezone(LA_PAZ).strftime("%Y-%m-%d %H:%M:%S")

    await _registrar([_doc(_of(), nur, unidad.codice_oficina_id, fecha(-timedelta(days=1)))])
    assert [x.id for x in await _resps(caso.id)] == [vieja.id]  # nothing new registered
    # Re-evaluating the old reply does not find a valid satisface: the demand stays open.
    r = await client.post(f"/api/respuestas/{vieja.id}/evaluar", json={"resultado": "satisface"})
    assert r.status_code == 200, r.text
    assert r.json()["item_estado"] == "incumplida"


async def test_same_day_old_reply_does_not_close_the_reopened_commitment(
    client, institucion, make_user
):
    caso, _, compromiso, unidad, _, _ = await _vigilante(institucion)
    async with SessionLocal() as s:  # registered before the reactivation, dated today
        vieja = Respuesta(
            entidad_id=unidad.id, fecha=hoy_la_paz(), cite="CITE-hoy",
            origen=Origen.manual, compromiso_id=compromiso.id,
        )  # fmt: skip
        s.add(vieja)
        await s.commit()
    await login(client, (await make_user(Rol.analista)).email)
    seg_id = await _seguimiento(client, caso.id)
    r = await _reactivar(client, caso.id, [_inc("compromiso", compromiso)], seguimiento_id=seg_id)
    assert r.status_code == 200, r.text
    r = await client.post(f"/api/respuestas/{vieja.id}/evaluar", json={"resultado": "satisface"})
    assert r.json()["item_estado"] == "incumplido"
    r = await client.post(
        "/api/respuestas",
        json={"compromiso_id": str(compromiso.id), "cite": "CITE-nuevo",
              "fecha": hoy_la_paz().isoformat()},
    )  # fmt: skip
    assert r.status_code in (200, 201), r.text
    r = await client.post(
        f"/api/respuestas/{r.json()['id']}/evaluar", json={"resultado": "satisface"}
    )
    assert r.json()["item_estado"] == "cumplido"


async def test_unit_without_liaisons_still_gets_the_alert_row(client, institucion, make_user):
    caso, demanda, _, _, _, _ = await _vigilante(institucion)
    await login(client, (await make_user(Rol.analista)).email)
    seg_id = await _seguimiento(client, caso.id)
    r = await _reactivar(client, caso.id, [_inc("demanda", demanda)], seguimiento_id=seg_id)
    assert r.status_code == 200, r.text
    (alerta,) = await _alertas(demanda.id, TipoAlerta.incumplido)
    assert alerta.destinatarios == []


async def test_reopened_items_with_a_past_external_deadline_get_a_risk_deadline(
    client, institucion, make_user
):
    caso, demanda, compromiso, _, _, _ = await _vigilante(institucion)
    pasado = hoy_la_paz() - timedelta(days=5)
    async with SessionLocal() as s:
        (await s.get(Demanda, demanda.id)).plazo = pasado
        (await s.get(Compromiso, compromiso.id)).fecha_limite = pasado
        await s.commit()
    await login(client, (await make_user(Rol.analista)).email)
    seg_id = await _seguimiento(client, caso.id)
    incs = [_inc("demanda", demanda), _inc("compromiso", compromiso)]
    r = await _reactivar(client, caso.id, incs, seguimiento_id=seg_id)
    assert r.status_code == 200, r.text
    esperado = plazo_sugerido(riesgo_vigente(await _get(Caso, caso.id)), None, hoy_la_paz())[0]
    assert (await _get(Demanda, demanda.id)).plazo_interno == esperado
    assert (await _get(Compromiso, compromiso.id)).plazo_interno == esperado


async def test_risk_counts_the_new_deadlines_of_reopened_items(client, institucion, make_user):
    caso, demanda, _, _, _, _ = await _vigilante(institucion)
    async with SessionLocal() as s:
        (await s.get(Caso, caso.id)).fase = None  # no phase floor: the sum shows
        (await s.get(Demanda, demanda.id)).plazo_interno = hoy_la_paz() - timedelta(days=2)
        await s.commit()
    await login(client, (await make_user(Rol.analista)).email)
    seg_id = await _seguimiento(client, caso.id)
    r = await _reactivar(client, caso.id, [_inc("demanda", demanda)], seguimiento_id=seg_id)
    assert r.status_code == 200, r.text
    # One reactivation and one not-fulfilled item; the old overdue deadline no longer counts.
    assert (await _get(Caso, caso.id)).riesgo_calculado == round(0.2 / 3 + 0.15 / 3, 3)


async def test_an_event_reactivates_the_case_only_once(client, institucion, make_user):
    caso, demanda, compromiso, _, _, _ = await _vigilante(institucion)
    await login(client, (await make_user(Rol.analista)).email)
    r = await client.post(
        f"/api/casos/{caso.id}/eventos", json={"tipo_evento": "bloqueo", "estado": "activo"}
    )
    evento_id = r.json()["id"]
    r = await _reactivar(client, caso.id, [_inc("demanda", demanda)], evento_id=evento_id)
    assert r.status_code == 200, r.text
    async with SessionLocal() as s:
        (await s.get(Caso, caso.id)).estado = "vigilancia"
        await s.commit()
    r = await _reactivar(client, caso.id, [_inc("compromiso", compromiso)], evento_id=evento_id)
    assert r.status_code == 422
    assert r.json()["detail"] == "Este evento ya reactivó el caso."
    assert (await _get(Compromiso, compromiso.id)).estado == EstadoCompromiso.cumplido
