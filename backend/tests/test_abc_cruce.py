import itertools
import json
from datetime import UTC, datetime, timedelta

import httpx
import pytest
from geoalchemy2 import WKTElement
from sqlalchemy import select, text

from app.core.db import SessionLocal
from app.models import Alerta, Entidad, Evento
from app.models.abc import ReporteAbc
from app.models.alerta import TipoAlerta
from app.models.auditoria import Auditoria
from app.models.base import Alcance, Origen
from app.services import abc
from app.services.aprobacion_automatica import usuario_sistema
from app.services.red_vial import cargar_red_vial

RUTA = 990121
KM = 1 / 106.5  # ~1 km of longitude here, in degrees (rough)
_ids = itertools.count(8_100_000)
AHORA = datetime(2026, 11, 3, 15, 0, tzinfo=UTC)
LUEGO = AHORA + timedelta(minutes=15)  # a report missing this long is liberated
FECHA = "2026-11-02 08:00:00"  # La Paz local; 12:00 UTC
DIA_ANTES = datetime(2026, 11, 1, 12, 0, tzinfo=UTC)


@pytest.fixture
async def mundo(tmp_path):
    async with SessionLocal() as s:
        ine, lon, lat = (
            await s.execute(
                text(
                    "SELECT codigo_ine, ST_X(ST_PointOnSurface(geom)), "
                    "ST_Y(ST_PointOnSurface(geom)) FROM municipio WHERE geom IS NOT NULL "
                    "ORDER BY codigo_ine LIMIT 1"
                )
            )
        ).one()
        f = {
            "type": "Feature",
            "properties": {
                "RUTA": RUTA, "Tramo": "TX", "De": "Alfa", "A": "Beta", "DEPTO": "Oruro",
                "LONGITUD": 10.0,
            },
            "geometry": {
                "type": "LineString",
                "coordinates": [[lon - 5 * KM, lat], [lon + 5 * KM, lat]],
            },
        }  # fmt: skip
        p = tmp_path / "red.geojson"
        p.write_text(json.dumps({"type": "FeatureCollection", "features": [f]}))
        await cargar_red_vial(s, json.loads(p.read_text()), p.parent)
        await s.commit()
    return {"ine": ine, "lon": lon, "lat": lat}


def _evento(m, id_registro=None, lat=None, lon=None, ruta="0006", fecha=FECHA, **extra):
    return {
        "id_registro": id_registro or next(_ids), "ruta": ruta, "seccion": "0390",
        "inicio_seccion": "A", "fin_seccion": "B", "descr_sector": "BLOQUEO",
        "estado": {"codigo_estado": "E"},
        "latitud_inicio_seccion": str(m["lat"] if lat is None else lat),
        "longitud_inicio_seccion": str(m["lon"] if lon is None else lon),
        "fecha_registro_hora": fecha, **extra,
    }  # fmt: skip


def _http(eventos, edad=412, valida=True):
    status = {"session": {"valid": valida}, "data": {"ageSeconds": edad, "lastError": None}}

    def handler(req):
        if req.url.path == "/api/status":
            return httpx.Response(200, json=status)
        return httpx.Response(200, json=eventos)

    return httpx.AsyncClient(base_url="http://abc.test", transport=httpx.MockTransport(handler))


async def _bloqueo(s, institucion, m, dlon_km=None, ruta=RUTA, **extra):
    e = Evento(
        tipo_evento_id="bloqueo", estado="activo", institucion_id=institucion.id,
        origen=Origen.manual, inicio=DIA_ANTES, ruta=None if ruta is None else str(ruta),
        **extra,
    )  # fmt: skip
    if dlon_km is not None:
        e.geom = WKTElement(f"POINT({m['lon'] + dlon_km * KM} {m['lat']})", srid=4326)
    s.add(e)
    await s.flush()
    return e


async def _leer(eventos, ahora_=AHORA, **kw):
    async with SessionLocal() as s:
        out = await abc.leer(s, _http(eventos, **kw), ahora_)
    return out


async def _liberar(eventos):
    """Two fresh runs 15 min apart without the report: the second one liberates it."""
    await _leer(eventos)
    return await _leer(eventos, LUEGO)


async def _get(model, id_):
    async with SessionLocal() as s:
        return await s.get(model, id_)


async def _reporte(id_registro):
    async with SessionLocal() as s:
        return await s.scalar(select(ReporteAbc).where(ReporteAbc.id_registro == id_registro))


async def test_stale_service_changes_nothing(mundo):
    ev = _evento(mundo)
    await _leer([ev])
    out = await _leer([ev], edad=1801)
    assert out["omitido"]
    nuevo = _evento(mundo)
    out = await _leer([nuevo], edad=1801)  # also: ev vanished from this payload
    assert await _reporte(nuevo["id_registro"]) is None
    assert (await _reporte(ev["id_registro"])).liberado_at is None  # Review Focus 3
    assert (await _leer([nuevo], valida=False))["omitido"]


async def test_new_report_confirms_blockade_on_same_route_within_10km(mundo, institucion):
    async with SessionLocal() as s:
        b = await _bloqueo(s, institucion, mundo, dlon_km=3)
        await s.commit()
        bid = b.id
    ev = _evento(mundo)
    out = await _leer([ev])
    assert out["nuevos"] == 1
    e = await _get(Evento, bid)
    assert e.confirmado_abc_at is not None
    assert abc.FUENTE in e.fuentes
    async with SessionLocal() as s:
        x = (
            await s.execute(text("SELECT ST_X(geom) FROM evento WHERE id=:i"), {"i": bid})
        ).scalar()
    assert x == pytest.approx(mundo["lon"] + 3 * KM)  # geom unchanged
    assert str(bid) in (await _reporte(ev["id_registro"])).evento_ids


async def test_other_route_or_far_does_not_match(mundo, institucion):
    async with SessionLocal() as s:
        otra = await _bloqueo(s, institucion, mundo, dlon_km=3, ruta=990999)
        lejos = await _bloqueo(s, institucion, mundo, dlon_km=12)
        await s.commit()
        ids = (otra.id, lejos.id)
    await _leer([_evento(mundo)])
    for i in ids:
        assert (await _get(Evento, i)).confirmado_abc_at is None


async def test_media_blockade_without_point_matches_by_municipio_and_takes_abc_point(
    mundo, institucion
):
    async with SessionLocal() as s:
        b = await _bloqueo(s, institucion, mundo, ruta=None, municipio_ine=mundo["ine"])
        await s.commit()
        bid = b.id
    await _leer([_evento(mundo)])
    e = await _get(Evento, bid)
    assert e.confirmado_abc_at is not None
    assert e.geom is not None
    assert e.ruta == str(RUTA)
    assert e.km_tramo is not None


async def test_manual_km_is_never_overwritten(mundo, institucion):
    async with SessionLocal() as s:
        b = await _bloqueo(
            s, institucion, mundo, ruta=None, municipio_ine=mundo["ine"], progresiva_km=12.5
        )
        await s.commit()
        bid = b.id
    await _leer([_evento(mundo)])
    e = await _get(Evento, bid)
    assert e.confirmado_abc_at is not None
    assert e.geom is None


async def test_one_blockade_per_institution(mundo, institucion):
    async with SessionLocal() as s:
        otra = Entidad(nombre="Otra ABC", nivel=Alcance.nacional, origen=Origen.manual)
        s.add(otra)
        await s.flush()
        a = await _bloqueo(s, institucion, mundo, dlon_km=1)
        c = await _bloqueo(s, institucion, mundo, dlon_km=4)  # same institution, farther
        b = await _bloqueo(s, otra, mundo, dlon_km=2)
        await s.commit()
        ids = (a.id, b.id, c.id)
    await _leer([_evento(mundo)])
    assert (await _get(Evento, ids[0])).confirmado_abc_at is not None
    assert (await _get(Evento, ids[1])).confirmado_abc_at is not None
    assert (await _get(Evento, ids[2])).confirmado_abc_at is None


async def test_lifted_less_than_two_days_is_reopened_with_notice(mundo, institucion):
    """B3-28 (Álvaro, 11/11/2026): the ABC lists the stretch again, so the SAME blockade is alive
    again, with before and after in the audit trail and one notice."""
    async with SessionLocal() as s:
        b = await _bloqueo(
            s, institucion, mundo, dlon_km=1, fin=datetime(2026, 11, 2, 12, 0, tzinfo=UTC)
        )
        b.estado = "levantado"
        await s.commit()
        bid = b.id
    # registered by the ABC the day after the lift (fin 1 day before the run)
    await _leer([_evento(mundo, fecha="2026-11-03 09:00:00")])
    e = await _get(Evento, bid)
    assert e.confirmado_abc_at is not None
    assert e.estado == "activo" and e.fin is None and abc.FUENTE in e.fuentes
    async with SessionLocal() as s:
        cambios = list(
            await s.scalars(
                select(Auditoria).where(
                    Auditoria.objeto_tipo == "evento", Auditoria.objeto_id == str(bid),
                    Auditoria.accion == "actualizar",
                )
            )
        )  # fmt: skip
        assert any(
            c.antes["estado"] == "levantado" and c.despues["estado"] == "activo" for c in cambios
        )
        avisos = list(
            await s.scalars(
                select(Alerta).where(
                    Alerta.objeto_id == bid, Alerta.tipo == TipoAlerta.bloqueo_reanudado
                )
            )
        )
    assert len(avisos) == 1
    assert len(await _eventos_de(institucion)) == 1  # no second blockade


async def _levantado(s, institucion, mundo, fin, **extra):
    b = await _bloqueo(s, institucion, mundo, fin=fin, **extra)
    b.estado = "levantado"
    await s.commit()
    return b.id


async def test_report_registered_before_a_persons_lift_does_not_reopen(mundo, institucion):
    """Review of B3-28 (1): the ABC registered the closure BEFORE someone lifted the blockade, and
    the SIGC reads it later: it is no news, so the person's lift stands."""
    async with SessionLocal() as s:
        bid = await _levantado(
            s, institucion, mundo, datetime(2026, 11, 2, 18, 0, tzinfo=UTC), dlon_km=1
        )
    await _leer([_evento(mundo)])  # registered 02/11 12:00 UTC, six hours before the lift
    e = await _get(Evento, bid)
    assert e.estado == "levantado" and e.fin is not None
    assert e.confirmado_abc_at is not None  # it still confirms that the blockade existed


async def test_report_that_comes_back_reopens_what_its_absence_lifted(mundo, institucion):
    """The other half of (1): the same report, listed again after it was gone, IS news."""
    async with SessionLocal() as s:
        b = await _bloqueo(s, institucion, mundo, dlon_km=1)
        await s.commit()
        bid = b.id
    ev = _evento(mundo)
    await _leer([ev])
    await _liberar([])
    async with SessionLocal() as s:  # lifted at the liberation, by the system or (here) by hand
        e = await s.get(Evento, bid)
        e.estado, e.fin = "levantado", LUEGO
        await s.commit()
    await _leer([ev], LUEGO + timedelta(minutes=30))
    e = await _get(Evento, bid)
    assert e.estado == "activo" and e.fin is None


async def test_match_by_municipality_alone_never_reopens(mundo, institucion):
    """Review (3): a lifted press blockade without a point only shares the municipality with the
    report; that is not enough to say the same road is closed again."""
    async with SessionLocal() as s:
        bid = await _levantado(
            s, institucion, mundo, datetime(2026, 11, 2, 12, 0, tzinfo=UTC), ruta=None,
            municipio_ine=mundo["ine"],
        )  # fmt: skip
    await _leer([_evento(mundo, fecha="2026-11-03 09:00:00")])
    e = await _get(Evento, bid)
    assert e.estado == "levantado" and e.fin is not None


async def _eventos_de(institucion):
    async with SessionLocal() as s:
        return list(await s.scalars(select(Evento).where(Evento.institucion_id == institucion.id)))


async def test_report_missing_from_fresh_run_is_liberated(mundo, institucion, monkeypatch):
    async with SessionLocal() as s:
        b = await _bloqueo(s, institucion, mundo, dlon_km=1)
        await s.commit()
        bid = b.id
    ev = _evento(mundo)
    await _leer([ev])
    llamadas = []

    async def lev(session, r, e):
        if r.id_registro == ev["id_registro"]:  # the shared DB holds other tests' reports
            llamadas.append(e.id)

    monkeypatch.setattr(abc, "proponer_levantamiento", lev)
    out = await _liberar([_evento(mundo, lat=-1.0, lon=-1.0)])  # fresh runs without `ev`
    assert out["liberados"] >= 1
    assert (await _reporte(ev["id_registro"])).liberado_at is not None
    vinculados = (await _reporte(ev["id_registro"])).evento_ids  # leftovers may add some
    assert str(bid) in vinculados
    assert sorted(map(str, llamadas)) == sorted(vinculados)


async def test_off_network_report_without_route(mundo):
    ev = _evento(mundo, ruta="", lat=-14.5, lon=-71.0)
    await _leer([ev])
    r = await _reporte(ev["id_registro"])
    assert r is not None
    assert r.ruta is None


async def test_reappearing_id_registro_counts_as_new(mundo, institucion):
    ev = _evento(mundo)
    await _leer([ev])
    await _liberar([_evento(mundo, lat=-1.0, lon=-1.0)])
    assert (await _reporte(ev["id_registro"])).liberado_at is not None
    async with SessionLocal() as s:
        b = await _bloqueo(s, institucion, mundo, dlon_km=1)
        await s.commit()
        bid = b.id
    out = await _leer([ev])
    r = await _reporte(ev["id_registro"])
    assert r.liberado_at is None
    assert out["nuevos"] == 1
    assert str(bid) in r.evento_ids


async def test_lifted_blockade_with_old_or_null_fin_does_not_qualify(mundo, institucion):
    async with SessionLocal() as s:
        viejo = await _bloqueo(
            s, institucion, mundo, dlon_km=1, fin=datetime(2026, 10, 31, 12, 0, tzinfo=UTC)
        )
        sin_fin = await _bloqueo(s, institucion, mundo, dlon_km=2)
        viejo.estado = sin_fin.estado = "levantado"
        await s.commit()
        ids = (viejo.id, sin_fin.id)
    await _leer([_evento(mundo)])
    for i in ids:
        assert (await _get(Evento, i)).confirmado_abc_at is None


async def test_blockade_dated_after_the_report_still_matches(mundo, institucion):
    async with SessionLocal() as s:
        b = await _bloqueo(s, institucion, mundo, dlon_km=3)
        b.inicio = datetime(2026, 11, 2, 17, 0, tzinfo=UTC)  # 5 h after the 12:00Z report
        await s.commit()
        bid = b.id
    await _leer([_evento(mundo)])
    assert (await _get(Evento, bid)).confirmado_abc_at == AHORA


async def test_confirmation_is_audited_as_the_system_user(mundo, institucion):
    async with SessionLocal() as s:
        b = await _bloqueo(s, institucion, mundo, dlon_km=3)
        await s.commit()
        bid = b.id
    await _leer([_evento(mundo)])
    async with SessionLocal() as s:
        sistema = (await usuario_sistema(s)).id
        filas = (
            await s.scalars(
                select(Auditoria).where(
                    Auditoria.objeto_tipo == "evento", Auditoria.objeto_id == str(bid),
                    Auditoria.accion == "actualizar",
                )
            )
        ).all()  # fmt: skip
    assert filas
    assert {f.usuario_id for f in filas} == {sistema}


async def test_unparseable_known_report_is_not_liberated(mundo, institucion, monkeypatch):
    ev = _evento(mundo)
    await _leer([ev])
    llamadas = []

    async def lev(session, r, e):
        if r.id_registro == ev["id_registro"]:
            llamadas.append(e.id)

    monkeypatch.setattr(abc, "proponer_levantamiento", lev)
    await _leer([{**ev, "fecha_registro_hora": "2026-11-02T08:00:00"}])
    await _leer([{**ev, "latitud_inicio_seccion": ""}])
    assert (await _reporte(ev["id_registro"])).liberado_at is None
    assert llamadas == []


async def test_repeated_id_in_payload_does_not_break_the_run(mundo):
    ev = _evento(mundo)
    out = await _leer([ev, dict(ev)])
    assert out["nuevos"] == 1
    assert (await _reporte(ev["id_registro"])) is not None


async def test_report_missing_once_is_not_liberated(mundo):
    ev = _evento(mundo)
    await _leer([ev])
    otro = [_evento(mundo, lat=-1.0, lon=-1.0)]
    await _leer(otro)  # a glitch: missing once
    r = await _reporte(ev["id_registro"])
    assert r.liberado_at is None and r.ausente_desde == AHORA
    await _leer(otro, LUEGO - timedelta(seconds=1))
    assert (await _reporte(ev["id_registro"])).liberado_at is None
    await _leer(otro, LUEGO)
    assert (await _reporte(ev["id_registro"])).liberado_at == LUEGO


async def test_report_seen_again_resets_absence(mundo):
    ev = _evento(mundo)
    otro = [_evento(mundo, lat=-1.0, lon=-1.0)]
    await _leer([ev])
    await _leer(otro)
    await _leer([ev], AHORA + timedelta(minutes=5))
    assert (await _reporte(ev["id_registro"])).ausente_desde is None
    await _leer(otro, LUEGO)  # absent since LUEGO now, not since AHORA
    r = await _reporte(ev["id_registro"])
    assert r.liberado_at is None and r.ausente_desde == LUEGO


async def test_non_finite_coordinates_are_skipped(mundo):
    for raro in ("nan", "inf", "-inf"):
        assert abc._parsear(_evento(mundo, lat=raro)) is None
    malo, bueno = _evento(mundo, lon="nan"), _evento(mundo)
    out = await _leer([malo, bueno])
    assert out["omitido"] is None
    assert await _reporte(malo["id_registro"]) is None
    assert await _reporte(bueno["id_registro"]) is not None
