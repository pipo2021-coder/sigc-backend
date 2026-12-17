from datetime import date

from sqlalchemy import select, update

from app.core.db import SessionLocal
from app.models import Auditoria, Caso
from app.models.historial import Palanca, RiesgoHistorial
from app.services.panorama import recalcular_alertas
from app.services.riesgo import guardar_historial
from tests.test_panorama import _caso, _limpiar, _proyecto, _zona  # noqa: F401

HOY = date(2026, 10, 30)


async def _set(caso_id, **campos):
    async with SessionLocal() as s:
        await s.execute(update(Caso).where(Caso.id == caso_id).values(**campos))
        await s.commit()


async def _historial(caso_id):
    async with SessionLocal() as s:
        return list(
            await s.scalars(select(RiesgoHistorial).where(RiesgoHistorial.caso_id == caso_id))
        )


async def _palancas(caso_id):
    async with SessionLocal() as s:
        return list(await s.scalars(select(Palanca).where(Palanca.caso_id == caso_id)))


async def test_guardar_historial_one_row_per_active_case_and_idempotent(institucion):
    a = await _caso(institucion.id)
    b = await _caso(institucion.id)
    c = await _caso(institucion.id)
    await _set(a.id, riesgo_calculado=0.3)
    await _set(b.id, riesgo_calculado=0.5)
    await _set(c.id, riesgo_calculado=0.9, estado="cerrado")
    async with SessionLocal() as s:
        assert await guardar_historial(s, HOY) >= 2
    assert [h.riesgo for h in await _historial(a.id)] == [0.3]
    assert len(await _historial(b.id)) == 1
    assert await _historial(c.id) == []
    await _set(a.id, riesgo_manual=0.7)
    async with SessionLocal() as s:
        await guardar_historial(s, HOY)
    (h,) = await _historial(a.id)
    assert h.riesgo == 0.7 and h.fecha == HOY


async def test_recalcular_alertas_writes_palancas_for_trabadas_only(institucion, make_user):
    await make_user()
    z, _ = await _zona()
    caso = await _caso(institucion.id, z["A"])
    trabado = await _proyecto(municipio_ine=z["B"], estado="paralizado")
    await _proyecto(municipio_ine=z["B"], estado="ejecucion")
    async with SessionLocal() as s:
        await recalcular_alertas(s)
    (p,) = await _palancas(caso.id)
    assert p.proyecto_id == trabado.id and p.trabas == ["paralizado"]
    assert p.distancia_km > 0 and p.demanda_numero is None and p.similitud is None


async def test_palancas_follow_afinidad(institucion, make_user):
    await make_user()
    z, _ = await _zona()
    v = [0.0] * 1024
    v[0] = 1.0
    caso = await _caso(institucion.id, z["A"], demandas=[("agua", v)])
    await _proyecto(municipio_ine=z["B"], estado="paralizado", embedding=v)
    async with SessionLocal() as s:
        await recalcular_alertas(s)
    (p,) = await _palancas(caso.id)
    assert p.demanda_numero == 1 and p.similitud >= 0.55


async def test_palancas_removed_when_case_closes_or_has_no_municipio(institucion, make_user):
    await make_user()
    z, _ = await _zona()
    cerrado = await _caso(institucion.id, z["A"])
    sin_mun = await _caso(institucion.id, z["A"])
    await _proyecto(municipio_ine=z["B"], estado="paralizado")
    async with SessionLocal() as s:
        await recalcular_alertas(s)
    assert await _palancas(cerrado.id) and await _palancas(sin_mun.id)
    await _set(cerrado.id, estado="cerrado")
    await _set(sin_mun.id, municipio_ine=None)
    async with SessionLocal() as s:
        await recalcular_alertas(s)
    assert await _palancas(cerrado.id) == [] and await _palancas(sin_mun.id) == []


async def test_second_refresh_with_same_set_writes_no_audit_rows(institucion, make_user):
    from sqlalchemy import func

    await make_user()
    z, _ = await _zona()
    await _caso(institucion.id, z["A"])
    await _proyecto(municipio_ine=z["B"], estado="paralizado")

    async def filas():
        async with SessionLocal() as s:
            return await s.scalar(
                select(func.count())
                .select_from(Auditoria)
                .where(Auditoria.objeto_tipo == "palanca")
            )

    async with SessionLocal() as s:
        await recalcular_alertas(s)
    primera = await filas()
    async with SessionLocal() as s:
        await recalcular_alertas(s)
    assert await filas() == primera
