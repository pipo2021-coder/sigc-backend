import uuid
from datetime import date

import pytest

from app.core.db import SessionLocal
from app.models import Acuerdo, Caso, Compromiso, Demanda, Entidad, Evento, Seguimiento
from app.models.base import Alcance, Origen
from app.models.caso import TipoOrigen
from app.models.demanda import EstadoCompromiso
from app.models.evento import EstadoEvento
from app.services import parecidos_desenlace as pd
from tests.conftest import codigo_caso


def vec(*idx: int, val: float = 1.0) -> list[float]:
    v = [0.0] * 1024
    for i in idx:
        v[i] = val
    return v


async def nuevo_caso(institucion_id, demandas=(), *, estado="acuerdo", sector=None, titulo="Caso"):
    async with SessionLocal() as s:
        caso = Caso(
            id=uuid.uuid4(),
            codigo=codigo_caso(),
            tipo_origen=TipoOrigen.conflicto,
            titulo=titulo,
            estado=estado,
            alcance=Alcance.municipal,
            institucion_propietaria_id=institucion_id,
            sector_id=sector,
            fecha_inicio=date(2025, 1, 1),
            origen=Origen.manual,
        )
        s.add(caso)
        await s.flush()
        for n, emb in enumerate(demandas, 1):
            s.add(
                Demanda(
                    caso_id=caso.id, numero=n, texto=f"d{n}", embedding=emb, origen=Origen.manual
                )
            )
        await s.commit()
        return caso


async def buscar(caso, limite=5):
    async with SessionLocal() as s:
        return await pd.buscar(s, await s.get(Caso, caso.id), limite)


async def test_similarity_mean_best_match_and_sector_boost(institucion):
    base = await nuevo_caso(institucion.id, [vec(0), vec(1), vec(2)], sector="agropecuario")
    b = await nuevo_caso(institucion.id, [vec(0), vec(1), vec(3)])  # (1+1+0)/3
    c = await nuevo_caso(institucion.id, [vec(0), vec(1), vec(3)], sector="agropecuario")
    d = await nuevo_caso(institucion.id, [vec(0), vec(1), vec(2)], sector="agropecuario")
    por_id = {x["id"]: x for x in await buscar(base)}
    assert por_id[b.id]["similitud"] == pytest.approx(2 / 3, abs=1e-3)
    assert por_id[c.id]["similitud"] == pytest.approx(0.8, abs=1e-3)
    assert por_id[d.id]["similitud"] == 1.0  # boost is capped
    assert set(por_id[b.id]) >= {
        "id",
        "codigo",
        "titulo",
        "anio",
        "similitud",
        "desenlace",
        "resumen",
    }
    assert por_id[b.id]["anio"] == 2025
    sims = [x["similitud"] for x in await buscar(base)]
    assert sims == sorted(sims, reverse=True)


async def test_threshold_and_same_institution_only(institucion):
    base = await nuevo_caso(institucion.id, [vec(0), vec(1)])
    ok = await nuevo_caso(institucion.id, [vec(0), vec(1)])
    bajo = await nuevo_caso(institucion.id, [vec(0), vec(5)])  # 0.5 < 0.6
    sin_emb = await nuevo_caso(institucion.id, [None])
    async with SessionLocal() as s:
        otra = Entidad(nombre="Otra", nivel=Alcance.nacional, origen=Origen.manual)
        s.add(otra)
        await s.commit()
    ajeno = await nuevo_caso(otra.id, [vec(0), vec(1)])
    ids = {x["id"] for x in await buscar(base)}
    assert ids == {ok.id}
    assert not {base.id, bajo.id, sin_emb.id, ajeno.id} & ids


async def test_limit_top_five(institucion):
    base = await nuevo_caso(institucion.id, [vec(0)])
    for _ in range(7):
        await nuevo_caso(institucion.id, [vec(0)])
    assert len(await buscar(base)) == 5


async def test_outcome_rule(institucion):
    emb = [vec(0)]
    base = await nuevo_caso(institucion.id, emb)
    cerrado = await nuevo_caso(institucion.id, emb, estado="cerrado")
    vig_ok = await nuevo_caso(institucion.id, emb, estado="vigilancia")
    vig_mal = await nuevo_caso(institucion.id, emb, estado="vigilancia")
    bloqueo = await nuevo_caso(institucion.id, emb)
    fase = await nuevo_caso(institucion.id, emb)
    abierto = await nuevo_caso(institucion.id, emb)
    vig_vacio = await nuevo_caso(institucion.id, emb, estado="vigilancia")  # no compromisos
    async with SessionLocal() as s:
        for caso, estados in (
            (vig_ok, ("cumplido", "cumplido")),
            (vig_mal, ("cumplido", "pendiente")),
        ):
            ac = Acuerdo(caso_id=caso.id, fecha_firma=date(2025, 3, 1), origen=Origen.manual)
            s.add(ac)
            await s.flush()
            for e in estados:
                s.add(
                    Compromiso(
                        acuerdo_id=ac.id,
                        texto="x",
                        estado=EstadoCompromiso(e),
                        origen=Origen.manual,
                    )
                )
        s.add(
            Evento(
                caso_id=bloqueo.id,
                tipo_evento_id="bloqueo",
                estado=EstadoEvento.levantado,
                origen=Origen.manual,
            )
        )
        s.add(Seguimiento(caso_id=fase.id, fase="confrontacion", origen=Origen.manual))
        await s.commit()
    por_id = {x["id"]: x for x in await buscar(base, 20)}
    assert por_id[cerrado.id]["desenlace"] == "resuelto"
    assert por_id[vig_ok.id]["desenlace"] == "resuelto"
    assert por_id[vig_mal.id]["desenlace"] == "abierto"
    assert por_id[bloqueo.id]["desenlace"] == "medidas_de_hecho"
    assert por_id[fase.id]["desenlace"] == "medidas_de_hecho"
    assert por_id[abierto.id]["desenlace"] == "abierto"
    assert por_id[vig_vacio.id]["desenlace"] == "abierto"  # nothing to have fulfilled yet
    assert "2025" in por_id[vig_ok.id]["resumen"]  # latest agreement date
    assert "Bloqueo" in por_id[bloqueo.id]["resumen"]  # latest event


def test_huella_is_order_independent():
    a, b = uuid.uuid4(), uuid.uuid4()
    assert pd.huella([{"id": a}, {"id": b}]) == pd.huella([{"id": b}, {"id": a}])
    assert pd.huella([{"id": a}]) != pd.huella([{"id": a}, {"id": b}])


def test_huella_changes_with_outcome_and_prompt_version():
    a = uuid.uuid4()
    abierto, cerrado = [{"id": a, "desenlace": "abierto"}], [{"id": a, "desenlace": "resuelto"}]
    assert pd.huella(abierto) != pd.huella(cerrado)
    assert pd.huella(abierto, "v1") != pd.huella(abierto, "v2")
