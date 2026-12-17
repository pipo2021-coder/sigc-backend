"""The daily chain (import -> embeddings -> alerts) with a fake reader: never the real PRISMA."""

import pytest
from sqlalchemy import delete, select

from app.agents.normalizer import __main__ as normalizer
from app.agents.normalizer.agent import load_context
from app.core.db import SessionLocal
from app.integrations import prisma as conector
from app.models import Alerta, Demanda, Proyecto, StagingPrismaProyecto
from app.models.alerta import TipoAlerta
from app.models.base import Origen, Rol
from app.services.prisma import ARCHIVO, limpiar
from app.workers import prisma_tasks
from tests.test_embeddings import FakeEmbedder, _caso
from tests.test_prisma_import import fila

IDS = range(9_600_000, 9_600_003)


class CortoEmbedder(FakeEmbedder):
    """Returns one vector fewer than asked: zip(strict) raises after pairing some of them."""

    def encode(self, texts):
        return super().encode(texts)[:-1]


@pytest.fixture(autouse=True)
async def _limpiar(monkeypatch):
    async def leer():
        # One stalled work so the alerts step commits (and would carry any dirty state).
        return [fila(IDS[0], estado_ejecucion=None, estado_paralizado="X")] + [
            fila(i) for i in IDS[1:]
        ]

    monkeypatch.setattr(conector, "leer_proyectos", leer)
    yield
    async with SessionLocal() as s:
        await s.execute(delete(Proyecto))
        await s.execute(
            delete(StagingPrismaProyecto).where(
                StagingPrismaProyecto.archivo == ARCHIVO,
                StagingPrismaProyecto.id_fuente.in_([str(i) for i in IDS]),
            )
        )
        await s.commit()


async def _vectores():
    async with SessionLocal() as s:
        return list(
            await s.scalars(
                select(Proyecto.embedding.is_not(None)).where(Proyecto.prisma_id.in_(list(IDS)))
            )
        )


async def test_failed_embeddings_keep_import_and_alerts_and_write_no_half_vectors(
    institucion, make_user, monkeypatch
):
    await make_user(Rol.analista)
    async with SessionLocal() as s:
        caso = await _caso(s, institucion)
        caso.municipio_ine = limpiar(fila(1), (await load_context(s)).geo)["municipio_ine"]
        demanda = Demanda(caso_id=caso.id, numero=1, texto="riego", origen=Origen.simat)
        s.add(demanda)
        await s.commit()

    monkeypatch.setattr(normalizer, "build_embedder", lambda: CortoEmbedder())
    r = await prisma_tasks._importar()
    assert r["leidos"] == 3 and "alertas" in r and "embeddings" not in r
    assert await _vectores() == [False, False, False]
    async with SessionLocal() as s:
        alerta = await s.scalar(
            select(Alerta).where(
                Alerta.objeto_id == caso.id, Alerta.tipo == TipoAlerta.inversion_trabada
            )
        )
        assert alerta is not None

    monkeypatch.setattr(normalizer, "build_embedder", lambda: FakeEmbedder(fail=True))
    r = await prisma_tasks._importar()
    assert r["embeddings"]["pendientes"] >= 3 and "alertas" in r

    monkeypatch.setattr(normalizer, "build_embedder", lambda: FakeEmbedder())
    r = await prisma_tasks._importar()
    assert r["embeddings_demandas"]["embebidos"] >= 1 and "alertas" in r
    assert await _vectores() == [True, True, True]
    async with SessionLocal() as s:
        assert (await s.get(Demanda, demanda.id)).embedding is not None
