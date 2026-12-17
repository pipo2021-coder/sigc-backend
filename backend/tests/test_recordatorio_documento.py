from datetime import date, datetime

import pytest
from sqlalchemy import delete, select, update

from app.core.db import SessionLocal
from app.models import Alerta, Propuesta
from app.models.alerta import NivelAlerta, TipoAlerta
from app.models.base import Rol
from app.models.propuesta import EstadoPropuesta
from app.services import falta_documento as mod
from app.services.carga_simat import institucion_simat  # noqa: F401
from tests.test_reactivacion_propuesta import duena  # noqa: F401  (fixture)

LUNES = date(2026, 11, 2)  # 2026-11-02 is a Monday; no holiday in the default list


@pytest.fixture(autouse=True)
async def limpio(monkeypatch):
    monkeypatch.setattr(mod, "feriados", lambda: set())

    async def borrar():
        async with SessionLocal() as s:
            await s.execute(delete(Alerta).where(Alerta.tipo == TipoAlerta.falta_documento))
            await s.execute(delete(Propuesta).where(Propuesta.objeto_tipo == "caso_codice_t2"))
            await s.commit()

    await borrar()
    yield
    await borrar()


def _dia(monkeypatch, d: date):
    monkeypatch.setattr(mod, "hoy_la_paz", lambda: d)


async def _parada(falta=True):
    async with SessionLocal() as s:
        p = Propuesta(
            agente="detector", objeto_tipo="caso_codice_t2", justificacion="x",
            estado=EstadoPropuesta.requiere_revision,
            contenido={"nur": "N9", "deteccion": {"organizacion": "Regantes"},
                       "falta_documento": falta},
        )  # fmt: skip
        s.add(p)
        await s.commit()
        return p.id


async def _correr():
    async with SessionLocal() as s:
        return await mod.recordar(s)


async def _alertas():
    async with SessionLocal() as s:
        return list(
            await s.scalars(
                select(Alerta)
                .where(Alerta.tipo == TipoAlerta.falta_documento)
                .execution_options(populate_existing=True)
            )
        )


async def _enviar(d: date = date(2026, 1, 1)):
    async with SessionLocal() as s:
        await s.execute(
            update(Alerta)
            .where(Alerta.tipo == TipoAlerta.falta_documento)
            .values(enviada_at=datetime(d.year, d.month, d.day, 12, 0, tzinfo=mod.LA_PAZ))
        )
        await s.commit()


async def _mover_creada(d: date):
    async with SessionLocal() as s:
        await s.execute(
            update(Alerta)
            .where(Alerta.tipo == TipoAlerta.falta_documento)
            .values(created_at=datetime(d.year, d.month, d.day, 9, 0, tzinfo=mod.LA_PAZ))
        )
        await s.commit()


async def test_first_reminder_to_analysts(duena, make_user, monkeypatch):  # noqa: F811
    _dia(monkeypatch, LUNES)
    analista, admin = await make_user(Rol.analista), await make_user(Rol.admin)
    pid = await _parada()
    await _parada_otra_sin_marca()
    await _correr()
    (a,) = await _alertas()
    ids = {d["usuario_id"] for d in a.destinatarios}
    assert a.objeto_id == pid and a.objeto_tipo == "propuesta"
    assert str(analista.id) in ids and str(admin.id) not in ids
    assert a.nivel == NivelAlerta.advertencia and a.enviada_at is None


async def _parada_otra_sin_marca():
    await _parada(falta=False)


async def test_reminder_once_per_business_day(duena, make_user, monkeypatch):  # noqa: F811
    await make_user(Rol.analista)
    await _parada()
    _dia(monkeypatch, LUNES)
    assert (await _correr())["creadas"] == 1
    await _enviar()
    _dia(monkeypatch, date(2026, 11, 3))
    assert (await _correr())["recordadas"] == 1
    (a,) = await _alertas()
    assert a.enviada_at is None  # re-armed: the mail goes out again
    await _enviar(date(2026, 11, 3))
    n = await _correr()  # same day again
    assert n["recordadas"] == 0 and (await _alertas())[0].enviada_at is not None
    _dia(monkeypatch, date(2026, 11, 7))  # Saturday
    assert (await _correr())["recordadas"] == 0


async def test_critical_after_three_business_days_adds_admins(duena, make_user, monkeypatch):  # noqa: F811
    analista, admin = await make_user(Rol.analista), await make_user(Rol.admin)
    await _parada()
    _dia(monkeypatch, LUNES)
    await _correr()
    await _mover_creada(LUNES)
    await _enviar()
    _dia(monkeypatch, date(2026, 11, 4))  # 2 business days
    await _correr()
    assert (await _alertas())[0].nivel == NivelAlerta.advertencia
    await _enviar()
    _dia(monkeypatch, date(2026, 11, 5))  # 3rd business day
    await _correr()
    (a,) = await _alertas()
    ids = {d["usuario_id"] for d in a.destinatarios}
    assert a.nivel == NivelAlerta.critica and {str(analista.id), str(admin.id)} <= ids


async def test_no_reminder_once_document_arrives(duena, make_user, monkeypatch):  # noqa: F811
    await make_user(Rol.analista)
    pid = await _parada()
    _dia(monkeypatch, LUNES)
    await _correr()
    async with SessionLocal() as s:
        await mod.cerrar(s, pid)
        p = await s.get(Propuesta, pid)
        p.contenido = {**p.contenido, "falta_documento": False}
        await s.commit()
    assert await _alertas() == []
    _dia(monkeypatch, date(2026, 11, 3))
    await _correr()
    assert await _alertas() == []
