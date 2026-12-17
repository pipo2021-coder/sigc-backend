import uuid

from app.core.db import SessionLocal
from app.models import Alerta
from app.models.alerta import NivelAlerta, TipoAlerta
from app.models.base import Rol
from tests.conftest import login
from tests.test_deadlines import _caso


async def _alerta_para(institucion, *usuarios):
    async with SessionLocal() as session:
        vencida, _ = await _caso(session, institucion.id, None)
        alerta = Alerta(
            tipo=TipoAlerta.vencido,
            nivel=NivelAlerta.critica,
            objeto_tipo="demanda",
            objeto_id=vencida.id,
            destinatarios=[
                {"usuario_id": str(u.id), "email": u.email, "nombre": u.nombre} for u in usuarios
            ],
        )
        session.add(alerta)
        await session.commit()
        return alerta.id


async def test_each_user_sees_and_reads_only_their_alerts(client, institucion, make_user):
    ana = await make_user(Rol.analista)
    beto = await make_user(Rol.analista)
    ajeno = await make_user(Rol.analista)
    alerta_id = await _alerta_para(institucion, ana, beto)

    await login(client, ana.email)
    mias = (await client.get("/api/alertas")).json()
    item = next(a for a in mias["items"] if a["id"] == str(alerta_id))
    assert item["leida"] is False and item["caso"]["codigo"].startswith("SIGC-2026-")
    assert item["texto"] == "Vencida y pendiente" and item["plazo"] == "2026-03-07"
    antes = (await client.get("/api/alertas/contador")).json()["no_leidas"]
    assert (await client.post(f"/api/alertas/{alerta_id}/leida")).status_code == 204
    assert (await client.get("/api/alertas/contador")).json()["no_leidas"] == antes - 1

    # Reading it is personal: the other recipient still has it unread.
    await login(client, beto.email)
    de_beto = (await client.get("/api/alertas")).json()["items"]
    assert next(a for a in de_beto if a["id"] == str(alerta_id))["leida"] is False

    # Someone who is not a recipient neither sees it nor can mark it.
    await login(client, ajeno.email)
    ajenas = (await client.get("/api/alertas")).json()["items"]
    assert str(alerta_id) not in {a["id"] for a in ajenas}
    assert (await client.post(f"/api/alertas/{alerta_id}/leida")).status_code == 404


async def test_alerts_require_a_session(client):
    assert (await client.get("/api/alertas")).status_code == 401
    assert (await client.post(f"/api/alertas/{uuid.uuid4()}/leida")).status_code == 401


async def test_respondido_alert_exposes_unit_and_cite(client, institucion, make_user):
    ana = await make_user(Rol.analista)
    async with SessionLocal() as session:
        vencida, _ = await _caso(session, institucion.id, None)
        session.add(
            Alerta(
                tipo=TipoAlerta.respondido,
                nivel=NivelAlerta.info,
                objeto_tipo="demanda",
                objeto_id=vencida.id,
                destinatarios=[
                    {
                        "usuario_id": str(ana.id), "email": ana.email, "nombre": ana.nombre,
                        "unidad_id": str(institucion.id), "cite": "MMAyA-DGP-123/2026",
                    }
                ],
            )
        )  # fmt: skip
        await session.commit()
    await login(client, ana.email)
    item = next(
        a for a in (await client.get("/api/alertas")).json()["items"] if a["tipo"] == "respondido"
    )
    assert item["unidad"] == institucion.nombre and item["cite"] == "MMAyA-DGP-123/2026"


async def test_the_daily_report_alert_reads_as_the_report_of_its_day(
    client, institucion, make_user
):
    # B6-14: the bell lists the report, so it needs a text of its own (it had none)
    from datetime import date

    from app.core.dates import LA_PAZ

    autoridad = await make_user(Rol.autoridad)
    async with SessionLocal() as session:
        alerta = Alerta(
            tipo=TipoAlerta.reporte_urgente,
            nivel=NivelAlerta.info,
            objeto_tipo="usuario",
            objeto_id=uuid.uuid5(autoridad.id, date.today().isoformat()),
            destinatarios=[{"usuario_id": str(autoridad.id), "email": autoridad.email}],
        )
        session.add(alerta)
        await session.commit()
        dia = alerta.created_at.astimezone(LA_PAZ)

    try:
        await login(client, autoridad.email)
        [item] = (await client.get("/api/alertas")).json()["items"]
        assert item["tipo"] == "reporte_urgente"
        assert item["texto"] == f"Reporte diario del {dia:%d/%m}: lo urgente de hoy"
    finally:
        # pending and without the mail text: another test's sender would pick it up and crash
        async with SessionLocal() as session:
            await session.delete(await session.get(Alerta, alerta.id))
            await session.commit()
