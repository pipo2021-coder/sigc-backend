"""Map reference layers: the versioned manifest, the PostGIS simplification and serving them."""

import json

import pytest

from app.core.config import settings
from app.core.db import SessionLocal
from app.models.base import Rol
from app.services.capas import ID_CAPA, cargar_manifiesto, simplificar
from tests.conftest import login


def test_manifiesto_versionado_es_valido():
    m = cargar_manifiesto(settings.capas_dir)
    ids = [c["id"] for c in m["capas"]]
    assert len(ids) == len(set(ids))
    assert all(ID_CAPA.fullmatch(i) for i in ids)  # used as a file name: no paths
    assert {c["tipo"] for c in m["capas"]} <= {"punto", "linea", "poligono"}
    visibles = {c["id"] for c in m["capas"] if c["visible"]}
    assert visibles == {"departamentos", "red_vial_fundamental"}
    assert len(m["commit"]) == 40  # pinned, so a later upstream change never alters the map


async def test_simplificar_redondea_y_quita_lo_vacio():
    recta = [[-65.0 + i / 1000, -17.0] for i in range(50)]  # 50 collinear points
    fc = {"type": "FeatureCollection", "features": [
        {"type": "Feature", "properties": {"nombre": "Ruta 4"},
         "geometry": {"type": "LineString", "coordinates": recta}},
        {"type": "Feature", "properties": {"nombre": "Sucre"},
         "geometry": {"type": "Point", "coordinates": [-65.2627123456, -19.0430987654]}},
        {"type": "Feature", "properties": {"nombre": "Sin forma"}, "geometry": None},
    ]}  # fmt: skip
    async with SessionLocal() as s:
        out = await simplificar(s, fc, "linea")
    assert [f["properties"]["nombre"] for f in out["features"]] == ["Ruta 4", "Sucre"]
    linea, punto = out["features"]
    assert len(linea["geometry"]["coordinates"]) == 2
    assert punto["geometry"]["coordinates"] == [-65.2627, -19.0431]


@pytest.fixture
def capas_dir(tmp_path, monkeypatch):
    m = {"fuente": "x", "commit": "0" * 40, "capas": [
        {"id": "capitales", "nombre": "Capitales", "grupo": "Población", "archivo": "a.geojson",
         "tipo": "punto", "color": "#fff", "visible": True},
        {"id": "rios", "nombre": "Ríos", "grupo": "Hidrografía", "archivo": "b.geojson",
         "tipo": "linea", "color": "#00f", "visible": False},
    ]}  # fmt: skip
    (tmp_path / "capas.json").write_text(json.dumps(m))
    (tmp_path / "capitales.geojson").write_text('{"type": "FeatureCollection", "features": []}')
    monkeypatch.setattr(settings, "capas_dir", str(tmp_path))
    return tmp_path


async def test_lista_solo_las_capas_descargadas_y_las_sirve(client, make_user, capas_dir):
    await login(client, (await make_user(Rol.analista)).email)
    r = await client.get("/api/mapa/capas")
    assert r.status_code == 200
    assert [c["id"] for c in r.json()["capas"]] == ["capitales"]  # rios was never downloaded
    assert "archivo" not in r.json()["capas"][0]
    r = await client.get("/api/mapa/capas/capitales")
    assert r.status_code == 200 and r.json()["type"] == "FeatureCollection"
    assert (await client.get("/api/mapa/capas/rios")).status_code == 404
    assert (await client.get("/api/mapa/capas/..%2Fcapas")).status_code == 404


async def test_capas_requieren_sesion(client):
    assert (await client.get("/api/mapa/capas")).status_code == 401


async def test_refrescar_puntos_keeps_old_file_on_error(tmp_path):
    import httpx  # noqa: PLC0415

    from app.services.abc import refrescar_puntos  # noqa: PLC0415

    (tmp_path / "retenes.geojson").write_text("OLD")
    pt = {"type": "FeatureCollection", "features": [
        {"type": "Feature", "properties": {"n": 1},
         "geometry": {"type": "Point", "coordinates": [-65.26271234, -19.04309876]}}]}  # fmt: skip

    def malo(req):
        return httpx.Response(502)

    def bueno(req):
        return httpx.Response(200, json=pt)

    def cliente(h):
        return httpx.AsyncClient(base_url="http://abc.test", transport=httpx.MockTransport(h))

    out = await refrescar_puntos(str(tmp_path), cliente(malo))
    assert "error" in out and (tmp_path / "retenes.geojson").read_text() == "OLD"
    assert not (tmp_path / "estaciones_servicio.geojson").exists()
    out = await refrescar_puntos(str(tmp_path), cliente(bueno))
    assert "error" not in out
    got = json.loads((tmp_path / "estaciones_servicio.geojson").read_text())
    assert got["features"][0]["geometry"]["coordinates"] == [-65.2627, -19.0431]


async def test_refrescar_puntos_write_failure_leaves_both_files(tmp_path, monkeypatch):
    from pathlib import Path  # noqa: PLC0415

    import httpx  # noqa: PLC0415

    from app.services import abc  # noqa: PLC0415

    for n in ("retenes", "estaciones_servicio"):
        (tmp_path / f"{n}.geojson").write_text("OLD")
    fc = {"type": "FeatureCollection", "features": []}
    http = httpx.AsyncClient(
        base_url="http://abc.test",
        transport=httpx.MockTransport(lambda r: httpx.Response(200, json=fc)),
    )
    real = Path.write_text

    def write(self, *a, **k):
        if self.name.startswith("estaciones_servicio"):
            raise OSError("disco lleno")
        return real(self, *a, **k)

    monkeypatch.setattr(Path, "write_text", write)
    out = await abc.refrescar_puntos(str(tmp_path), http)
    assert "error" in out
    for n in ("retenes", "estaciones_servicio"):
        assert (tmp_path / f"{n}.geojson").read_text() == "OLD"
    assert not list(tmp_path.glob("*.tmp"))


async def test_recargar_red_audits_as_system_under_the_abc_lock(tmp_path, institucion):
    import asyncio  # noqa: PLC0415
    from datetime import UTC, datetime  # noqa: PLC0415

    from geoalchemy2 import WKTElement  # noqa: PLC0415
    from sqlalchemy import select, text  # noqa: PLC0415

    from app.core.db import engine  # noqa: PLC0415
    from app.models import Evento  # noqa: PLC0415
    from app.models.auditoria import Auditoria  # noqa: PLC0415
    from app.models.base import Origen  # noqa: PLC0415
    from app.services.abc import LOCK_ABC  # noqa: PLC0415
    from app.services.aprobacion_automatica import usuario_sistema  # noqa: PLC0415
    from scripts.capas import recargar_red  # noqa: PLC0415
    from tests.test_red_vial import _geojson  # noqa: PLC0415

    red = json.loads(_geojson(tmp_path).read_text())
    async with SessionLocal() as s:
        e = Evento(
            tipo_evento_id="bloqueo", estado="activo", institucion_id=institucion.id,
            origen=Origen.manual, inicio=datetime(2026, 11, 3, tzinfo=UTC),
            geom=WKTElement("POINT(-65.95 -17.0)", srid=4326),
        )  # fmt: skip
        s.add(e)
        await s.commit()
        eid = e.id
    async with engine.connect() as otro:  # the ABC worker holds the lock: the reload waits
        await otro.scalar(text("SELECT pg_advisory_lock(:k)"), {"k": LOCK_ABC})
        with pytest.raises(TimeoutError):
            await asyncio.wait_for(recargar_red(red, str(tmp_path), simular=False), 1)
        await otro.scalar(text("SELECT pg_advisory_unlock(:k)"), {"k": LOCK_ABC})
    await recargar_red(red, str(tmp_path), simular=False)
    async with SessionLocal() as s:
        assert (await s.get(Evento, eid)).ruta == "990001"
        sistema = (await usuario_sistema(s)).id
        filas = (
            await s.scalars(
                select(Auditoria).where(
                    Auditoria.objeto_tipo == "evento", Auditoria.objeto_id == str(eid)
                )
            )
        ).all()
    assert filas and {f.usuario_id for f in filas if f.accion == "actualizar"} == {sistema}


async def test_capa_liviana_y_rasgo(client, make_user, capas_dir):
    fc = {"type": "FeatureCollection", "features": [
        {"type": "Feature", "properties": {"nombre": "A"},
         "geometry": {"type": "Point", "coordinates": [-65.2627123456, -19.0430987654]}},
        {"type": "Feature", "properties": {"nombre": "B"},
         "geometry": {"type": "LineString",
                      "coordinates": [[-65.1234567, -17.1234567], [-65.7654321, -17.7654321]]}},
    ]}  # fmt: skip
    (capas_dir / "capitales.geojson").write_text(json.dumps(fc))
    await login(client, (await make_user(Rol.analista)).email)
    normal = (await client.get("/api/mapa/capas/capitales")).json()
    assert normal == fc  # the plain response is untouched
    lig = (await client.get("/api/mapa/capas/capitales?liviana=true")).json()
    assert [f["properties"] for f in lig["features"]] == [{}, {}]
    assert lig["features"][0]["geometry"]["coordinates"] == [-65.26271, -19.0431]
    assert lig["features"][1]["geometry"]["coordinates"][1] == [-65.76543, -17.76543]
    assert (await client.get("/api/mapa/capas/capitales/rasgo/1")).json() == {
        "properties": {"nombre": "B"}
    }
    assert (await client.get("/api/mapa/capas/capitales/rasgo/2")).status_code == 404
    assert (await client.get("/api/mapa/capas/capitales/rasgo/-1")).status_code == 404
    assert (await client.get("/api/mapa/capas/rios/rasgo/0")).status_code == 404
    assert (await client.get("/api/mapa/capas/rios?liviana=true")).status_code == 404


async def test_capas_cache_etag_y_304(client, make_user, capas_dir):
    await login(client, (await make_user(Rol.analista)).email)
    for url in ("/api/mapa/capas/capitales", "/api/mapa/capas/capitales?liviana=true"):
        r = await client.get(url)
        assert r.headers["cache-control"] == "private, max-age=86400" and r.headers["etag"]
        r2 = await client.get(url, headers={"If-None-Match": r.headers["etag"]})
        assert r2.status_code == 304 and r2.content == b""
        assert (await client.get(url, headers={"If-None-Match": '"otro"'})).status_code == 200
    a = (await client.get("/api/mapa/capas/capitales")).headers["etag"]
    b = (await client.get("/api/mapa/capas/capitales?liviana=true")).headers["etag"]
    assert a != b
    (capas_dir / "capitales.geojson").write_text(
        '{"type": "FeatureCollection", "features": [{"type": "Feature", "properties": {"n": 1},'
        ' "geometry": null}]}'
    )
    url = "/api/mapa/capas/capitales/rasgo/0"
    r = await client.get(url)
    assert r.headers["cache-control"] == "private, max-age=86400" and r.json() == {
        "properties": {"n": 1}
    }
    assert (await client.get(url, headers={"If-None-Match": r.headers["etag"]})).status_code == 304
    assert (
        await client.get("/api/mapa/capas/capitales", headers={"If-None-Match": a})
    ).status_code == 200


def test_redondear_accepts_integer_and_missing_coordinates():
    from app.api.mapa import _redondear  # noqa: PLC0415

    assert _redondear([-65, -17.1234567]) == [-65, -17.12346]
    assert _redondear([[-65.0, None], [1, 2]]) == [[-65.0, None], [1, 2]]


async def test_capa_liviana_keeps_only_bytes_in_memory(client, make_user, capas_dir):
    from app.core import memo as m  # noqa: PLC0415
    from tests.conftest import login  # noqa: PLC0415

    await login(client, (await make_user(Rol.analista)).email)
    ids = (await client.get("/api/mapa/capas")).json()["capas"]
    await client.get(f"/api/mapa/capas/{ids[0]['id']}", params={"liviana": "true"})
    assert all(
        not (isinstance(k, tuple) and k[0] == "capa") for k in m._DATOS
    )  # no parsed full file kept
    assert all(isinstance(v, bytes) for _, v in m._DATOS.values())
