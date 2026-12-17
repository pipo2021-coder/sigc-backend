import uuid
from datetime import date, timedelta

from sqlalchemy import select

from app.agents.deadlines.agent import run
from app.core.config import settings
from app.core.dates import hoy_la_paz, plazo_efectivo
from app.core.db import SessionLocal
from app.models import Acuerdo, Alerta, Caso, Compromiso, Demanda, MotivoDevolucion
from app.models.alerta import NivelAlerta, TipoAlerta
from app.models.base import Alcance, Origen, Rol
from app.models.caso import TipoOrigen
from app.services.notificaciones import enviar_pendientes
from tests.conftest import SmtpFalso, codigo_caso, login


def test_effective_deadline_prefers_the_internal_one():
    d = Demanda(plazo=date(2026, 5, 1), plazo_interno=date(2026, 4, 1))
    assert plazo_efectivo(d) == date(2026, 4, 1)
    assert plazo_efectivo(Demanda(plazo=date(2026, 5, 1))) == date(2026, 5, 1)
    c = Compromiso(fecha_limite=date(2026, 5, 1), plazo_interno=date(2026, 4, 1))
    assert plazo_efectivo(c) == date(2026, 4, 1)
    assert plazo_efectivo(Compromiso(fecha_limite=date(2026, 5, 1))) == date(2026, 5, 1)
    assert plazo_efectivo(Demanda()) is None


async def _caso(session, institucion_id):
    caso = Caso(
        id=uuid.uuid4(),
        codigo=codigo_caso(),
        tipo_origen=TipoOrigen.acuerdo,
        titulo="Caso plazo interno",
        estado="acuerdo",
        alcance=Alcance.nacional,
        institucion_propietaria_id=institucion_id,
        origen=Origen.manual,
    )
    acuerdo = Acuerdo(id=uuid.uuid4(), caso_id=caso.id, origen=Origen.manual)
    session.add_all([caso, acuerdo])
    await session.flush()
    return caso, acuerdo


async def test_internal_deadline_drives_agent_and_api(client, institucion, make_user):
    hoy = hoy_la_paz()
    externo = hoy + timedelta(days=30)
    async with SessionLocal() as session:
        caso, acuerdo = await _caso(session, institucion.id)
        demanda = Demanda(
            caso_id=caso.id,
            numero=1,
            texto="Interna cerca",
            plazo=externo,
            plazo_interno=hoy + timedelta(days=1),
            origen=Origen.manual,
        )
        session.add(demanda)
        await session.commit()
        await run(session, hoy)
        tipos = list(
            await session.scalars(select(Alerta.tipo).where(Alerta.objeto_id == demanda.id))
        )
    assert tipos == [TipoAlerta.por_vencer]

    await login(client, (await make_user(Rol.analista)).email)
    items = (await client.get("/api/compromisos")).json()["items"]
    item = next(i for i in items if i["texto"] == "Interna cerca")
    assert item["situacion"] == "por_vencer"
    assert item["plazo"] == (hoy + timedelta(days=1)).isoformat()
    assert item["plazo_externo"] == externo.isoformat()


async def test_overdue_internal_deadline_counts_in_the_dashboard(client, institucion, make_user):
    hoy = hoy_la_paz()
    await login(client, (await make_user(Rol.analista)).email)
    antes = (await client.get("/api/tablero")).json()["indicadores"]["compromisos_vencidos"]
    async with SessionLocal() as session:
        caso, acuerdo = await _caso(session, institucion.id)
        session.add(
            Compromiso(
                acuerdo_id=acuerdo.id,
                texto="Interno vencido",
                fecha_limite=hoy + timedelta(days=20),
                plazo_interno=hoy - timedelta(days=1),
                origen=Origen.manual,
            )
        )
        await session.commit()
    t = (await client.get("/api/tablero")).json()
    assert t["indicadores"]["compromisos_vencidos"] == antes + 1


async def test_return_reason_catalog_is_seeded_and_served(client, make_user):
    async with SessionLocal() as session:
        codigos = set(await session.scalars(select(MotivoDevolucion.codigo)))
    assert codigos == {"no_es_competencia", "otra_unidad", "falta_informacion", "ya_atendido"}
    await login(client, (await make_user(Rol.analista)).email)
    cat = (await client.get("/api/catalogos")).json()
    assert {m["codigo"] for m in cat["motivos_devolucion"]} == codigos


async def _con_interno(institucion, tipo_alerta=None):
    hoy = hoy_la_paz()
    externo, interno = hoy + timedelta(days=30), hoy + timedelta(days=1)
    async with SessionLocal() as session:
        caso, acuerdo = await _caso(session, institucion.id)
        d = Demanda(
            caso_id=caso.id,
            numero=1,
            texto="Demanda interna",
            plazo=externo,
            plazo_interno=interno,
            origen=Origen.manual,
        )
        c = Compromiso(
            acuerdo_id=acuerdo.id,
            texto="Compromiso interno",
            fecha_limite=externo,
            plazo_interno=interno,
            origen=Origen.manual,
        )
        session.add_all([d, c])
        await session.flush()
        if tipo_alerta:
            session.add(
                Alerta(
                    tipo=tipo_alerta,
                    nivel=NivelAlerta.advertencia,
                    objeto_tipo="demanda",
                    objeto_id=d.id,
                    destinatarios=[{"usuario_id": str(uuid.uuid4()), "email": "i@sigc.test"}],
                )
            )
        await session.commit()
        return caso, d, externo, interno


async def test_mail_shows_the_effective_deadline(institucion, monkeypatch):
    monkeypatch.setattr(settings, "smtp_host", "smtp.sigc.test")
    SmtpFalso.enviados = []
    _, _, _, interno = await _con_interno(institucion, TipoAlerta.por_vencer)
    async with SessionLocal() as session:
        await enviar_pendientes(session, smtp=SmtpFalso)
    mios = [m for m in SmtpFalso.enviados if m["To"] == "i@sigc.test"]
    assert interno.strftime("%d/%m/%Y") in mios[0].get_content()


async def test_alert_inbox_and_case_file_show_effective_and_external(
    client, institucion, make_user
):
    _, d, externo, interno = await _con_interno(institucion)
    ana = await make_user(Rol.analista)
    async with SessionLocal() as session:
        a = Alerta(
            tipo=TipoAlerta.por_vencer,
            nivel=NivelAlerta.advertencia,
            objeto_tipo="demanda",
            objeto_id=d.id,
            destinatarios=[{"usuario_id": str(ana.id), "email": ana.email}],
        )
        session.add(a)
        await session.commit()
        caso_id = d.caso_id
    await login(client, ana.email)
    item = (await client.get("/api/alertas")).json()["items"][0]
    assert item["plazo"] == interno.isoformat() and item["plazo_externo"] == externo.isoformat()

    ficha = (await client.get(f"/api/casos/{caso_id}")).json()
    dem = ficha["demandas"][0]
    assert (dem["plazo"], dem["plazo_externo"], dem["plazo_interno"]) == (
        interno.isoformat(),
        externo.isoformat(),
        interno.isoformat(),
    )
    com = ficha["acuerdos"][0]["compromisos"][0]
    assert com["plazo"] == interno.isoformat() and com["plazo_externo"] == externo.isoformat()
