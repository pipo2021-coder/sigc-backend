from datetime import timedelta

from sqlalchemy import select

from app.core.config import settings
from app.core.dates import hoy_la_paz
from app.core.db import SessionLocal
from app.models import Auditoria, Compromiso, Demanda
from app.models.alerta import NivelAlerta, TipoAlerta
from app.models.base import Rol
from app.models.demanda import EstadoCompromiso
from app.services.notificaciones import enviar_pendientes
from tests.conftest import SmtpFalso, login
from tests.test_asignacion import _alertas, _caso, _cuerpo, _unidad


def _devolver(objeto_id, motivo="no_es_competencia", tipo="demanda"):
    return {"objeto_tipo": tipo, "objeto_id": str(objeto_id), "motivo": motivo}


async def _asignada(client, make_user, institucion, **kw):
    analista = await make_user(Rol.analista)
    await login(client, analista.email)
    vice = await _unidad(institucion.id)
    unidad = await _unidad(vice.id)
    _, demanda, compromiso = await _caso(institucion, **kw)
    for o, t in ((demanda, "demanda"), (compromiso, "compromiso")):
        await client.post("/api/asignaciones", json=_cuerpo(o.id, unidad.id, tipo=t))
    return analista, vice, unidad, demanda, compromiso


async def test_liaison_returns_item_and_analyst_is_alerted(client, make_user, institucion):
    analista, vice, unidad, demanda, _ = await _asignada(client, make_user, institucion)
    enlace = await make_user(Rol.entidad, entidad_id=unidad.id)
    await login(client, enlace.email)

    r = await client.post("/api/asignaciones/devolver", json=_devolver(demanda.id))

    assert r.status_code == 204
    async with SessionLocal() as session:
        assert (await session.get(Demanda, demanda.id)).entidad_responsable_id is None
        audit = list(await session.scalars(select(Auditoria).where(Auditoria.accion == "devolver")))
        assert audit[0].despues["motivo"] == "no_es_competencia"
    assert await _alertas(demanda.id, TipoAlerta.asignado) == []
    (alerta,) = await _alertas(demanda.id, TipoAlerta.devuelto)
    assert alerta.nivel == NivelAlerta.advertencia
    assert [d["usuario_id"] for d in alerta.destinatarios] == [str(analista.id)]


async def test_parent_liaison_can_return_and_sibling_gets_404(client, make_user, institucion):
    _, vice, unidad, demanda, compromiso = await _asignada(client, make_user, institucion)
    hermana = await _unidad(vice.id)
    ajeno = await make_user(Rol.entidad, entidad_id=hermana.id)
    await login(client, ajeno.email)
    r = await client.post("/api/asignaciones/devolver", json=_devolver(demanda.id))
    assert r.status_code == 404
    padre = await make_user(Rol.entidad, entidad_id=vice.id)
    await login(client, padre.email)
    r = await client.post(
        "/api/asignaciones/devolver", json=_devolver(compromiso.id, tipo="compromiso")
    )
    assert r.status_code == 204


async def test_unknown_motive_422_and_analyst_403(client, make_user, institucion):
    analista, _, unidad, demanda, _ = await _asignada(client, make_user, institucion)
    r = await client.post("/api/asignaciones/devolver", json=_devolver(demanda.id))
    assert r.status_code == 403
    enlace = await make_user(Rol.entidad, entidad_id=unidad.id)
    await login(client, enlace.email)
    r = await client.post("/api/asignaciones/devolver", json=_devolver(demanda.id, "inventado"))
    assert r.status_code == 422


async def test_returned_mail_names_unit_motive_and_link(
    client, make_user, institucion, monkeypatch
):
    monkeypatch.setattr(settings, "smtp_host", "smtp.sigc.test")
    SmtpFalso.enviados = []
    analista, _, unidad, demanda, _ = await _asignada(client, make_user, institucion)
    enlace = await make_user(Rol.entidad, entidad_id=unidad.id)
    await login(client, enlace.email)
    await client.post("/api/asignaciones/devolver", json=_devolver(demanda.id, "ya_atendido"))
    async with SessionLocal() as session:
        await enviar_pendientes(session, smtp=SmtpFalso)
    (msg,) = [m for m in SmtpFalso.enviados if m["To"] == analista.email]
    assert msg["Subject"].startswith("[SIGC] Devolvieron una demanda: SIGC-")
    cuerpo = msg.get_content()
    assert unidad.nombre in cuerpo and "Ya fue atendido" in cuerpo and "/casos/" in cuerpo


async def test_second_return_replaces_alert(client, make_user, institucion):
    analista, _, unidad, demanda, _ = await _asignada(client, make_user, institucion)
    await client.post("/api/asignaciones", json=_cuerpo(demanda.id, unidad.id))
    enlace = await make_user(Rol.entidad, entidad_id=unidad.id)
    await login(client, enlace.email)
    await client.post("/api/asignaciones/devolver", json=_devolver(demanda.id))
    await login(client, analista.email)
    await client.post("/api/asignaciones", json=_cuerpo(demanda.id, unidad.id))
    await login(client, enlace.email)
    r = await client.post("/api/asignaciones/devolver", json=_devolver(demanda.id, "ya_atendido"))
    assert r.status_code == 204
    (alerta,) = await _alertas(demanda.id, TipoAlerta.devuelto)
    assert alerta.destinatarios[0]["motivo"] == "ya_atendido"


async def test_return_keeps_plazo_interno(client, make_user, institucion):
    _, _, unidad, demanda, _ = await _asignada(client, make_user, institucion)
    plazo = hoy_la_paz() + timedelta(days=5)
    await client.post("/api/asignaciones", json=_cuerpo(demanda.id, unidad.id, plazo))
    enlace = await make_user(Rol.entidad, entidad_id=unidad.id)
    await login(client, enlace.email)
    await client.post("/api/asignaciones/devolver", json=_devolver(demanda.id))
    async with SessionLocal() as session:
        assert (await session.get(Demanda, demanda.id)).plazo_interno == plazo


async def test_sibling_404_on_commitment_and_closed_item_409(client, make_user, institucion):
    _, vice, unidad, demanda, compromiso = await _asignada(client, make_user, institucion)
    ajeno = await make_user(Rol.entidad, entidad_id=(await _unidad(vice.id)).id)
    await login(client, ajeno.email)
    r = await client.post(
        "/api/asignaciones/devolver", json=_devolver(compromiso.id, tipo="compromiso")
    )
    assert r.status_code == 404
    async with SessionLocal() as session:
        (await session.get(Compromiso, compromiso.id)).estado = EstadoCompromiso.cumplido
        await session.commit()
    enlace = await make_user(Rol.entidad, entidad_id=unidad.id)
    await login(client, enlace.email)
    r = await client.post(
        "/api/asignaciones/devolver", json=_devolver(compromiso.id, tipo="compromiso")
    )
    assert r.status_code == 409


async def test_commitment_mail_subject(client, make_user, institucion, monkeypatch):
    monkeypatch.setattr(settings, "smtp_host", "smtp.sigc.test")
    SmtpFalso.enviados = []
    analista, _, unidad, _, compromiso = await _asignada(client, make_user, institucion)
    enlace = await make_user(Rol.entidad, entidad_id=unidad.id)
    await login(client, enlace.email)
    await client.post(
        "/api/asignaciones/devolver", json=_devolver(compromiso.id, tipo="compromiso")
    )
    async with SessionLocal() as session:
        await enviar_pendientes(session, smtp=SmtpFalso)
    (msg,) = [m for m in SmtpFalso.enviados if m["To"] == analista.email]
    assert msg["Subject"].startswith("[SIGC] Devolvieron un compromiso: SIGC-")


async def test_alert_inbox_shows_who_returned_and_why(client, make_user, institucion):
    analista, _, unidad, demanda, _ = await _asignada(client, make_user, institucion)
    enlace = await make_user(Rol.entidad, entidad_id=unidad.id)
    await login(client, enlace.email)
    await client.post("/api/asignaciones/devolver", json=_devolver(demanda.id, "ya_atendido"))

    await login(client, analista.email)
    items = (await client.get("/api/alertas")).json()["items"]
    item = next(a for a in items if a["tipo"] == "devuelto")
    assert item["motivo"] == "Ya fue atendido" and item["unidad"] == unidad.nombre
    assert all("motivo" not in a for a in items if a["tipo"] != "devuelto")


async def test_ficha_exposes_ids_unit_and_closed_flag(client, make_user, institucion):
    analista, _, unidad, demanda, compromiso = await _asignada(client, make_user, institucion)
    caso_id = (await client.get("/api/casos")).json()["items"][0]["id"]
    ficha = (await client.get(f"/api/casos/{caso_id}")).json()
    d = next(x for x in ficha["demandas"] if x["id"] == str(demanda.id))
    todos = [x for a in ficha["acuerdos"] for x in a["compromisos"]]
    k = next(x for x in todos if x["id"] == str(compromiso.id))
    assert d["entidad"]["id"] == str(unidad.id) and d["cerrado"] is False
    assert k["entidad"]["nombre"] == unidad.nombre and k["cerrado"] is False


async def test_ficha_puede_devolver_is_per_item_and_role(client, make_user, institucion):
    analista, vice, unidad_a, demanda, compromiso = await _asignada(client, make_user, institucion)
    unidad_b = await _unidad(vice.id)
    await client.post(
        "/api/asignaciones", json=_cuerpo(compromiso.id, unidad_b.id, tipo="compromiso")
    )
    caso_id = (await client.get("/api/casos")).json()["items"][0]["id"]

    async def flags():
        f = (await client.get(f"/api/casos/{caso_id}")).json()
        return (
            f["demandas"][0]["puede_devolver"],
            f["acuerdos"][0]["compromisos"][0]["puede_devolver"],
        )

    assert await flags() == (False, False)  # analyst
    await login(client, (await make_user(Rol.entidad, entidad_id=unidad_a.id)).email)
    assert await flags() == (True, False)
    await login(client, (await make_user(Rol.entidad, entidad_id=vice.id)).email)
    assert await flags() == (True, True)
