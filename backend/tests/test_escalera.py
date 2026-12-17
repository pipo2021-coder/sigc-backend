import uuid

import pytest

from app.core.db import SessionLocal
from app.models import Acuerdo, Cargo, Caso, Compromiso, Demanda, Entidad
from app.models.base import Alcance, Origen
from app.models.caso import TipoOrigen
from app.services.escalera import escalera
from tests.conftest import codigo_caso


async def _entidad(session, **kw):
    e = Entidad(
        nombre=f"Entidad {uuid.uuid4().hex[:6]}", nivel=Alcance.nacional, origen=Origen.manual, **kw
    )
    session.add(e)
    await session.flush()
    return e


async def _cargos(session, inst, activo_vice=True, por_defecto="vice"):
    """direccion -> vice -> ministro, all in `inst`."""
    mini = Cargo(nombre="Ministro", nivel="ministro", institucion_id=inst.id, activo=True)
    session.add(mini)
    await session.flush()
    vice = Cargo(
        nombre="Vice",
        nivel="viceministerio",
        institucion_id=inst.id,
        superior_id=mini.id,
        activo=activo_vice,
        por_defecto=por_defecto == "vice",
    )
    session.add(vice)
    await session.flush()
    dire = Cargo(
        nombre="Dir", nivel="direccion", institucion_id=inst.id, superior_id=vice.id, activo=True
    )
    session.add(dire)
    await session.flush()
    return dire, vice, mini


async def _demanda(session, inst, **kw):
    caso = Caso(
        id=uuid.uuid4(),
        codigo=codigo_caso(),
        tipo_origen=TipoOrigen.acuerdo,
        titulo="Caso escalera",
        estado="acuerdo",
        alcance=Alcance.nacional,
        institucion_propietaria_id=inst.id,
        origen=Origen.manual,
    )
    session.add(caso)
    await session.flush()
    d = Demanda(caso_id=caso.id, numero=1, texto="Demanda", origen=Origen.manual, **kw)
    session.add(d)
    await session.flush()
    return caso, d


async def test_desde_cargo_competente():
    async with SessionLocal() as s:
        inst = await _entidad(s)
        dire, vice, mini = await _cargos(s, inst)
        _, d = await _demanda(s, inst, cargo_competente_id=dire.id)
        assert [c.id for c in await escalera(s, d, inst.id)] == [dire.id, vice.id, mini.id]


async def test_entidad_bajo_tuicion_arranca_en_tutor():
    async with SessionLocal() as s:
        inst = await _entidad(s)
        dire, vice, mini = await _cargos(s, inst, por_defecto=None)
        epsas = await _entidad(s, bajo_tuicion=True, cargo_tutor_id=vice.id)
        _, d = await _demanda(s, inst, entidad_responsable_id=epsas.id)
        assert [c.id for c in await escalera(s, d, inst.id)] == [vice.id, mini.id]


async def test_sin_nada_arranca_por_defecto():
    async with SessionLocal() as s:
        inst = await _entidad(s)
        dire, vice, mini = await _cargos(s, inst)
        _, d = await _demanda(s, inst)
        assert [c.id for c in await escalera(s, d, inst.id)] == [vice.id, mini.id]
        # nothing configured -> empty
        otra = await _entidad(s)
        assert await escalera(s, d, otra.id) == []


async def test_fuera_de_competencia_sin_escalera():
    async with SessionLocal() as s:
        inst = await _entidad(s)
        dire, *_ = await _cargos(s, inst)
        _, d = await _demanda(s, inst, cargo_competente_id=dire.id, fuera_de_competencia=True)
        assert await escalera(s, d, inst.id) == []


async def test_salta_cargo_inactivo():
    async with SessionLocal() as s:
        inst = await _entidad(s)
        dire, vice, mini = await _cargos(s, inst, activo_vice=False)
        _, d = await _demanda(s, inst, cargo_competente_id=dire.id)
        assert [c.id for c in await escalera(s, d, inst.id)] == [dire.id, mini.id]
        # inactive default is skipped too
        _, d2 = await _demanda(s, inst)
        assert [c.id for c in await escalera(s, d2, inst.id)] == [mini.id]


async def test_ciclo_falla():
    async with SessionLocal() as s:
        inst = await _entidad(s)
        dire, vice, mini = await _cargos(s, inst)
        mini.nivel = "direccion"  # no ministro stop: cycle must be detected
        mini.superior_id = dire.id
        await s.flush()
        _, d = await _demanda(s, inst, cargo_competente_id=dire.id)
        with pytest.raises(ValueError):
            await escalera(s, d, inst.id)


async def test_compromiso_usa_demanda():
    async with SessionLocal() as s:
        inst = await _entidad(s)
        dire, vice, mini = await _cargos(s, inst)
        caso, d = await _demanda(s, inst, cargo_competente_id=dire.id)
        ac = Acuerdo(caso_id=caso.id, origen=Origen.manual)
        s.add(ac)
        await s.flush()
        c = Compromiso(acuerdo_id=ac.id, demanda_id=d.id, texto="C", origen=Origen.manual)
        s.add(c)
        await s.flush()
        assert [x.id for x in await escalera(s, c, inst.id)] == [dire.id, vice.id, mini.id]
        d.fuera_de_competencia = True
        await s.flush()
        assert await escalera(s, c, inst.id) == []


async def test_compromiso_usa_su_propio_cargo():
    """An acta's commitment has no demand: its own cargo starts the ladder, not the default."""
    async with SessionLocal() as s:
        inst = await _entidad(s)
        dire, vice, mini = await _cargos(s, inst)
        caso, _ = await _demanda(s, inst)
        ac = Acuerdo(caso_id=caso.id, origen=Origen.manual)
        s.add(ac)
        await s.flush()
        c = Compromiso(
            acuerdo_id=ac.id, texto="C", cargo_competente_id=dire.id, origen=Origen.manual
        )
        s.add(c)
        await s.flush()
        assert [x.id for x in await escalera(s, c, inst.id)] == [dire.id, vice.id, mini.id]
        otra = await _entidad(s)
        ajeno, *_ = await _cargos(s, otra, por_defecto=None)
        c.cargo_competente_id = ajeno.id  # another institution's cargo: the default instead
        await s.flush()
        assert [x.id for x in await escalera(s, c, inst.id)] == [vice.id, mini.id]


async def test_cargo_de_otra_institucion_se_ignora():
    async with SessionLocal() as s:
        inst = await _entidad(s)
        dire, vice, mini = await _cargos(s, inst)
        otra = await _entidad(s)
        ajeno, *_ = await _cargos(s, otra, por_defecto=None)
        _, d = await _demanda(s, inst, cargo_competente_id=ajeno.id)
        assert [c.id for c in await escalera(s, d, inst.id)] == [vice.id, mini.id]
        epsas = await _entidad(s, bajo_tuicion=True, cargo_tutor_id=ajeno.id)
        _, d2 = await _demanda(s, inst, entidad_responsable_id=epsas.id)
        assert [c.id for c in await escalera(s, d2, inst.id)] == [vice.id, mini.id]
