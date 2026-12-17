import uuid
from datetime import date, timedelta

from sqlalchemy import select

from app.agents.deadlines.agent import run as run_deadlines
from app.core.config import settings
from app.core.dates import hoy_la_paz
from app.core.db import SessionLocal
from app.models import Acuerdo, Alerta, Auditoria, Caso, Compromiso, Demanda, Entidad
from app.models.alerta import NivelAlerta, TipoAlerta
from app.models.base import Alcance, Origen, Rol
from app.models.caso import TipoOrigen
from app.models.demanda import EstadoCompromiso
from app.services.notificaciones import enviar_pendientes
from tests.conftest import SmtpFalso, codigo_caso, login


async def _unidad(padre_id, **extra) -> Entidad:
    async with SessionLocal() as session:
        e = Entidad(
            nombre=f"Unidad {uuid.uuid4().hex[:6]}",
            nivel=Alcance.nacional,
            origen=Origen.manual,
            padre_id=padre_id,
            **extra,
        )
        session.add(e)
        await session.commit()
        return e


async def _caso(institucion, estado="recibido", plazo=None, **extra):
    async with SessionLocal() as session:
        caso = Caso(
            id=uuid.uuid4(),
            codigo=codigo_caso(),
            tipo_origen=TipoOrigen.acuerdo,
            titulo="Caso de asignación",
            estado=estado,
            alcance=Alcance.nacional,
            institucion_propietaria_id=institucion.id,
            origen=Origen.manual,
            **extra,
        )
        demanda = Demanda(
            id=uuid.uuid4(),
            caso_id=caso.id,
            numero=1,
            texto="Agua potable para la comunidad",
            plazo=plazo,
            origen=Origen.manual,
        )
        acuerdo = Acuerdo(id=uuid.uuid4(), caso_id=caso.id, origen=Origen.manual)
        compromiso = Compromiso(
            id=uuid.uuid4(),
            acuerdo_id=acuerdo.id,
            texto="Construir el pozo",
            origen=Origen.manual,
        )
        session.add_all([caso, demanda, acuerdo, compromiso])
        await session.commit()
        return caso, demanda, compromiso


async def _analista(client, make_user):
    a = await make_user(Rol.analista)
    await login(client, a.email)
    return a


def _cuerpo(objeto_id, entidad_id, plazo=None, tipo="demanda"):
    return {
        "objeto_tipo": tipo,
        "objeto_id": str(objeto_id),
        "entidad_id": str(entidad_id),
        "plazo_interno": plazo.isoformat() if plazo else None,
    }


async def _alertas(objeto_id, tipo):
    async with SessionLocal() as session:
        return list(
            await session.scalars(
                select(Alerta).where(Alerta.objeto_id == objeto_id, Alerta.tipo == tipo)
            )
        )


async def test_assign_alerts_the_unit_liaison_not_the_parent_and_derives_the_case(
    client, make_user, institucion
):
    await _analista(client, make_user)
    vice = await _unidad(institucion.id)
    unidad = await _unidad(vice.id)
    propio = await make_user(Rol.entidad, entidad_id=unidad.id)
    await make_user(Rol.entidad, entidad_id=vice.id)
    caso, demanda, _ = await _caso(institucion)
    plazo = hoy_la_paz() + timedelta(days=5)

    r = await client.post("/api/asignaciones", json=_cuerpo(demanda.id, unidad.id, plazo))

    assert r.status_code == 200
    assert r.json()["entidad"]["id"] == str(unidad.id) and r.json()["avisos"] == []
    (alerta,) = await _alertas(demanda.id, TipoAlerta.asignado)
    assert alerta.nivel == NivelAlerta.info
    assert [d["usuario_id"] for d in alerta.destinatarios] == [str(propio.id)]
    async with SessionLocal() as session:
        d = await session.get(Demanda, demanda.id)
        assert d.entidad_responsable_id == unidad.id and d.plazo_interno == plazo
        assert (await session.get(Caso, caso.id)).estado == "derivado"
        assert await session.scalar(
            select(Auditoria.id).where(
                Auditoria.objeto_tipo == "demanda", Auditoria.objeto_id == str(demanda.id)
            )
        )


async def test_reassign_replaces_the_alert_even_if_the_old_one_was_read(
    client, make_user, institucion
):
    await _analista(client, make_user)
    u1, u2 = await _unidad(institucion.id), await _unidad(institucion.id)
    await make_user(Rol.entidad, entidad_id=u1.id)
    nuevo = await make_user(Rol.entidad, entidad_id=u2.id)
    _, demanda, _ = await _caso(institucion)
    await client.post("/api/asignaciones", json=_cuerpo(demanda.id, u1.id))
    async with SessionLocal() as session:
        (vieja,) = await _alertas(demanda.id, TipoAlerta.asignado)
        vieja = await session.get(Alerta, vieja.id)
        vieja.leida_por = [d["usuario_id"] for d in vieja.destinatarios]
        await session.commit()

    r = await client.post("/api/asignaciones", json=_cuerpo(demanda.id, u2.id))
    assert r.status_code == 200

    (alerta,) = await _alertas(demanda.id, TipoAlerta.asignado)
    assert [d["usuario_id"] for d in alerta.destinatarios] == [str(nuevo.id)]
    assert alerta.leida_por == []


async def test_changing_the_deadline_drops_the_unread_reminder_but_keeps_a_read_one(
    client, make_user, institucion
):
    await _analista(client, make_user)
    unidad = await _unidad(institucion.id)
    hoy = hoy_la_paz()
    _, demanda, compromiso = await _caso(institucion, plazo=hoy + timedelta(days=3))
    async with SessionLocal() as session:
        for objeto, tipo, leida in ((demanda, "demanda", []), (compromiso, "compromiso", ["x"])):
            session.add(
                Alerta(
                    tipo=TipoAlerta.por_vencer,
                    nivel=NivelAlerta.advertencia,
                    objeto_tipo=tipo,
                    objeto_id=objeto.id,
                    destinatarios=[],
                    leida_por=leida,
                )
            )
        compromiso_row = await session.get(Compromiso, compromiso.id)
        compromiso_row.fecha_limite = hoy + timedelta(days=3)
        await session.commit()
    nuevo = hoy + timedelta(days=1)

    await client.post("/api/asignaciones", json=_cuerpo(demanda.id, unidad.id, nuevo))
    await client.post(
        "/api/asignaciones", json=_cuerpo(compromiso.id, unidad.id, nuevo, "compromiso")
    )

    assert await _alertas(demanda.id, TipoAlerta.por_vencer) == []
    assert len(await _alertas(compromiso.id, TipoAlerta.por_vencer)) == 1


async def test_root_is_rejected(client, make_user, institucion):
    await _analista(client, make_user)
    _, demanda, _ = await _caso(institucion)
    r = await client.post("/api/asignaciones", json=_cuerpo(demanda.id, institucion.id))
    assert r.status_code == 400
    assert r.json()["detail"] == "Elija una unidad: no se puede asignar a toda la institución."


async def test_unit_of_another_institution_is_404(client, make_user, institucion):
    await _analista(client, make_user)
    ajena = await _unidad(None)
    _, demanda, _ = await _caso(institucion)
    r = await client.post("/api/asignaciones", json=_cuerpo(demanda.id, ajena.id))
    assert r.status_code == 404


async def test_closed_item_is_409(client, make_user, institucion):
    await _analista(client, make_user)
    unidad = await _unidad(institucion.id)
    _, _, compromiso = await _caso(institucion)
    async with SessionLocal() as session:
        (await session.get(Compromiso, compromiso.id)).estado = EstadoCompromiso.cumplido
        await session.commit()
    r = await client.post(
        "/api/asignaciones", json=_cuerpo(compromiso.id, unidad.id, tipo="compromiso")
    )
    assert r.status_code == 409


async def test_past_internal_deadline_is_422(client, make_user, institucion):
    await _analista(client, make_user)
    unidad = await _unidad(institucion.id)
    _, demanda, _ = await _caso(institucion)
    r = await client.post(
        "/api/asignaciones",
        json=_cuerpo(demanda.id, unidad.id, hoy_la_paz() - timedelta(days=1)),
    )
    assert r.status_code == 422
    assert r.json()["detail"] == "El plazo interno no puede ser anterior a hoy."


async def test_internal_deadline_after_the_external_one_warns_but_saves(
    client, make_user, institucion
):
    await _analista(client, make_user)
    unidad = await _unidad(institucion.id)
    hoy = hoy_la_paz()
    _, demanda, _ = await _caso(institucion, plazo=hoy + timedelta(days=2))
    r = await client.post(
        "/api/asignaciones", json=_cuerpo(demanda.id, unidad.id, hoy + timedelta(days=4))
    )
    assert r.status_code == 200
    assert r.json()["avisos"] == [
        "El plazo interno es posterior al plazo externo.",
        "La unidad no tiene enlaces activos; nadie recibió la notificación.",
    ]


async def test_options_list_current_units_without_the_root(client, make_user, institucion):
    await _analista(client, make_user)
    vigente = await _unidad(institucion.id, sigla="VIG")
    viejo = await _unidad(institucion.id, vigente=False)
    r = await client.get("/api/unidades/opciones")
    ids = {u["id"] for u in r.json()}
    assert str(vigente.id) in ids and str(viejo.id) not in ids and str(institucion.id) not in ids


async def test_assigned_mail_has_subject_deadline_and_hdr(
    client, make_user, institucion, monkeypatch
):
    monkeypatch.setattr(settings, "smtp_host", "smtp.sigc.test")
    SmtpFalso.enviados = []
    await _analista(client, make_user)
    unidad = await _unidad(institucion.id)
    enlace = await make_user(Rol.entidad, entidad_id=unidad.id)
    caso, demanda, _ = await _caso(institucion, codice_expediente="codice2:ABC-123")
    plazo = date(2099, 1, 15)
    await client.post("/api/asignaciones", json=_cuerpo(demanda.id, unidad.id, plazo))

    async with SessionLocal() as session:
        await enviar_pendientes(session, smtp=SmtpFalso)

    (msg,) = [m for m in SmtpFalso.enviados if m["To"] == enlace.email]
    assert msg["Subject"] == f"[SIGC] Se le asignó una demanda: {caso.codigo}"
    cuerpo = msg.get_content()
    assert "Agua potable para la comunidad" in cuerpo and "15/01/2099" in cuerpo
    assert "La nota llega por CÓDICE con la hoja de ruta ABC-123." in cuerpo
    assert f"/casos/{caso.id}" in cuerpo


async def test_non_current_unit_is_404(client, make_user, institucion):
    await _analista(client, make_user)
    vieja = await _unidad(institucion.id, vigente=False)
    _, demanda, _ = await _caso(institucion)
    r = await client.post("/api/asignaciones", json=_cuerpo(demanda.id, vieja.id))
    assert r.status_code == 404 and r.json()["detail"] == "Unidad no encontrada."


async def test_case_not_visible_is_404(client, make_user, institucion):
    await _analista(client, make_user)
    unidad = await _unidad(institucion.id)
    otra = await _unidad(None)
    _, demanda, _ = await _caso(otra)
    r = await client.post("/api/asignaciones", json=_cuerpo(demanda.id, unidad.id))
    assert r.status_code == 404


async def test_overdue_alert_is_untouched_when_only_the_deadline_changes(
    client, make_user, institucion
):
    await _analista(client, make_user)
    unidad = await _unidad(institucion.id)
    _, demanda, _ = await _caso(institucion, plazo=hoy_la_paz() + timedelta(days=3))
    await client.post("/api/asignaciones", json=_cuerpo(demanda.id, unidad.id))
    async with SessionLocal() as session:
        session.add(
            Alerta(
                tipo=TipoAlerta.vencido,
                nivel=NivelAlerta.critica,
                objeto_tipo="demanda",
                objeto_id=demanda.id,
                destinatarios=[],
            )
        )
        await session.commit()
    await client.post(
        "/api/asignaciones",
        json=_cuerpo(demanda.id, unidad.id, hoy_la_paz() + timedelta(days=1)),
    )
    assert len(await _alertas(demanda.id, TipoAlerta.vencido)) == 1


async def _alerta(objeto_id, tipo, leida=None):
    async with SessionLocal() as session:
        session.add(
            Alerta(
                tipo=tipo,
                nivel=NivelAlerta.critica,
                objeto_tipo="demanda",
                objeto_id=objeto_id,
                destinatarios=[],
                leida_por=leida or [],
            )
        )
        await session.commit()


async def test_assigning_an_overdue_item_re_emits_vencido_to_the_new_unit(
    client, make_user, institucion
):
    await _analista(client, make_user)
    unidad = await _unidad(institucion.id)
    enlace = await make_user(Rol.entidad, entidad_id=unidad.id)
    _, demanda, _ = await _caso(institucion, plazo=hoy_la_paz() - timedelta(days=2))
    await _alerta(demanda.id, TipoAlerta.vencido)

    await client.post("/api/asignaciones", json=_cuerpo(demanda.id, unidad.id))
    assert await _alertas(demanda.id, TipoAlerta.vencido) == []

    async with SessionLocal() as session:
        await run_deadlines(session)
    (nueva,) = await _alertas(demanda.id, TipoAlerta.vencido)
    assert str(enlace.id) in [d["usuario_id"] for d in nueva.destinatarios]


async def test_reassigning_with_the_same_date_re_emits_por_vencer_to_the_new_unit(
    client, make_user, institucion
):
    await _analista(client, make_user)
    u1, u2 = await _unidad(institucion.id), await _unidad(institucion.id)
    await make_user(Rol.entidad, entidad_id=u1.id)
    nuevo = await make_user(Rol.entidad, entidad_id=u2.id)
    _, demanda, _ = await _caso(institucion, plazo=hoy_la_paz() + timedelta(days=2))
    await client.post("/api/asignaciones", json=_cuerpo(demanda.id, u1.id))
    async with SessionLocal() as session:
        await run_deadlines(session)
    (vieja,) = await _alertas(demanda.id, TipoAlerta.por_vencer)
    assert str(nuevo.id) not in [d["usuario_id"] for d in vieja.destinatarios]

    await client.post("/api/asignaciones", json=_cuerpo(demanda.id, u2.id))
    assert await _alertas(demanda.id, TipoAlerta.por_vencer) == []

    async with SessionLocal() as session:
        await run_deadlines(session)
    (nueva,) = await _alertas(demanda.id, TipoAlerta.por_vencer)
    assert str(nuevo.id) in [d["usuario_id"] for d in nueva.destinatarios]


async def test_a_read_vencido_is_kept_when_the_unit_changes(client, make_user, institucion):
    await _analista(client, make_user)
    unidad = await _unidad(institucion.id)
    _, demanda, _ = await _caso(institucion, plazo=hoy_la_paz() - timedelta(days=2))
    await _alerta(demanda.id, TipoAlerta.vencido, leida=["x"])

    await client.post("/api/asignaciones", json=_cuerpo(demanda.id, unidad.id))

    assert len(await _alertas(demanda.id, TipoAlerta.vencido)) == 1


async def test_audit_row_records_unit_and_internal_deadline(client, make_user, institucion):
    await _analista(client, make_user)
    unidad = await _unidad(institucion.id)
    _, demanda, _ = await _caso(institucion)
    plazo = hoy_la_paz() + timedelta(days=2)
    await client.post("/api/asignaciones", json=_cuerpo(demanda.id, unidad.id, plazo))
    async with SessionLocal() as session:
        filas = list(
            await session.scalars(
                select(Auditoria).where(
                    Auditoria.objeto_tipo == "demanda",
                    Auditoria.objeto_id == str(demanda.id),
                    Auditoria.accion == "actualizar",
                )
            )
        )
    assert filas
    despues = filas[-1].despues
    assert despues["entidad_responsable_id"] == str(unidad.id)
    assert despues["plazo_interno"] == plazo.isoformat()
    assert "entidad_responsable_id" in filas[-1].antes


async def test_mail_deadline_line_and_commitment_subject(
    client, make_user, institucion, monkeypatch
):
    monkeypatch.setattr(settings, "smtp_host", "smtp.sigc.test")
    SmtpFalso.enviados = []
    await _analista(client, make_user)
    unidad = await _unidad(institucion.id)
    enlace = await make_user(Rol.entidad, entidad_id=unidad.id)
    caso, demanda, compromiso = await _caso(institucion, plazo=date(2099, 2, 20))
    await client.post("/api/asignaciones", json=_cuerpo(demanda.id, unidad.id))
    await client.post(
        "/api/asignaciones", json=_cuerpo(compromiso.id, unidad.id, tipo="compromiso")
    )
    async with SessionLocal() as session:
        await enviar_pendientes(session, smtp=SmtpFalso)
    mios = [m for m in SmtpFalso.enviados if m["To"] == enlace.email]
    por_asunto = {m["Subject"]: m.get_content() for m in mios}
    dem = por_asunto[f"[SIGC] Se le asignó una demanda: {caso.codigo}"]
    assert "Plazo: 20/02/2099 (sin plazo interno)" in dem and "Plazo interno" not in dem
    com = por_asunto[f"[SIGC] Se le asignó un compromiso: {caso.codigo}"]
    assert "Plazo" not in com


async def test_unidad_de_resolves_a_v2_only_unit(institucion):
    from app.integrations.codice import FUENTE_V2
    from app.services.asignacion import _unidad_de

    vice = await _unidad(institucion.id)
    of = uuid.uuid4().int % 2_000_000_000
    u = await _unidad(vice.id, codice_v2_oficina_id=of)
    async with SessionLocal() as s:
        hallada = await _unidad_de(s, institucion.id, FUENTE_V2, "N1", lambda f, n: [of + 1, of])
    assert hallada.id == u.id


async def test_unidad_de_cargo_matches_the_v2_column(institucion):
    from app.models import Cargo
    from app.services.asignacion import unidad_de_cargo

    of = uuid.uuid4().int % 2_000_000_000
    u = await _unidad(institucion.id, codice_v2_oficina_id=of, vigente=True)
    async with SessionLocal() as s:
        c = Cargo(nombre="X", nivel="direccion", institucion_id=institucion.id,
                  codice_v2_oficina_id=of)  # fmt: skip
        s.add(c)
        await s.commit()
        assert await unidad_de_cargo(s, c.id) == u.id
