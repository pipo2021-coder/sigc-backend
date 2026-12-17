import uuid
from datetime import date

import pytest
from sqlalchemy import select, text
from sqlalchemy.exc import IntegrityError

from app.core.db import SessionLocal
from app.models import AnalisisParecidos, Caso, SemaforoMunicipio
from app.models.alerta import TipoAlerta
from app.models.propuesta import EstadoPropuesta
from tests.test_riesgo import _caso


def test_enum_values():
    assert EstadoPropuesta.reemplazada == "reemplazada"
    assert TipoAlerta.riesgo_alto == "riesgo_alto"


async def test_enum_values_in_db():
    async with SessionLocal() as s:
        for tipo, valor in (("estadopropuesta", "reemplazada"), ("tipoalerta", "riesgo_alto")):
            r = await s.execute(
                text("SELECT 1 FROM pg_enum e JOIN pg_type t ON t.oid=e.enumtypid "
                     "WHERE t.typname=:t AND e.enumlabel=:v"),
                {"t": tipo, "v": valor},
            )  # fmt: skip
            assert r.scalar() == 1


async def test_caso_riesgo_defaults(institucion):
    caso = await _caso(institucion)
    async with SessionLocal() as s:
        c = await s.get(Caso, caso.id)
        assert c.riesgo_estado == "formula"
        assert c.riesgo_nivel is None and c.riesgo_propuesta_id is None
        assert c.riesgo_validado is None and c.riesgo_nivel_validado is None


async def test_riesgo_estado_check(institucion):
    caso = await _caso(institucion)
    async with SessionLocal() as s:
        c = await s.get(Caso, caso.id)
        c.riesgo_estado = "otro"
        with pytest.raises(IntegrityError):
            await s.commit()


async def test_analisis_parecidos_cascade(institucion):
    caso = await _caso(institucion)
    async with SessionLocal() as s:
        s.add(AnalisisParecidos(caso_id=caso.id, huella="a" * 64, casos=[]))
        await s.commit()
    async with SessionLocal() as s:
        a = await s.get(AnalisisParecidos, caso.id)
        assert a.lecciones is None and a.actualizado_at is not None
        await s.delete(await s.get(Caso, caso.id))
        await s.commit()
    async with SessionLocal() as s:
        assert await s.get(AnalisisParecidos, caso.id) is None


async def test_semaforo_pk_por_institucion(institucion):
    ine = await _municipio()
    hoy = date(2026, 1, 1)
    async with SessionLocal() as s:
        s.add(SemaforoMunicipio(fecha=hoy, institucion_id=institucion.id, codigo_ine=ine,
                                nivel="rojo", casos=2))  # fmt: skip
        await s.commit()
        s.add(SemaforoMunicipio(fecha=hoy, institucion_id=institucion.id, codigo_ine=ine,
                                nivel="verde", casos=1))  # fmt: skip
        with pytest.raises(IntegrityError):
            await s.commit()


async def _municipio() -> str:
    from app.models import Municipio

    async with SessionLocal() as s:
        m = (await s.execute(select(Municipio.codigo_ine).limit(1))).scalar()
        if m is None:
            m = uuid.uuid4().hex[:6]
            s.add(Municipio(codigo_ine=m, nombre="M", departamento="D"))
            await s.commit()
        return m
