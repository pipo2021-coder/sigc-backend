import uuid
from datetime import UTC, datetime

import pytest
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from app.core.db import SessionLocal
from app.models import Cargo, Escalamiento, TipoEvento
from app.models.cargo import NivelCargo
from app.models.escalamiento import MotivoEscalamiento
from tests.test_panorama import _caso


def _esc(caso_id, objeto_id, resuelto_at=None):
    return Escalamiento(
        caso_id=caso_id,
        objeto_tipo="demanda",
        objeto_id=objeto_id,
        motivo=MotivoEscalamiento.plazo_vencido,
        iniciado_at=datetime.now(UTC),
        resuelto_at=resuelto_at,
    )


async def test_un_escalamiento_abierto_por_objeto_y_motivo(institucion):
    caso = await _caso(institucion.id)
    objeto = uuid.uuid4()
    async with SessionLocal() as s:
        s.add(_esc(caso.id, objeto))
        await s.commit()
    async with SessionLocal() as s:
        s.add(_esc(caso.id, objeto))
        with pytest.raises(IntegrityError):
            await s.commit()
    async with SessionLocal() as s:
        # A resolved one does not block a new open one.
        otro = uuid.uuid4()
        s.add(_esc(caso.id, otro, resuelto_at=datetime.now(UTC)))
        s.add(_esc(caso.id, otro))
        await s.commit()


async def test_un_solo_cargo_por_defecto_por_institucion(institucion):
    def cargo(por_defecto):
        return Cargo(
            nombre="VM",
            nivel=NivelCargo.viceministerio,
            institucion_id=institucion.id,
            por_defecto=por_defecto,
        )

    async with SessionLocal() as s:
        s.add_all([cargo(True), cargo(False), cargo(False)])
        await s.commit()
    async with SessionLocal() as s:
        s.add(cargo(True))
        with pytest.raises(IntegrityError):
            await s.commit()


async def test_tope_and_enlace_columns_default_to_none(institucion):
    caso = await _caso(institucion.id)
    cargo = Cargo(nombre="VM", nivel=NivelCargo.viceministerio, institucion_id=institucion.id)
    async with SessionLocal() as s:
        s.add_all([cargo, _esc(caso.id, uuid.uuid4())])
        await s.commit()
    async with SessionLocal() as s:
        esc = await s.scalar(select(Escalamiento).where(Escalamiento.caso_id == caso.id))
        cargo = await s.get(Cargo, cargo.id)
    assert esc.tope_desde is None and esc.ultimo_recordatorio_at is None
    assert cargo.enlace_nombre is None and cargo.enlace_whatsapp is None
    assert cargo.enlace_email is None


async def test_tipo_evento_escala():
    async with SessionLocal() as s:
        got = dict((await s.execute(select(TipoEvento.codigo, TipoEvento.escala))).all())
    assert got["bloqueo"] is True
    assert got["otro"] is False
