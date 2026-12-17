import uuid

from sqlalchemy import select

from app.core.config import settings
from app.core.db import SessionLocal
from app.models import Acuerdo, Alerta, Auditoria, Caso, CasoHdr, Compromiso, Demanda
from app.models.alerta import NivelAlerta, TipoAlerta
from app.models.base import Origen, Rol
from app.models.demanda import EstadoCompromiso, EstadoDemanda
from app.services.notificaciones import enviar_pendientes
from app.services.respuestas import recalcular_estado
from tests.conftest import SmtpFalso, login
from tests.test_asignacion import _alertas, _caso


async def _cerrar(caso, demanda, compromiso, d=EstadoDemanda.cumplida):
    """Close the items and run the recompute, as every item transition does."""
    async with SessionLocal() as s:
        (await s.get(Demanda, demanda.id)).estado = d
        (await s.get(Compromiso, compromiso.id)).estado = EstadoCompromiso.cumplido
        await s.flush()
        await recalcular_estado(s, caso.id)
        await s.commit()


async def _estado(caso_id):
    async with SessionLocal() as s:
        return (await s.get(Caso, caso_id)).estado


async def _con_hdr(caso_id, fuente="codice2"):
    """Returns the HDR as it appears in the alert (source shown by its label)."""

    nur = f"E-{uuid.uuid4().hex[:6]}"
    async with SessionLocal() as s:
        s.add(CasoHdr(caso_id=caso_id, fuente=fuente, nur=nur, origen="manual"))
        await s.commit()
    return f"{ {'codice2': 'Ministerio', 'codice_emapa': 'EMAPA'}.get(fuente, fuente)} {nur}"


async def test_last_item_fulfilled_moves_case_to_vigilancia_with_notice(institucion, make_user):
    analista = await make_user(Rol.analista)
    caso, demanda, compromiso = await _caso(institucion, estado="derivado")
    hdr = await _con_hdr(caso.id)
    await _cerrar(caso, demanda, compromiso)
    assert await _estado(caso.id) == "vigilancia"
    async with SessionLocal() as s:
        acc = {
            a.accion
            for a in await s.scalars(select(Auditoria).where(Auditoria.objeto_id == str(caso.id)))
        }
    assert "actualizar" in acc
    (alerta,) = await _alertas(caso.id, TipoAlerta.cerrar_codice)
    assert alerta.nivel == NivelAlerta.info and alerta.objeto_tipo == "caso"
    (d,) = [x for x in alerta.destinatarios if x["usuario_id"] == str(analista.id)]
    assert d["hdrs"] == [hdr] and d["email"] == analista.email


async def test_rejected_item_counts_as_closed(institucion):
    caso, demanda, compromiso = await _caso(institucion, estado="en_atencion")
    await _cerrar(caso, demanda, compromiso, d=EstadoDemanda.rechazada)
    assert await _estado(caso.id) == "vigilancia"


async def test_escalated_case_goes_to_vigilancia(institucion):
    caso, demanda, compromiso = await _caso(institucion, estado="escalado")
    await _cerrar(caso, demanda, compromiso)
    assert await _estado(caso.id) == "vigilancia"


async def test_open_item_keeps_the_case(institucion):
    caso, demanda, compromiso = await _caso(institucion, estado="derivado")
    async with SessionLocal() as s:
        (await s.get(Demanda, demanda.id)).estado = EstadoDemanda.cumplida
        await s.flush()
        await recalcular_estado(s, caso.id)
        await s.commit()
    assert await _estado(caso.id) == "derivado"


async def test_case_without_items_never_goes_to_vigilancia(institucion):
    caso, demanda, compromiso = await _caso(institucion, estado="derivado")
    async with SessionLocal() as s:
        await s.delete(await s.get(Compromiso, compromiso.id))
        await s.delete(await s.get(Demanda, demanda.id))
        await s.flush()
        await recalcular_estado(s, caso.id)
        await s.commit()
    assert await _estado(caso.id) == "derivado"


async def test_no_hdr_means_vigilancia_without_alert(institucion, make_user):
    await make_user(Rol.analista)
    caso, demanda, compromiso = await _caso(institucion, estado="derivado")
    await _cerrar(caso, demanda, compromiso)
    assert await _estado(caso.id) == "vigilancia"
    assert await _alertas(caso.id, TipoAlerta.cerrar_codice) == []


async def test_case_already_in_vigilancia_gets_no_second_alert(institucion, make_user):
    await make_user(Rol.analista)
    caso, demanda, compromiso = await _caso(institucion, estado="derivado")
    await _con_hdr(caso.id)
    await _cerrar(caso, demanda, compromiso)
    async with SessionLocal() as s:
        (await s.get(Demanda, demanda.id)).estado = EstadoDemanda.pendiente  # item reopened
        await s.flush()
        assert await recalcular_estado(s, caso.id) is None  # leaving vigilancia is plan 4
        await s.commit()
    assert await _estado(caso.id) == "vigilancia"
    assert len(await _alertas(caso.id, TipoAlerta.cerrar_codice)) == 1


async def test_cerrar_codice_mail(institucion, make_user, monkeypatch):
    monkeypatch.setattr(settings, "smtp_host", "smtp.sigc.test")
    SmtpFalso.enviados = []
    analista = await make_user(Rol.analista)
    caso, demanda, compromiso = await _caso(institucion, estado="derivado")
    hdr = await _con_hdr(caso.id)
    await _cerrar(caso, demanda, compromiso)
    async with SessionLocal() as s:
        await enviar_pendientes(s, smtp=SmtpFalso)
    (m,) = [
        m
        for m in SmtpFalso.enviados
        if m["To"] == analista.email and "Cerrar en CÓDICE" in m["Subject"]
    ]
    assert m["Subject"] == f"[SIGC] Cerrar en CÓDICE: {caso.codigo}"
    cuerpo = m.get_content()
    assert hdr in cuerpo
    assert "El caso pasó a vigilancia: todas sus demandas y compromisos están cumplidos." in cuerpo
    assert "Cierre sus hojas de ruta en CÓDICE; el caso sigue en vigilancia en el SIGC." in cuerpo


async def test_dashboard_counts_vigilancia_apart(client, institucion, make_user):
    caso, demanda, compromiso = await _caso(institucion, estado="derivado")
    await _cerrar(caso, demanda, compromiso)
    analista = await make_user(Rol.analista)
    await login(client, analista.email)
    ind = (await client.get("/api/tablero")).json()["indicadores"]
    assert ind["en_vigilancia"] == 1 and ind["casos_activos"] == 0


async def test_alert_inbox_lists_cerrar_codice(client, institucion, make_user):
    analista = await make_user(Rol.analista)
    caso, demanda, compromiso = await _caso(institucion, estado="derivado")
    await _con_hdr(caso.id)
    await _cerrar(caso, demanda, compromiso)
    await login(client, analista.email)
    items = (await client.get("/api/alertas")).json()["items"]
    (a,) = [i for i in items if i["tipo"] == "cerrar_codice"]
    assert a["caso"]["id"] == str(caso.id)


async def test_emapa_hdr_label(institucion, make_user):
    await make_user(Rol.analista)
    caso, demanda, compromiso = await _caso(institucion, estado="derivado")
    hdr = await _con_hdr(caso.id, "codice_emapa")
    assert hdr.startswith("EMAPA ")
    await _cerrar(caso, demanda, compromiso)
    (alerta,) = await _alertas(caso.id, TipoAlerta.cerrar_codice)
    assert alerta.destinatarios[0]["hdrs"] == [hdr]


async def test_existing_alert_is_replaced_not_duplicated(institucion, make_user):
    await make_user(Rol.analista)
    caso, demanda, compromiso = await _caso(institucion, estado="derivado")
    await _con_hdr(caso.id)
    async with SessionLocal() as s:
        s.add(
            Alerta(
                tipo=TipoAlerta.cerrar_codice, nivel=NivelAlerta.info, objeto_tipo="caso",
                objeto_id=caso.id, destinatarios=[],
            )
        )  # fmt: skip
        await s.commit()
    await _cerrar(caso, demanda, compromiso)
    (alerta,) = await _alertas(caso.id, TipoAlerta.cerrar_codice)
    assert alerta.destinatarios


async def test_open_fulfilment_commitment_keeps_case_out_of_vigilancia(institucion):
    caso, demanda, compromiso = await _caso(institucion, estado="derivado")
    async with SessionLocal() as s:
        ac = Acuerdo(caso_id=caso.id, es_cumplimiento=True, origen=Origen.manual)
        s.add(ac)
        await s.flush()
        s.add(
            Compromiso(
                acuerdo_id=ac.id, texto="Falta cumplir", demanda_id=demanda.id,
                origen=Origen.manual,
            )
        )  # fmt: skip
        await s.commit()
    await _cerrar(caso, demanda, compromiso)
    assert await _estado(caso.id) == "derivado"
