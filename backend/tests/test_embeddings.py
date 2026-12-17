import uuid

import pytest
from sqlalchemy import delete

from app.core.db import SessionLocal
from app.models import Caso, Demanda, Proyecto
from app.models.base import Alcance, Calidad, Origen, Rol
from app.models.caso import TipoOrigen
from app.services.embeddings import embeber_cambiados, embeber_demandas
from tests.conftest import codigo_caso, login


class FakeEmbedder:
    def __init__(self, fail=False):
        self.llamadas: list[list[str]] = []
        self.fail = fail

    def encode(self, texts):
        self.llamadas.append(list(texts))
        if self.fail:
            raise RuntimeError("sin red")
        return [[1.0] + [0.0] * 1023 for _ in texts]


def _proyecto(marca, **extra):
    return Proyecto(
        id=uuid.uuid4(),
        prisma_id=-(uuid.uuid4().int % 10**9),  # negative: never collides with PRISMA ids
        nombre=f"Riego {marca}",
        objeto="canal",
        origen=Origen.prisma,
        calidad=Calidad.original,
        **extra,
    )


@pytest.fixture(autouse=True)
async def _sin_proyectos():
    # Other suites assume an empty proyecto table.
    yield
    async with SessionLocal() as s:
        await s.execute(delete(Proyecto))
        await s.commit()


async def _limpiar_pendientes(session):
    # Leftovers from other tests must not count: embed them first.
    await embeber_cambiados(session, FakeEmbedder())
    await embeber_demandas(session, FakeEmbedder())
    await session.commit()


async def test_projects_embedded_once_and_only_changed(monkeypatch):
    marca = uuid.uuid4().hex
    async with SessionLocal() as s:
        await _limpiar_pendientes(s)
        p = _proyecto(marca)
        s.add(p)
        await s.commit()
        e = FakeEmbedder()
        r = await embeber_cambiados(s, e)
        await s.commit()
        assert r["embebidos"] == 1 and e.llamadas == [[f"Riego {marca}\ncanal"]]
        await s.refresh(p)
        assert p.embedding is not None and "texto_embebido_hash" in p.flags_calidad

        e2 = FakeEmbedder()
        await embeber_cambiados(s, e2)
        assert e2.llamadas == []

        p.objeto = "presa"
        await s.commit()
        e3 = FakeEmbedder()
        await embeber_cambiados(s, e3)
        assert e3.llamadas == [[f"Riego {marca}\npresa"]]


async def test_failing_or_missing_embedder_leaves_null():
    async with SessionLocal() as s:
        await _limpiar_pendientes(s)
        p = _proyecto(uuid.uuid4().hex)
        s.add(p)
        await s.commit()
        for emb in (FakeEmbedder(fail=True), None):
            r = await embeber_cambiados(s, emb)
            assert r["embebidos"] == 0 and r["pendientes"] == 1
        await s.refresh(p)
        assert p.embedding is None


async def _caso(session, institucion):
    caso = Caso(
        id=uuid.uuid4(), codigo=codigo_caso(), tipo_origen=TipoOrigen.conflicto, titulo="C",
        estado="acuerdo", alcance=Alcance.nacional, institucion_propietaria_id=institucion.id,
        origen=Origen.simat, calidad=Calidad.original,
    )  # fmt: skip
    session.add(caso)
    await session.flush()
    return caso


async def test_embeber_demandas_fills_missing(institucion):
    async with SessionLocal() as s:
        await _limpiar_pendientes(s)
        caso = await _caso(s, institucion)
        ds = [
            Demanda(caso_id=caso.id, numero=n, texto=f"t{n}", origen=Origen.simat) for n in (1, 2)
        ]
        s.add_all(ds)
        await s.commit()
        e = FakeEmbedder()
        r = await embeber_demandas(s, e)
        await s.commit()
        # one batch with both texts; the query has no ORDER BY, so their order is not guaranteed
        assert r["embebidos"] == 2 and [sorted(x) for x in e.llamadas] == [["t1", "t2"]]
        e2 = FakeEmbedder()
        await embeber_demandas(s, e2)
        assert e2.llamadas == []
        await embeber_demandas(s, e2, [ds[0].id])  # explicit ids recompute
        assert e2.llamadas == [["t1"]]


async def test_demand_text_create_and_edit_enqueue_but_plazo_does_not(
    client, institucion, make_user, cola_embeddings
):
    cola = cola_embeddings
    analista = await make_user(Rol.analista)
    async with SessionLocal() as s:
        caso = await _caso(s, institucion)
        await s.commit()
    await login(client, analista.email)

    r = await client.post(f"/api/casos/{caso.id}/demandas", json={"texto": "agua potable"})
    assert r.status_code in (200, 201)
    did = r.json()["id"]
    assert cola == [did]

    r = await client.patch(f"/api/demandas/{did}", json={"plazo": "2030-01-01"})
    assert r.status_code == 200 and cola == [did]

    r = await client.patch(f"/api/demandas/{did}", json={"texto": "agua y riego"})
    assert r.status_code == 200 and cola == [did, did]


async def test_savepoint_rollback_keeps_pending_ids(institucion, cola_embeddings):
    async with SessionLocal() as s:
        caso = await _caso(s, institucion)
        d = Demanda(caso_id=caso.id, numero=1, texto="x", origen=Origen.simat)
        s.add(d)
        await s.flush()
        async with s.begin_nested() as sp:
            await sp.rollback()
        await s.commit()
        assert cola_embeddings == [str(d.id)]


async def test_import_keeps_text_hash_when_row_changes():
    from app.services.prisma import importar
    from tests.test_prisma_import import fila

    async with SessionLocal() as s:
        await importar(s, [fila(1)])
        await embeber_cambiados(s, FakeEmbedder())
        await s.commit()
        await importar(s, [fila(1, avance_fisico_porcentaje="50.00")])
        e = FakeEmbedder()
        await embeber_cambiados(s, e)
        assert e.llamadas == []
