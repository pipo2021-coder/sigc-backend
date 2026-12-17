import itertools
import uuid
from datetime import date, timedelta

import pytest
from sqlalchemy import delete, select, text

from app.core.db import SessionLocal
from app.models import Alerta, Caso, Entidad, Evento, Palanca, Proyecto, SemaforoMunicipio
from app.models.alerta import TipoAlerta
from app.models.base import Alcance, Calidad, Origen, Rol
from app.models.caso import TipoOrigen
from app.services import riesgo_preventivo
from tests.conftest import codigo_caso

HOY = date(2026, 11, 2)
_ids = itertools.count(9_600_000)
_zonas = itertools.count(0)


@pytest.fixture(autouse=True)
async def _limpiar():
    yield
    async with SessionLocal() as s:
        await s.execute(delete(Proyecto).where(Proyecto.prisma_id >= 9_600_000))
        await s.commit()


async def _municipio() -> tuple[str, str, float]:
    """Two synthetic municipios on the equator (A, and B whose west edge is ~11 km from A)."""
    k, tag = next(_zonas), uuid.uuid4().hex[:4].upper()
    x = 200 + 5 * k  # far from Bolivia and from test_panorama's zones
    a, b = f"R{tag}A", f"R{tag}B"
    async with SessionLocal() as s:
        for cod, x0 in ((a, x), (b, x + 0.2)):
            await s.execute(
                text(
                    "INSERT INTO municipio (codigo_ine, nombre, departamento, geom) VALUES "
                    "(:c, :n, 'RIESGO', ST_Multi(ST_GeomFromText(:g, 4326)))"
                ),
                {
                    "c": cod,
                    "n": f"Mun {cod}",
                    "g": f"POLYGON(({x0} 0,{x0 + 0.1} 0,{x0 + 0.1} 0.1,{x0} 0.1,{x0} 0))",
                },
            )
        await s.commit()
    return a, b, x + 0.2


async def _proyecto(mun, fin=date(2026, 6, 1), estado="ejecucion") -> Proyecto:
    async with SessionLocal() as s:
        p = Proyecto(
            prisma_id=next(_ids), nombre=f"Obra {uuid.uuid4().hex[:5]}", municipio_ine=mun,
            estado=estado, fecha_conclusion=fin, origen=Origen.prisma, calidad=Calidad.original,
        )  # fmt: skip
        s.add(p)
        await s.commit()
        return p


async def _semaforo(inst, mun, dias_atras, nivel="alto"):
    async with SessionLocal() as s:
        s.add(
            SemaforoMunicipio(
                fecha=HOY - timedelta(days=dias_atras), institucion_id=inst.id,
                codigo_ine=mun, nivel=nivel, casos=1,
            )
        )  # fmt: skip
        await s.commit()


async def _analista(make_user):
    return await make_user(Rol.analista)


async def _correr() -> int:
    async with SessionLocal() as s:
        return await riesgo_preventivo.alertar(s, HOY)


async def _alertas(p) -> list[Alerta]:
    async with SessionLocal() as s:
        return list(
            await s.scalars(
                select(Alerta).where(
                    Alerta.objeto_id == p.id, Alerta.tipo == TipoAlerta.proyecto_en_riesgo
                )
            )
        )


async def test_delayed_project_in_a_municipio_with_recent_semaforo_alto(institucion, make_user):
    u = await _analista(make_user)
    mun, _, _ = await _municipio()
    p = await _proyecto(mun)
    await _semaforo(institucion, mun, 30)
    assert await _correr() >= 1
    [a] = await _alertas(p)
    assert a.objeto_tipo == "proyecto"
    assert [d["usuario_id"] for d in a.destinatarios] == [str(u.id)]
    assert "semáforo alto el 03/10" in a.destinatarios[0]["motivo"]
    await _correr()  # next day: it already exists
    assert len(await _alertas(p)) == 1


async def test_reason_uses_the_stored_semaforo_level(institucion, make_user):
    await _analista(make_user)
    mun, _, _ = await _municipio()
    p = await _proyecto(mun)
    await _semaforo(institucion, mun, 30, nivel="critico")
    await _correr()
    [a] = await _alertas(p)
    assert "semáforo crítico el 03/10" in a.destinatarios[0]["motivo"]


async def test_semaforo_older_than_90_days_or_medio_does_not_count(institucion, make_user):
    await _analista(make_user)
    mun, _, _ = await _municipio()
    p1, p2 = await _proyecto(mun), await _proyecto(mun)
    await _semaforo(institucion, mun, 91)
    await _semaforo(institucion, mun, 5, nivel="medio")
    await _correr()
    assert await _alertas(p1) == [] and await _alertas(p2) == []


async def test_other_institutions_semaforo_does_not_count(institucion, make_user):
    await _analista(make_user)
    async with SessionLocal() as s:
        otra = Entidad(nombre=f"Otra {uuid.uuid4().hex[:5]}", nivel=Alcance.nacional,
                       origen=Origen.manual)  # fmt: skip
        s.add(otra)
        await s.commit()
    mun, _, _ = await _municipio()
    p = await _proyecto(mun)
    await _semaforo(otra, mun, 10)
    await _correr()
    assert await _alertas(p) == []


async def test_b3_24_every_institution_concerned_gets_the_alert(institucion, make_user):
    a1 = await _analista(make_user)
    async with SessionLocal() as s:
        otra = Entidad(nombre=f"Otra {uuid.uuid4().hex[:5]}", nivel=Alcance.nacional,
                       origen=Origen.manual)  # fmt: skip
        s.add(otra)
        await s.commit()
    mun, _, _ = await _municipio()
    p = await _proyecto(mun)
    await _semaforo(institucion, mun, 30)
    await _correr()
    # Later the second institution's semáforo turns alto there too.
    a2 = await make_user(Rol.analista, institucion_id=otra.id)
    await _semaforo(otra, mun, 2, nivel="critico")
    await _correr()
    [a] = await _alertas(p)  # still one row per project (unique objeto, tipo)
    motivos = {d["usuario_id"]: d["motivo"] for d in a.destinatarios}
    assert motivos[str(a1.id)].startswith("semáforo alto")
    assert motivos[str(a2.id)].startswith("semáforo crítico")  # each one its own reason
    assert a.enviada_at is None  # the new recipients are still to be mailed
    await _correr()
    assert len((await _alertas(p))[0].destinatarios) == 2  # never twice


async def test_project_near_a_live_blockade_gets_the_km_reason(institucion, make_user):
    await _analista(make_user)
    mun, _, x_b = await _municipio()
    p = await _proyecto(mun)
    async with SessionLocal() as s:
        s.add(
            Evento(
                tipo_evento_id="bloqueo", estado="activo", institucion_id=institucion.id,
                origen=Origen.manual, calidad=Calidad.original,
                geom=f"SRID=4326;POINT({x_b} 0.05)",
            )
        )  # fmt: skip
        await s.commit()
    await _correr()
    [a] = await _alertas(p)
    assert "bloqueo activo a 11 km" in a.destinatarios[0]["motivo"]


async def test_lifted_blockade_does_not_count(institucion, make_user):
    await _analista(make_user)
    mun, _, x_b = await _municipio()
    p = await _proyecto(mun)
    async with SessionLocal() as s:
        s.add(
            Evento(
                tipo_evento_id="bloqueo", estado="levantado", institucion_id=institucion.id,
                origen=Origen.manual, calidad=Calidad.original,
                geom=f"SRID=4326;POINT({x_b} 0.05)",
            )
        )  # fmt: skip
        await s.commit()
    await _correr()
    assert await _alertas(p) == []


async def test_project_already_a_palanca_or_on_time_gets_nothing(institucion, make_user):
    await _analista(make_user)
    mun, _, _ = await _municipio()
    cubierto = await _proyecto(mun)
    a_tiempo = await _proyecto(mun, fin=HOY + timedelta(days=10))
    concluido = await _proyecto(mun, estado="conclusion")
    await _semaforo(institucion, mun, 3, nivel="critico")
    async with SessionLocal() as s:
        caso = Caso(
            codigo=codigo_caso(), titulo="C", estado="conflicto",
            alcance=Alcance.nacional, institucion_propietaria_id=institucion.id,
            tipo_origen=TipoOrigen.pliego, origen=Origen.manual, calidad=Calidad.original,
        )  # fmt: skip
        s.add(caso)
        await s.flush()
        s.add(Palanca(caso_id=caso.id, proyecto_id=cubierto.id, distancia_km=1.0, trabas=["x"]))
        await s.commit()
    await _correr()
    for p in (cubierto, a_tiempo, concluido):
        assert await _alertas(p) == []


async def test_inbox_resolves_the_project_object(client, institucion, make_user):
    from tests.conftest import login  # noqa: PLC0415

    u = await _analista(make_user)
    mun, _, _ = await _municipio()
    p = await _proyecto(mun)
    await _semaforo(institucion, mun, 2)
    await _correr()
    await login(client, u.email)
    r = await client.get("/api/alertas")
    assert r.status_code == 200, r.text
    [a] = [x for x in r.json()["items"] if x["tipo"] == "proyecto_en_riesgo"]
    assert a["caso"] is None and p.nombre in a["texto"]
    assert "semáforo alto" in a["motivo"]
