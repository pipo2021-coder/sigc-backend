from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import pytest
from sqlalchemy import select

from app.core.config import settings
from app.core.dates import LA_PAZ, ahora, hoy_la_paz
from app.core.db import SessionLocal
from app.models import Entidad
from app.models.base import Alcance, Origen
from app.services.auth import LoginError, authenticate

from .conftest import PASSWORD

SIMULADA = date(2026, 8, 4)


@pytest.fixture
def reloj(tmp_path, monkeypatch):
    """Turns the simulated clock on, pointing at a file the test writes."""
    archivo = tmp_path / "fecha"
    monkeypatch.setattr(settings, "sigc_reloj_archivo", str(archivo))
    return archivo


def test_off_is_real(monkeypatch):
    monkeypatch.setattr(settings, "sigc_reloj_archivo", None)
    assert abs(ahora() - datetime.now(UTC)) < timedelta(seconds=5)
    assert hoy_la_paz() == datetime.now(LA_PAZ).date()


def test_missing_or_empty_file_is_real(reloj):
    assert hoy_la_paz() == datetime.now(LA_PAZ).date()
    reloj.write_text("\n")
    assert abs(ahora() - datetime.now(UTC)) < timedelta(seconds=5)


def test_empty_path_is_real(monkeypatch):
    monkeypatch.setattr(settings, "sigc_reloj_archivo", "")
    assert hoy_la_paz() == datetime.now(LA_PAZ).date()


def test_file_vanishing_between_calls_is_real(reloj, monkeypatch):
    reloj.write_text("2026-08-04")
    monkeypatch.setattr(
        Path, "read_text", lambda self, *a, **k: (_ for _ in ()).throw(FileNotFoundError())
    )
    assert hoy_la_paz() == datetime.now(LA_PAZ).date()


def test_on_uses_file_date_and_real_time_of_day(reloj):
    reloj.write_text("2026-08-04\n")
    assert hoy_la_paz() == SIMULADA
    simulada = ahora()
    assert simulada.tzinfo is not None
    local = simulada.astimezone(LA_PAZ)
    assert local.date() == SIMULADA
    real = datetime.now(LA_PAZ)
    segundos = lambda d: d.hour * 3600 + d.minute * 60 + d.second  # noqa: E731
    assert (
        abs(segundos(local) - segundos(real)) < 5 or abs(segundos(local) - segundos(real)) > 86395
    )


def test_change_is_seen_immediately(reloj):
    reloj.write_text("2026-08-04")
    assert hoy_la_paz() == SIMULADA
    reloj.write_text("2026-08-05")
    assert hoy_la_paz() == date(2026, 8, 5)


def test_malformed_file_raises(reloj):
    reloj.write_text("mañana")
    with pytest.raises(ValueError, match="Reloj simulado"):
        ahora()
    with pytest.raises(ValueError, match="Reloj simulado"):
        hoy_la_paz()


def test_production_with_file_raises(reloj, monkeypatch):
    reloj.write_text("2026-08-04")
    monkeypatch.setattr(settings, "sigc_entorno", "produccion")
    with pytest.raises(RuntimeError, match="producción"):
        ahora()


def test_production_without_file_is_real(reloj, monkeypatch):
    monkeypatch.setattr(settings, "sigc_entorno", "produccion")
    assert hoy_la_paz() == datetime.now(LA_PAZ).date()


async def test_orm_insert_gets_simulated_created_at(reloj):
    reloj.write_text("2026-08-04")
    async with SessionLocal() as session:
        e = Entidad(nombre="Reloj SA", nivel=Alcance.nacional, origen=Origen.manual)
        session.add(e)
        await session.commit()
        fila = await session.scalar(select(Entidad).where(Entidad.id == e.id))
        assert fila.created_at.astimezone(LA_PAZ).date() == SIMULADA
        assert fila.updated_at.astimezone(LA_PAZ).date() == SIMULADA


async def test_auth_lockout_keeps_real_clock(reloj, make_user):
    reloj.write_text("2026-08-04")
    user = await make_user()
    async with SessionLocal() as session:
        for _ in range(settings.max_login_attempts):
            with pytest.raises(LoginError):
                await authenticate(session, user.email, "mala-clave-" + PASSWORD)
        u = await session.get(type(user), user.id)
        faltan = u.bloqueado_hasta - datetime.now(UTC)
        assert timedelta(minutes=settings.lockout_minutes - 1) < faltan
        assert faltan <= timedelta(minutes=settings.lockout_minutes)
