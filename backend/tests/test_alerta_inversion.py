from sqlalchemy import select

from app.core.config import settings
from app.core.db import SessionLocal
from app.models import Alerta, Caso
from app.models.alerta import NivelAlerta, TipoAlerta
from app.models.base import Rol
from app.services.notificaciones import enviar_pendientes
from app.services.panorama import recalcular_alertas
from tests.conftest import SmtpFalso
from tests.test_panorama import VENCIDO, _caso, _limpiar, _proyecto, _zona  # noqa: F401


async def _alertas(caso_id):
    async with SessionLocal() as s:
        return list(
            await s.scalars(
                select(Alerta).where(
                    Alerta.objeto_id == caso_id, Alerta.tipo == TipoAlerta.inversion_trabada
                )
            )
        )


async def _escenario(institucion, make_user):
    analista = await make_user(Rol.analista)
    await make_user(Rol.admin)
    await make_user(Rol.consulta)
    zonas, _ = await _zona()
    caso = await _caso(institucion.id, zonas["A"])
    return analista, zonas, caso


async def test_stalled_work_alerts_only_the_analyst(institucion, make_user):
    analista, z, caso = await _escenario(institucion, make_user)
    await _proyecto(municipio_ine=z["B"], estado="paralizado")
    async with SessionLocal() as s:
        r = await recalcular_alertas(s)
    assert r["creadas"] >= 1
    (a,) = await _alertas(caso.id)
    assert a.nivel == NivelAlerta.advertencia and a.objeto_tipo == "caso"
    assert [d["usuario_id"] for d in a.destinatarios] == [str(analista.id)]
    assert a.destinatarios[0]["n_trabadas"] == 1
    assert a.destinatarios[0]["motivos"] == {"paralizado": 1}


async def test_same_run_is_unchanged_and_changes_replace(institucion, make_user):
    _, z, caso = await _escenario(institucion, make_user)
    await _proyecto(municipio_ine=z["B"], estado="paralizado")
    async with SessionLocal() as s:
        await recalcular_alertas(s)
    (a1,) = await _alertas(caso.id)
    async with SessionLocal() as s:
        r = await recalcular_alertas(s)
    assert r["sin_cambios"] >= 1
    assert [a.id for a in await _alertas(caso.id)] == [a1.id]
    await _proyecto(municipio_ine=z["A"], estado="ejecucion", fecha_conclusion=VENCIDO)
    async with SessionLocal() as s:
        r = await recalcular_alertas(s)
    assert r["reemplazadas"] >= 1
    (a2,) = await _alertas(caso.id)
    assert a2.id != a1.id and a2.destinatarios[0]["n_trabadas"] == 2


async def test_alert_withdrawn_when_work_unstalls_and_closed_case_skipped(institucion, make_user):
    _, z, caso = await _escenario(institucion, make_user)
    p = await _proyecto(municipio_ine=z["B"], estado="paralizado")
    cerrado = await _caso(institucion.id, z["A"])
    async with SessionLocal() as s:
        (await s.get(Caso, cerrado.id)).estado = "cerrado"
        await s.commit()
        await recalcular_alertas(s)
    assert len(await _alertas(caso.id)) == 1 and await _alertas(cerrado.id) == []
    async with SessionLocal() as s:
        (await s.get(type(p), p.id)).estado = "conclusion"
        await s.commit()
        r = await recalcular_alertas(s)
    assert r["retiradas"] >= 1 and await _alertas(caso.id) == []


async def test_mail_subject(institucion, make_user, monkeypatch):
    monkeypatch.setattr(settings, "smtp_host", "smtp.sigc.test")
    SmtpFalso.enviados = []
    analista, z, caso = await _escenario(institucion, make_user)
    await _proyecto(municipio_ine=z["B"], estado="paralizado")
    async with SessionLocal() as s:
        await recalcular_alertas(s)
        await enviar_pendientes(s, smtp=SmtpFalso)
    (m,) = [
        m for m in SmtpFalso.enviados if m["To"] == analista.email and caso.codigo in m["Subject"]
    ]
    assert m["Subject"] == f"[SIGC] Obras trabadas en la zona del caso {caso.codigo}"
    n = len(SmtpFalso.enviados)
    async with SessionLocal() as s:
        await recalcular_alertas(s)
        await enviar_pendientes(s, smtp=SmtpFalso)
    assert len(SmtpFalso.enviados) == n


async def test_alert_withdrawn_when_case_closes_or_loses_municipio(institucion, make_user):
    _, z, caso = await _escenario(institucion, make_user)
    otro = await _caso(institucion.id, z["A"])
    await _proyecto(municipio_ine=z["B"], estado="paralizado")
    async with SessionLocal() as s:
        await recalcular_alertas(s)
    assert len(await _alertas(caso.id)) == 1 and len(await _alertas(otro.id)) == 1
    async with SessionLocal() as s:
        (await s.get(Caso, caso.id)).estado = "cerrado"
        (await s.get(Caso, otro.id)).municipio_ine = None
        await s.commit()
        r = await recalcular_alertas(s)
    assert r["retiradas"] >= 2
    assert await _alertas(caso.id) == [] and await _alertas(otro.id) == []


async def test_one_failing_case_does_not_stop_the_run(institucion, make_user, monkeypatch):
    from app.services import panorama as servicio

    _, z, caso = await _escenario(institucion, make_user)
    roto = await _caso(institucion.id, z["A"])
    await _proyecto(municipio_ine=z["B"], estado="paralizado")
    original = servicio.panorama

    async def panorama(session, c, *a, **kw):
        if c.id == roto.id:
            raise RuntimeError("boom")
        return await original(session, c, *a, **kw)

    monkeypatch.setattr(servicio, "panorama", panorama)
    async with SessionLocal() as s:
        r = await recalcular_alertas(s)
    assert r["errores"] >= 1
    assert len(await _alertas(caso.id)) == 1 and await _alertas(roto.id) == []


async def test_zone_computed_once_per_municipio(institucion, make_user, monkeypatch):
    from app.services import panorama as servicio

    _, z, caso = await _escenario(institucion, make_user)
    otro = await _caso(institucion.id, z["A"])
    await _proyecto(municipio_ine=z["B"], estado="paralizado")
    llamadas = []
    original = servicio.zona

    async def zona(session, municipio_ine, radio_km):
        llamadas.append(municipio_ine)
        return await original(session, municipio_ine, radio_km)

    monkeypatch.setattr(servicio, "zona", zona)
    async with SessionLocal() as s:
        await recalcular_alertas(s)
    assert llamadas.count(z["A"]) == 1
    assert len(await _alertas(caso.id)) == 1 and len(await _alertas(otro.id)) == 1
