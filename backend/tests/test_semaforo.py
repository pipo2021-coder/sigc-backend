"""Municipal risk traffic light: highest level per municipio, scoped to the institution."""

from datetime import timedelta

from sqlalchemy import select

from app.core.dates import hoy_la_paz
from app.core.db import SessionLocal
from app.models import Entidad, Propuesta, SemaforoMunicipio
from app.models.base import Alcance, Origen, Rol
from app.models.caso import TipoOrigen
from app.services import semaforo
from tests.conftest import login
from tests.test_tablero import _nuevo_caso

SUCRE, COCHABAMBA, LA_PAZ = "010101", "030101", "020101"
P = TipoOrigen.pliego


async def _casos(institucion, extra=()):
    async with SessionLocal() as s:
        s.add_all([
            _nuevo_caso(institucion.id, P, "conflicto", "latente", SUCRE),
            _nuevo_caso(institucion.id, P, "conflicto", "confrontacion", SUCRE),
            _nuevo_caso(institucion.id, P, "conflicto", "crisis", COCHABAMBA),
            _nuevo_caso(institucion.id, P, "cerrado", "crisis", LA_PAZ),
            _nuevo_caso(institucion.id, P, "conflicto", "crisis"),
            *extra,
        ])  # fmt: skip
        await s.commit()


async def _get(client, make_user, **params):
    await login(client, (await make_user(Rol.analista)).email)
    r = await client.get("/api/mapa/semaforo", params=params)
    assert r.status_code == 200, r.text
    return r.json()


async def test_highest_level_per_municipio(institucion):
    await _casos(institucion)
    async with SessionLocal() as s:
        assert await semaforo.calcular(s, hoy_la_paz()) >= 2  # shared DB: other tests leave cases
        filas = (
            await s.scalars(
                select(SemaforoMunicipio).where(
                    SemaforoMunicipio.institucion_id == institucion.id,
                    SemaforoMunicipio.fecha == hoy_la_paz(),
                )
            )
        ).all()
    por_ine = {f.codigo_ine: (f.nivel, f.casos) for f in filas}
    assert por_ine == {SUCRE: ("alto", 2), COCHABAMBA: ("critico", 1)}


async def test_case_without_municipio_listed_not_painted(client, institucion, make_user):
    await _casos(institucion)
    d = await _get(client, make_user)
    assert SUCRE in {m["codigo_ine"] for m in d["municipios"]}
    assert [c["nivel"] for c in d["sin_municipio"]] == ["critico"]
    assert set(d["sin_municipio"][0]) == {"id", "codigo", "titulo", "nivel", "provisional"}


async def test_closed_only_municipio_absent(client, institucion, make_user):
    await _casos(institucion)
    d = await _get(client, make_user)
    assert LA_PAZ not in {m["codigo_ine"] for m in d["municipios"]}


async def test_alerta_only_alto_critico_with_trend(client, institucion, make_user):
    await _casos(institucion, [_nuevo_caso(institucion.id, P, "conflicto", "latente", "050101")])
    async with SessionLocal() as s:
        ayer = hoy_la_paz() - timedelta(days=1)
        s.add(SemaforoMunicipio(fecha=ayer, institucion_id=institucion.id, codigo_ine=SUCRE,
                                nivel="medio", casos=1))  # fmt: skip
        await s.commit()
    d = await _get(client, make_user)
    assert [(a["codigo_ine"], a["nivel"], a["nivel_ayer"]) for a in d["alerta"]] == [
        (COCHABAMBA, "critico", None),
        (SUCRE, "alto", "medio"),
    ]
    assert "050101" in {m["codigo_ine"] for m in d["municipios"]}  # bajo: on the map, no alert
    assert len(d["municipios"]) == 3


async def test_other_institution_not_visible(client, institucion, make_user):
    async with SessionLocal() as s:
        otra = Entidad(
            nombre="Otra institución semáforo", nivel=Alcance.nacional, origen=Origen.manual
        )
        s.add(otra)
        await s.flush()
        s.add(_nuevo_caso(otra.id, P, "conflicto", "crisis", COCHABAMBA))
        await s.commit()
    await _casos(institucion)
    d = await _get(client, make_user, departamento="Cochabamba")
    assert [m["casos"] for m in d["municipios"]] == [1]
    async with SessionLocal() as s:
        await semaforo.calcular(s, hoy_la_paz())
        n = await s.scalar(
            select(SemaforoMunicipio.casos).where(
                SemaforoMunicipio.institucion_id == otra.id, SemaforoMunicipio.fecha == hoy_la_paz()
            )
        )
    assert n == 1


async def test_municipio_without_scored_cases_is_not_bajo(client, institucion, make_user):
    # No phase, no calculated risk: nothing to score, so no level (and no alert).
    sin_dato = _nuevo_caso(institucion.id, P, "conflicto", None, "050101")
    mixto_a = _nuevo_caso(institucion.id, P, "conflicto", None, SUCRE)
    mixto_b = _nuevo_caso(institucion.id, P, "conflicto", "confrontacion", SUCRE)
    huerfano = _nuevo_caso(institucion.id, P, "conflicto", None)
    async with SessionLocal() as s:
        s.add_all([sin_dato, mixto_a, mixto_b, huerfano])
        await s.commit()
        await semaforo.calcular(s, hoy_la_paz())
        stored = {
            f.codigo_ine
            for f in await s.scalars(
                select(SemaforoMunicipio).where(SemaforoMunicipio.institucion_id == institucion.id)
            )
        }
    assert stored == {SUCRE}  # no snapshot row for a municipio without a level
    d = await _get(client, make_user)
    por_ine = {m["codigo_ine"]: m for m in d["municipios"]}
    assert (por_ine["050101"]["nivel"], por_ine["050101"]["casos"]) == (None, 1)
    assert (por_ine[SUCRE]["nivel"], por_ine[SUCRE]["casos"]) == ("alto", 2)
    assert [a["codigo_ine"] for a in d["alerta"]] == [SUCRE]
    assert [(x["codigo"], x["nivel"]) for x in d["sin_municipio"]] == [(huerfano.codigo, None)]


async def test_provisional_flag_carried(client, institucion, make_user):
    prov = _nuevo_caso(institucion.id, P, "conflicto", "crisis", COCHABAMBA)
    firme = _nuevo_caso(institucion.id, P, "conflicto", "crisis", SUCRE)
    huerfano = _nuevo_caso(institucion.id, P, "conflicto", "crisis")
    async with SessionLocal() as s:
        s.add_all([prov, firme, huerfano])
        await s.flush()
        for caso, marca in ((prov, True), (huerfano, True), (firme, False)):
            p = Propuesta(
                agente="riesgo", objeto_tipo="riesgo_caso", objeto_id=caso.id,
                contenido={"calculo": {"provisional": marca}},
            )  # fmt: skip
            s.add(p)
            await s.flush()
            caso.riesgo_propuesta_id, caso.riesgo_estado = p.id, "propuesto"
            caso.riesgo_calculado = 1.0
        await s.commit()
    d = await _get(client, make_user)
    assert {m["codigo_ine"]: m["provisional"] for m in d["municipios"]} == {
        COCHABAMBA: True,
        SUCRE: False,
    }
    assert {a["codigo_ine"]: a["provisional"] for a in d["alerta"]} == {
        COCHABAMBA: True,
        SUCRE: False,
    }
    assert [x["provisional"] for x in d["sin_municipio"]] == [True]


async def test_provisional_off_when_validated_or_manual(client, institucion, make_user):
    validado = _nuevo_caso(institucion.id, P, "conflicto", "crisis", COCHABAMBA)
    manual = _nuevo_caso(institucion.id, P, "conflicto", "crisis", SUCRE)
    async with SessionLocal() as s:
        s.add_all([validado, manual])
        await s.flush()
        for caso, estado in ((validado, "validado"), (manual, "propuesto")):
            p = Propuesta(
                agente="riesgo", objeto_tipo="riesgo_caso", objeto_id=caso.id,
                contenido={"calculo": {"provisional": True}},
            )  # fmt: skip
            s.add(p)
            await s.flush()
            caso.riesgo_propuesta_id, caso.riesgo_estado = p.id, estado
            caso.riesgo_calculado = 1.0
        manual.riesgo_manual = 1.0
        await s.commit()
    d = await _get(client, make_user)
    assert {m["codigo_ine"]: m["provisional"] for m in d["municipios"]} == {
        COCHABAMBA: False,
        SUCRE: False,
    }


async def test_recompute_is_idempotent(institucion):
    await _casos(institucion)

    async def filas():
        async with SessionLocal() as s:
            await semaforo.calcular(s, hoy_la_paz())
            rows = await s.scalars(
                select(SemaforoMunicipio).where(
                    SemaforoMunicipio.institucion_id == institucion.id,
                    SemaforoMunicipio.fecha == hoy_la_paz(),
                )
            )
            return sorted((f.codigo_ine, f.nivel, f.casos) for f in rows)

    assert await filas() == await filas() == [(SUCRE, "alto", 2), (COCHABAMBA, "critico", 1)]
