import uuid

import pytest
from sqlalchemy import select

from app.core.db import SessionLocal
from app.models import Cargo, Entidad
from app.models.base import Alcance, Origen
from app.services.tuicion import cargar_tuicion, leer_catalogo

AGUA = "VICEMINISTERIO DE SEGURIDAD HIDRICA, AGUA, SANEAMIENTO BASICO Y RIEGO"
AGRO = "VICEMINISTERIO DE DESARROLLO AGROPECUARIO Y AGROFORESTAL"
FILAS = [
    {"sigla": "EPSAS", "nombre": "Empresa Pública de Agua y Saneamiento", "tipo": "empresa",
     "viceministerio": "VSHASByR"},
    {"sigla": "EMAPA", "nombre": "Empresa de Apoyo a la Producción de Alimentos",
     "tipo": "empresa", "viceministerio": "VDAyA"},
]  # fmt: skip


async def _escenario(session, *, con_agro=True):
    inst = Entidad(
        nombre=f"Inst {uuid.uuid4().hex[:6]}", nivel=Alcance.nacional, origen=Origen.manual
    )
    session.add(inst)
    await session.flush()
    mini = Cargo(nombre="Ministro(a)", unidad="DESPACHO MINISTERIAL", nivel="ministro",
                 institucion_id=inst.id)  # fmt: skip
    session.add(mini)
    await session.flush()
    vices = {}
    for unidad in [AGUA, AGRO] if con_agro else [AGUA]:
        v = Cargo(nombre="V", unidad=unidad, nivel="viceministerio", superior_id=mini.id,
                  institucion_id=inst.id)  # fmt: skip
        session.add(v)
        vices[unidad] = v
    await session.flush()
    return inst, vices


async def _raiz(session, inst, sigla):
    return await session.scalar(
        select(Entidad).where(
            Entidad.sigla == sigla, Entidad.padre_id == inst.id, Entidad.codice_oficina_id.is_(None)
        )
    )


async def test_crea_entidades_con_su_tutor():
    async with SessionLocal() as session:
        inst, vices = await _escenario(session)
        r = await cargar_tuicion(session, FILAS, inst.id)
        assert r == {"creadas": 2, "actualizadas": 0, "sin_cambios": 0}
        epsas = await _raiz(session, inst, "EPSAS")
        assert epsas.bajo_tuicion and epsas.cargo_tutor_id == vices[AGUA].id
        assert epsas.nivel == Alcance.nacional and epsas.origen == Origen.manual
        assert epsas.nombre == "Empresa Pública de Agua y Saneamiento"
        await session.rollback()


async def test_reusa_la_entidad_existente_y_es_idempotente():
    async with SessionLocal() as session:
        inst, vices = await _escenario(session)
        # EMAPA already came from CÓDICE as a root entity of the institution.
        emapa = Entidad(nombre="Empresa de Apoyo a la Produccion de Alimentos", sigla="EMAPA",
                        nivel=Alcance.nacional, origen=Origen.codice, padre_id=inst.id,
                        codice_fuente="codice_emapa", codice_entidad_id=9)  # fmt: skip
        # An office of another source with the same sigla must not be touched.
        oficina = Entidad(nombre="Oficina EPSAS", sigla="EPSAS", nivel=Alcance.nacional,
                          origen=Origen.codice, padre_id=inst.id, codice_fuente="x",
                          codice_entidad_id=1, codice_oficina_id=77)  # fmt: skip
        session.add_all([emapa, oficina])
        await session.flush()

        r = await cargar_tuicion(session, FILAS, inst.id)
        assert r == {"creadas": 1, "actualizadas": 1, "sin_cambios": 0}
        await session.refresh(emapa)
        assert emapa.bajo_tuicion and emapa.cargo_tutor_id == vices[AGRO].id
        assert emapa.nombre == "Empresa de Apoyo a la Produccion de Alimentos"  # name untouched
        await session.refresh(oficina)
        assert not oficina.bajo_tuicion

        r = await cargar_tuicion(session, FILAS, inst.id)
        assert r == {"creadas": 0, "actualizadas": 0, "sin_cambios": 2}
        await session.rollback()


async def test_sin_cargo_del_viceministerio_falla():
    async with SessionLocal() as session:
        inst, _ = await _escenario(session, con_agro=False)
        with pytest.raises(ValueError, match="VDAyA"):
            await cargar_tuicion(session, FILAS, inst.id)
        await session.rollback()


def test_catalogo_real_es_valido():
    filas = leer_catalogo()
    assert len(filas) == 57
    assert {f["viceministerio"] for f in filas} == {
        "VPISyA", "VMACCDFyB", "VDAyA", "VSHASByR", "VCLIyDUC"
    }  # fmt: skip
    assert len({f["sigla"] for f in filas}) == len(filas)
    assert {"EPSAS", "SENASAG", "EMAPA"} <= {f["sigla"] for f in filas}


async def test_sigla_con_otra_grafia_no_duplica():
    async with SessionLocal() as session:
        inst, vices = await _escenario(session)
        previa = Entidad(nombre="EPSAS", sigla=" epsas ", nivel=Alcance.nacional,
                         origen=Origen.manual, padre_id=inst.id)  # fmt: skip
        session.add(previa)
        await session.flush()
        r = await cargar_tuicion(session, FILAS, inst.id)
        assert r["creadas"] == 1 and r["actualizadas"] == 1  # EMAPA new, EPSAS reused
        await session.refresh(previa)
        assert previa.cargo_tutor_id == vices[AGUA].id
        await session.rollback()


async def test_codice_adopta_la_entidad_bajo_tuicion():
    """CÓDICE arriving later must not create a second EPSAS root without the tutor."""
    from app.services.codice_unidades import sincronizar_unidades

    async with SessionLocal() as session:
        inst, vices = await _escenario(session)
        await cargar_tuicion(session, FILAS, inst.id)
        await sincronizar_unidades(
            session, "codice_epsas", {"id": 5, "entidad": "EPSAS", "sigla": "EPSAS"}, [],
            inst.id, es_ministerio=False,
        )  # fmt: skip
        raices = (
            await session.scalars(
                select(Entidad).where(Entidad.padre_id == inst.id, Entidad.sigla == "EPSAS")
            )
        ).all()
        assert len(raices) == 1
        assert raices[0].codice_fuente == "codice_epsas" and raices[0].codice_entidad_id == 5
        assert raices[0].bajo_tuicion and raices[0].cargo_tutor_id == vices[AGUA].id
        await session.rollback()
