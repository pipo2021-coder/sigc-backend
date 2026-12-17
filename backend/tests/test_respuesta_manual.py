import uuid
from datetime import timedelta

from app.core.config import settings
from app.core.dates import hoy_la_paz
from app.core.db import SessionLocal
from app.models import Caso, CasoDocumento, Demanda, Documento, Entidad, Respuesta
from app.models.alerta import NivelAlerta, TipoAlerta
from app.models.base import Alcance, Calidad, Origen, Rol
from app.services.notificaciones import enviar_pendientes
from tests.conftest import SmtpFalso, login
from tests.test_asignacion import _alertas, _caso, _cuerpo, _unidad
from tests.test_devolucion import _asignada


def _manual(item_id, tipo="demanda", **extra):
    return {
        f"{tipo}_id": str(item_id), "cite": "MMAyA-001/2026", "fecha": hoy_la_paz().isoformat(),
        **extra,
    }  # fmt: skip


async def test_manual_response_counts_and_derives_case_respondido(client, make_user, institucion):
    _, _, unidad, demanda, compromiso = await _asignada(client, make_user, institucion)
    r = await client.post("/api/respuestas", json=_manual(demanda.id))
    assert r.status_code == 201
    assert r.json()["cite"] == "MMAyA-001/2026" and r.json()["origen"] == "manual"
    assert r.json()["entidad"]["id"] == str(unidad.id)
    r = await client.post("/api/respuestas", json=_manual(compromiso.id, "compromiso"))
    assert r.status_code == 201
    async with SessionLocal() as s:
        row = await s.get(Respuesta, uuid.UUID(r.json()["id"]))
        assert row.calidad == Calidad.validado and row.entidad_id == unidad.id
        caso_id = (await s.get(Demanda, demanda.id)).caso_id
        assert (await s.get(Caso, caso_id)).estado == "respondido"


async def test_two_manual_responses_without_codice_ids_both_saved(client, make_user, institucion):
    _, _, _, demanda, _ = await _asignada(client, make_user, institucion)
    assert (await client.post("/api/respuestas", json=_manual(demanda.id))).status_code == 201
    assert (await client.post("/api/respuestas", json=_manual(demanda.id))).status_code == 201


async def test_response_before_assignment_422(client, make_user, institucion):
    _, _, _, demanda, _ = await _asignada(client, make_user, institucion)
    ayer = (hoy_la_paz() - timedelta(days=1)).isoformat()
    r = await client.post("/api/respuestas", json=_manual(demanda.id, fecha=ayer))
    assert (
        r.status_code == 422 and r.json()["detail"] == "La respuesta es anterior a la asignación."
    )


async def test_item_without_unit_422(client, make_user, institucion):
    await login(client, (await make_user(Rol.analista)).email)
    _, demanda, _ = await _caso(institucion)
    r = await client.post("/api/respuestas", json=_manual(demanda.id))
    assert r.status_code == 422 and r.json()["detail"] == "El ítem no tiene unidad asignada."


async def test_document_must_belong_to_the_case(client, make_user, institucion):
    _, _, _, demanda, _ = await _asignada(client, make_user, institucion)
    async with SessionLocal() as s:
        doc = Documento(tipo="pliego", archivo_path="x", sha256=uuid.uuid4().hex * 2)
        s.add(doc)
        await s.commit()
    r = await client.post("/api/respuestas", json=_manual(demanda.id, documento_id=str(doc.id)))
    assert r.status_code == 422
    async with SessionLocal() as s:
        caso_id = (await s.get(Demanda, demanda.id)).caso_id
        s.add(CasoDocumento(caso_id=caso_id, documento_id=doc.id, origen=Origen.manual))
        await s.commit()
    r = await client.post("/api/respuestas", json=_manual(demanda.id, documento_id=str(doc.id)))
    assert r.status_code == 201


async def test_consulta_role_403(client, make_user, institucion):
    _, _, _, demanda, _ = await _asignada(client, make_user, institucion)
    await login(client, (await make_user(Rol.consulta)).email)
    assert (await client.post("/api/respuestas", json=_manual(demanda.id))).status_code == 403


async def test_parcial_alerts_the_unit_liaison_and_satisface_clears_it(
    client, make_user, institucion, monkeypatch
):
    monkeypatch.setattr(settings, "smtp_host", "smtp.sigc.test")
    SmtpFalso.enviados = []
    analista, _, unidad, demanda, _ = await _asignada(client, make_user, institucion)
    enlace = await make_user(Rol.entidad, entidad_id=unidad.id)
    await login(client, analista.email)
    rid = (await client.post("/api/respuestas", json=_manual(demanda.id))).json()["id"]

    r = await client.post(f"/api/respuestas/{rid}/evaluar", json={"resultado": "parcial"})
    assert r.status_code == 200
    (alerta,) = await _alertas(demanda.id, TipoAlerta.observado)
    assert alerta.nivel == NivelAlerta.advertencia
    (d,) = alerta.destinatarios
    assert d["usuario_id"] == str(enlace.id) and d["cite"] == "MMAyA-001/2026"
    assert d["resultado"] == "parcial" and d["unidad_id"] == str(unidad.id)

    async with SessionLocal() as s:
        await enviar_pendientes(s, smtp=SmtpFalso)
    (msg,) = [m for m in SmtpFalso.enviados if m["To"] == enlace.email]
    assert msg["Subject"].startswith("[SIGC] Respuesta observada: SIGC-")
    cuerpo = msg.get_content()
    assert "Agua potable" in cuerpo and "MMAyA-001/2026" in cuerpo and "Atiende en parte" in cuerpo

    await client.post(f"/api/respuestas/{rid}/evaluar", json={"resultado": "no_satisface"})
    (alerta,) = await _alertas(demanda.id, TipoAlerta.observado)  # replaced, not duplicated
    assert alerta.destinatarios[0]["resultado"] == "no_satisface"
    await client.post(
        f"/api/respuestas/{rid}/evaluar",
        json={"resultado": "satisface", "cumplimiento": {"tipo": "en_el_acto"}},
    )
    assert await _alertas(demanda.id, TipoAlerta.observado) == []


async def _observada(client, make_user, institucion):
    analista, vice, unidad, demanda, _ = await _asignada(client, make_user, institucion)
    await make_user(Rol.entidad, entidad_id=unidad.id)
    rid = (await client.post("/api/respuestas", json=_manual(demanda.id))).json()["id"]
    await client.post(f"/api/respuestas/{rid}/evaluar", json={"resultado": "parcial"})
    assert len(await _alertas(demanda.id, TipoAlerta.observado)) == 1
    return analista, vice, unidad, demanda


async def test_observado_deleted_on_reassign_to_another_unit(client, make_user, institucion):
    _, vice, _, demanda = await _observada(client, make_user, institucion)
    otra = await _unidad(vice.id)
    r = await client.post("/api/asignaciones", json=_cuerpo(demanda.id, otra.id))
    assert r.status_code == 200
    assert await _alertas(demanda.id, TipoAlerta.observado) == []


async def test_observado_deleted_on_devolver(client, make_user, institucion):
    _, _, unidad, demanda = await _observada(client, make_user, institucion)
    enlace = await make_user(Rol.entidad, entidad_id=unidad.id)
    await login(client, enlace.email)
    body = {"objeto_tipo": "demanda", "objeto_id": str(demanda.id), "motivo": "no_es_competencia"}
    assert (await client.post("/api/asignaciones/devolver", json=body)).status_code == 204
    assert await _alertas(demanda.id, TipoAlerta.observado) == []


async def test_stale_response_evaluated_parcial_creates_no_alert(client, make_user, institucion):
    _, _, unidad, demanda, _ = await _asignada(client, make_user, institucion)
    await make_user(Rol.entidad, entidad_id=unidad.id)
    vieja = await _unidad(institucion.id)
    async with SessionLocal() as s:
        r = Respuesta(
            entidad_id=vieja.id, fecha=hoy_la_paz(), cite="VIEJA", origen=Origen.codice,
            demanda_id=demanda.id,
        )  # fmt: skip
        s.add(r)
        await s.commit()
    res = await client.post(f"/api/respuestas/{r.id}/evaluar", json={"resultado": "parcial"})
    assert res.status_code == 200
    assert await _alertas(demanda.id, TipoAlerta.observado) == []


async def test_no_alert_when_item_already_closed_by_another_response(
    client, make_user, institucion
):
    _, _, unidad, demanda, _ = await _asignada(client, make_user, institucion)
    await make_user(Rol.entidad, entidad_id=unidad.id)
    a = (await client.post("/api/respuestas", json=_manual(demanda.id))).json()["id"]
    b = (await client.post("/api/respuestas", json=_manual(demanda.id))).json()["id"]
    await client.post(
        f"/api/respuestas/{a}/evaluar",
        json={"resultado": "satisface", "cumplimiento": {"tipo": "en_el_acto"}},
    )
    await client.post(f"/api/respuestas/{b}/evaluar", json={"resultado": "parcial"})
    assert await _alertas(demanda.id, TipoAlerta.observado) == []


async def test_no_alert_without_enlaces(client, make_user, institucion):
    _, _, _, demanda, _ = await _asignada(client, make_user, institucion)
    rid = (await client.post("/api/respuestas", json=_manual(demanda.id))).json()["id"]
    await client.post(f"/api/respuestas/{rid}/evaluar", json={"resultado": "parcial"})
    assert await _alertas(demanda.id, TipoAlerta.observado) == []


async def test_future_date_422(client, make_user, institucion):
    _, _, _, demanda, _ = await _asignada(client, make_user, institucion)
    manana = (hoy_la_paz() + timedelta(days=1)).isoformat()
    r = await client.post("/api/respuestas", json=_manual(demanda.id, fecha=manana))
    assert r.status_code == 422  # rejected by the request schema (RespuestaManualIn)


async def test_invisible_case_404(client, make_user, institucion):
    _, _, _, demanda, _ = await _asignada(client, make_user, institucion)
    async with SessionLocal() as s:
        otra = Entidad(
            nombre=f"Otra {uuid.uuid4().hex[:6]}", nivel=Alcance.nacional, origen=Origen.manual
        )
        s.add(otra)
        await s.commit()
    ajeno = await make_user(Rol.analista, institucion_id=otra.id)
    await login(client, ajeno.email)
    assert (await client.post("/api/respuestas", json=_manual(demanda.id))).status_code == 404


async def test_stale_response_evaluation_keeps_the_current_alert(client, make_user, institucion):
    _, _, unidad, demanda = await _observada(client, make_user, institucion)
    vieja = await _unidad(institucion.id)
    async with SessionLocal() as s:
        r = Respuesta(
            entidad_id=vieja.id, fecha=hoy_la_paz(), cite="VIEJA", origen=Origen.codice,
            demanda_id=demanda.id,
        )  # fmt: skip
        s.add(r)
        await s.commit()
    res = await client.post(
        f"/api/respuestas/{r.id}/evaluar",
        json={"resultado": "satisface", "cumplimiento": {"tipo": "en_el_acto"}},
    )
    assert res.status_code == 200
    assert len(await _alertas(demanda.id, TipoAlerta.observado)) == 1


async def test_entidad_response_is_original_analyst_validated(client, make_user, institucion):
    _, _, unidad, demanda, compromiso = await _asignada(client, make_user, institucion)
    r = await client.post("/api/respuestas", json=_manual(demanda.id))  # the analyst
    async with SessionLocal() as s:
        assert (await s.get(Respuesta, uuid.UUID(r.json()["id"]))).calidad == Calidad.validado
    enlace = await make_user(Rol.entidad, entidad_id=unidad.id)
    await login(client, enlace.email)
    r = await client.post("/api/respuestas", json=_manual(compromiso.id, "compromiso"))
    assert r.status_code == 201, r.text
    async with SessionLocal() as s:
        assert (await s.get(Respuesta, uuid.UUID(r.json()["id"]))).calidad == Calidad.original
