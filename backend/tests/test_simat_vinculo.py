import pytest
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from app.core.db import SessionLocal
from app.models import Caso, Demanda, Entidad, SimatVinculo, StagingSimatCaso
from app.models.base import Alcance, Origen
from app.models.caso import TipoOrigen
from app.services.simat_envio import sembrar_vinculos
from tests.conftest import codigo_caso


async def _caso(s, simat_id):
    inst = Entidad(nombre="Inst", nivel=Alcance.nacional, origen=Origen.manual)
    s.add(inst)
    await s.flush()
    caso = Caso(
        codigo=codigo_caso(),
        tipo_origen=TipoOrigen.acuerdo,
        titulo="Caso",
        estado="acuerdo",
        alcance=Alcance.nacional,
        institucion_propietaria_id=inst.id,
        origen=Origen.manual,
        simat_id=simat_id,
    )
    s.add(caso)
    await s.flush()
    return caso


async def test_seed_from_migrated():
    async with SessionLocal() as s:
        caso = await _caso(s, 500)
        s.add(
            StagingSimatCaso(
                archivo="t",
                id_fuente="500",
                hash_registro="x",
                payload={"id": "500", "tipo": "Demanda"},
            )
        )
        s.add(
            Demanda(caso_id=caso.id, numero=1, texto="x", simat_punto_id=900, origen=Origen.manual)
        )
        await s.flush()
        assert await sembrar_vinculos(s) >= 2  # the test DB may hold other migrated rows
        assert await sembrar_vinculos(s) == 0  # idempotent
        await s.commit()
        rows = (
            await s.scalars(select(SimatVinculo).where(SimatVinculo.simat_id.in_([500, 900])))
        ).all()
    assert {(v.tabla, v.objeto_tipo, v.simat_tipo, v.simat_id, v.origen) for v in rows} == {
        ("principal", "caso", "DEMANDA", 500, "simat"),
        ("demandapunto", "demanda", None, 900, "simat"),
    }


async def test_unique_simat_id_per_table():
    async with SessionLocal() as s:
        caso = await _caso(s, None)
        for _ in range(2):
            s.add(
                SimatVinculo(
                    caso_id=caso.id,
                    objeto_tipo="caso",
                    tabla="principal",
                    simat_id=7,
                    origen="sigc",
                )
            )
        with pytest.raises(IntegrityError):
            await s.flush()


async def test_unique_null_tipo_deduplicates():
    async with SessionLocal() as s:
        caso = await _caso(s, None)
        for _ in range(2):
            s.add(
                SimatVinculo(
                    caso_id=caso.id,
                    objeto_tipo="demanda",
                    objeto_id=caso.id,
                    tabla="demandapunto",
                    origen="sigc",
                )
            )
        with pytest.raises(IntegrityError):
            await s.flush()


async def test_seed_empty_tipo_gives_null():
    async with SessionLocal() as s:
        await _caso(s, 501)
        s.add(
            StagingSimatCaso(
                archivo="t", id_fuente="501", hash_registro="y",
                payload={"id": "501", "tipo": ""},
            )
        )  # fmt: skip
        await s.flush()
        await sembrar_vinculos(s)
        v = await s.scalar(select(SimatVinculo).where(SimatVinculo.simat_id == 501))
    assert v.simat_tipo is None


def test_migration_seed_sql_is_the_services_copy():
    import importlib.util
    from pathlib import Path

    from app.services.simat_envio import _SEMBRAR

    ruta = Path(__file__).parent.parent / "alembic/versions/0042_simat_envio.py"
    spec = importlib.util.spec_from_file_location("m0042", ruta)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    assert mod.SEMBRAR == _SEMBRAR
