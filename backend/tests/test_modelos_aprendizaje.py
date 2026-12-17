import asyncio

import pytest
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError

from alembic import command
from alembic.config import Config
from app.core.db import SessionLocal
from app.models import Etiqueta, Propuesta, Usuario
from app.models.alerta import TipoAlerta
from scripts.seed import SISTEMA_EMAIL, seed_sistema
from tests.conftest import login


async def _propuesta() -> Propuesta:
    async with SessionLocal() as s:
        p = Propuesta(agente="x", objeto_tipo="y", contenido={})
        s.add(p)
        await s.commit()
        return p


async def test_etiqueta_unique_per_propuesta():
    p = await _propuesta()
    async with SessionLocal() as s:
        s.add(Etiqueta(propuesta_id=p.id, fuente="analista", correcta=True, detalle={}))
        await s.commit()
        s.add(Etiqueta(propuesta_id=p.id, fuente="codice", correcta=False, detalle={}))
        with pytest.raises(IntegrityError):
            await s.commit()


async def test_propuesta_flags_default_false():
    p = await _propuesta()
    async with SessionLocal() as s:
        got = await s.get(Propuesta, p.id)
        assert got.aprobada_por_sistema is False and got.historica is False


async def test_aprobacion_apagada_enum_value():
    assert TipoAlerta.aprobacion_apagada == "aprobacion_apagada"


async def test_migration_0040_upgrade_downgrade():
    # Alembic's env runs asyncio.run: do it off-thread so the session loop survives.
    cfg = Config("alembic.ini")
    await asyncio.to_thread(command.downgrade, cfg, "-1")
    await asyncio.to_thread(command.upgrade, cfg, "head")


async def test_sistema_user_cannot_login(client):
    async with SessionLocal() as s:
        await seed_sistema(s)
        await seed_sistema(s)  # idempotent
        await s.commit()
        n = await s.scalar(
            select(func.count()).select_from(Usuario).where(Usuario.email == SISTEMA_EMAIL)
        )
        u = await s.scalar(select(Usuario).where(Usuario.email == SISTEMA_EMAIL))
    assert n == 1 and u.activo is False and u.password_hash is None and u.rol == "admin"
    assert (await login(client, SISTEMA_EMAIL, "cualquiera-123")).status_code == 401
