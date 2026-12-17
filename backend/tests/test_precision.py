import json
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from sqlalchemy import select

from app.core.db import SessionLocal, engine
from app.models import Etiqueta, Propuesta
from app.models.aprendizaje import FuenteEtiqueta
from app.services.precision import MINIMO, Medida, precision_por_tipo, registrar_real

RIESGO = ("riesgo", "riesgo_caso")


@pytest.fixture(autouse=True)
async def conexiones_frescas():
    # test_migration_0040 recreates the enum types: pooled connections would hold stale OIDs
    await engine.dispose()


async def _prop(session, agente, tipo, objeto_id, correcta, edad_dias=0, historica=False):
    p = Propuesta(
        agente=agente, objeto_tipo=tipo, objeto_id=objeto_id, contenido={}, historica=historica,
        version_prompt="prompt_v1",
        created_at=datetime.now(UTC) - timedelta(days=edad_dias),
    )  # fmt: skip
    session.add(p)
    await session.flush()
    session.add(Etiqueta(propuesta_id=p.id, fuente=FuenteEtiqueta.codice, correcta=correcta))
    await session.flush()
    return p


async def test_precision_counts_one_label_per_object():
    ag = f"t{uuid.uuid4().hex[:8]}"
    async with SessionLocal() as s:
        viejo = uuid.uuid4()
        await _prop(s, ag, "x", viejo, False, edad_dias=5, historica=True)
        await _prop(s, ag, "x", viejo, True, edad_dias=1)  # newest wins
        otro = uuid.uuid4()
        malo = await _prop(s, ag, "x", otro, False)
        m = next(m for m in await precision_por_tipo(s) if m.agente == ag)
        await s.rollback()
    assert (m.n, m.aciertos, m.precision) == (2, 1, 0.5)
    assert m.ultimos_errores == [malo.id]


async def test_registrar_real_writes_metrics_only(tmp_path: Path):
    ag = f"t{uuid.uuid4().hex[:8]}"
    (tmp_path / f"{ag}.json").write_text(json.dumps({"agente": ag, "registros": []}))
    async with SessionLocal() as s:
        await _prop(s, ag, "x", uuid.uuid4(), True)
        await _prop(s, ag, "x", uuid.uuid4(), False)
        reg = await registrar_real(s, ag, ruta=tmp_path)
        await s.rollback()
    guardado = json.loads((tmp_path / f"{ag}.json").read_text())["registros"]
    assert guardado == [reg]
    assert set(reg) == {"set", "prompt_version", "modelo", "fecha", "n", "precision"}
    assert (reg["set"], reg["n"], reg["precision"], reg["prompt_version"]) == (
        "real", 2, 0.5, "prompt_v1",
    )  # fmt: skip


async def test_registrar_real_starts_the_file_of_an_agent_without_one(tmp_path: Path):
    """B5-71: normalizer and asociador have no results file; asking for theirs raised."""
    ag = f"t{uuid.uuid4().hex[:8]}"
    async with SessionLocal() as s:
        await _prop(s, ag, "x", uuid.uuid4(), True)
        reg = await registrar_real(s, ag, ruta=tmp_path)
        await s.rollback()
    assert json.loads((tmp_path / f"{ag}.json").read_text()) == {"agente": ag, "registros": [reg]}


async def test_historical_riesgo_labels_do_not_make_it_eligible():
    """Historical riesgo read the case as it is today (outcome included): measured apart."""
    async with SessionLocal() as s:
        props = [
            Propuesta(agente="riesgo", objeto_tipo="riesgo_caso", objeto_id=uuid.uuid4(),
                      contenido={}, historica=True)
            for _ in range(MINIMO)
        ]  # fmt: skip
        s.add_all(props)
        await s.flush()
        s.add_all(
            Etiqueta(propuesta_id=p.id, fuente=FuenteEtiqueta.desenlace, correcta=True)
            for p in props
        )
        await s.flush()
        m = next(m for m in await precision_por_tipo(s) if (m.agente, m.objeto_tipo) == RIESGO)
        await s.rollback()
    assert m.n_historico >= MINIMO and m.aciertos_historico >= MINIMO
    assert not m.elegible
    # The rule on fixed numbers: riesgo's n is live only; other types count historical labels.
    historicas = {"n_historico": MINIMO, "aciertos_historico": MINIMO}
    assert not Medida(*RIESGO, **historicas).elegible
    assert Medida("competencia", "competencia_demanda", n=MINIMO, aciertos=MINIMO,
                  **historicas).elegible  # fmt: skip
    assert Medida(*RIESGO, n=MINIMO, aciertos=MINIMO, **historicas).elegible


async def test_newer_historical_never_shadows_live_riesgo_label():
    async with SessionLocal() as s:
        objeto = uuid.uuid4()
        await _prop(s, "riesgo", "riesgo_caso", objeto, True, edad_dias=3)
        await _prop(s, "riesgo", "riesgo_caso", objeto, False, historica=True)  # newer
        m = next(m for m in await precision_por_tipo(s) if (m.agente, m.objeto_tipo) == RIESGO)
        mias = (m.n, m.aciertos, m.n_historico, m.aciertos_historico)
        await s.rollback()
    vivas_antes = await _contar_riesgo()
    assert mias[0] == vivas_antes[0] + 1 and mias[1] == vivas_antes[1] + 1  # the live one counts
    assert mias[2] == vivas_antes[2] + 1 and mias[3] == vivas_antes[3]  # the historical apart


async def _contar_riesgo():
    async with SessionLocal() as s:
        m = next(
            (m for m in await precision_por_tipo(s) if (m.agente, m.objeto_tipo) == RIESGO),
            Medida(*RIESGO),
        )
        return m.n, m.aciertos, m.n_historico, m.aciertos_historico


def test_why_not_eligible_in_plain_spanish():
    rev = ("classifier", "clasificacion_caso_existente")
    m = Medida(*rev, n=40, aciertos=40)
    assert m.motivo_no_elegible == "Faltan 60 casos para llegar a 100"
    m = Medida(*rev, n=100, aciertos=90)
    assert m.motivo_no_elegible == "Acierta menos de 95 de cada 100"
    m = Medida(*rev, n=100, aciertos=100)
    assert (m.elegible, m.motivo_no_elegible) == (True, None)
    # riesgo: historical labels do not count, only the live n
    m = Medida(*RIESGO, n=10, aciertos=10, n_historico=500, aciertos_historico=500)
    assert m.motivo_no_elegible == "Faltan 90 casos para llegar a 100"


ASOC = ("asociador", "asociacion_hdr")


async def _casos(session, n, correctas, historica):
    """n cases of one proposal each, the first `correctas` right (bulk insert)."""
    props = [
        Propuesta(agente=ASOC[0], objeto_tipo=ASOC[1], objeto_id=uuid.uuid4(), contenido={},
                  historica=historica, version_prompt="prompt_v1")
        for _ in range(n)
    ]  # fmt: skip
    session.add_all(props)
    await session.flush()
    session.add_all(
        Etiqueta(propuesta_id=p.id, fuente=FuenteEtiqueta.codice, correcta=i < correctas)
        for i, p in enumerate(props)
    )
    await session.flush()


async def _medida_asociador(session):
    return next(m for m in await precision_por_tipo(session) if (m.agente, m.objeto_tipo) == ASOC)


async def test_asociador_case_with_one_wrong_proposal_counts_wrong():
    async with SessionLocal() as s:
        mal, bien, huerfano = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
        for oid, ok in ((mal, True), (mal, False), (bien, True), (bien, True), (huerfano, True)):
            await _prop(s, *ASOC, oid, ok)
        # a labelled one next to an unlabelled one: only the labelled counts
        s.add(Propuesta(agente=ASOC[0], objeto_tipo=ASOC[1], objeto_id=huerfano, contenido={}))
        await s.flush()
        m = await _medida_asociador(s)
        await s.rollback()
    assert (m.n, m.aciertos) == (3, 2)
    assert (m.n_vivas, m.aciertos_vivas) == (3, 2)


async def test_asociador_needs_30_live_labels():
    async with SessionLocal() as s:
        await _casos(s, 95, 95, historica=True)
        await _casos(s, 10, 10, historica=False)
        m = await _medida_asociador(s)
        await s.rollback()
    assert (m.n, m.elegible) == (105, False)
    assert m.motivo_no_elegible == "Faltan 20 decisiones reales para llegar a 30"


async def test_detector_needs_30_live_labels():
    det = ("detector", "caso_codice")
    async with SessionLocal() as s:
        for n, historica in ((95, True), (10, False)):
            props = [
                Propuesta(agente=det[0], objeto_tipo=det[1], objeto_id=uuid.uuid4(),
                          contenido={}, historica=historica, version_prompt="prompt_v1")
                for _ in range(n)
            ]  # fmt: skip
            s.add_all(props)
            await s.flush()
            s.add_all(
                Etiqueta(propuesta_id=p.id, fuente=FuenteEtiqueta.codice, correcta=True)
                for p in props
            )
            await s.flush()
        m = next(m for m in await precision_por_tipo(s) if (m.agente, m.objeto_tipo) == det)
        await s.rollback()
    assert (m.n, m.n_vivas) == (105, 10)
    assert m.motivo_no_elegible == "Faltan 20 decisiones reales para llegar a 30"


async def test_asociador_live_precision_must_reach_95():
    async with SessionLocal() as s:
        await _casos(s, 80, 80, historica=True)
        await _casos(s, 30, 27, historica=False)
        m = await _medida_asociador(s)
        await s.rollback()
    assert m.motivo_no_elegible == "Con casos reales acierta menos de 95 de cada 100"
    assert m.precision_vivas == 0.9


async def test_asociador_eligible():
    async with SessionLocal() as s:
        await _casos(s, 80, 80, historica=True)
        await _casos(s, 30, 30, historica=False)
        m = await _medida_asociador(s)
        await s.rollback()
    assert m.elegible is True


async def test_asociador_cited_links_do_not_feed_the_live_floor():
    async with SessionLocal() as s:
        props = [
            Propuesta(agente=ASOC[0], objeto_tipo=ASOC[1], objeto_id=uuid.uuid4(),
                      contenido={"relacion": "citada_en_simat"}, version_prompt="prompt_v1")
            for _ in range(40)
        ]  # fmt: skip
        s.add_all(props)
        await s.flush()
        s.add_all(
            Etiqueta(propuesta_id=p.id, fuente=FuenteEtiqueta.analista, correcta=True)
            for p in props
        )
        await s.flush()
        medidas = [m for m in await precision_por_tipo(s) if (m.agente, m.objeto_tipo) == ASOC]
        await s.rollback()
    assert all(m.n_vivas == 0 and not m.elegible for m in medidas)


async def test_asociador_rule_based_labels_stay_out_of_the_measure():
    async with SessionLocal() as s:
        oid = uuid.uuid4()
        viejo = await _prop(s, *ASOC, oid, False, edad_dias=2)
        viejo.version_prompt = "reglas_v1"
        await _prop(s, *ASOC, oid, True, edad_dias=1)
        m = await _medida_asociador(s)
        await s.rollback()
    assert (m.n, m.aciertos) == (1, 1)


async def test_labels_of_silence_do_not_count():
    """B5-65: implicit-acceptance labels written before the ruling stay in the table, unread."""
    agente, tipo = f"a-{uuid.uuid4().hex[:6]}", "riesgo_caso"
    async with SessionLocal() as s:
        await _prop(s, agente, tipo, uuid.uuid4(), True)
        p = await _prop(s, agente, tipo, uuid.uuid4(), True)
        e = await s.scalar(select(Etiqueta).where(Etiqueta.propuesta_id == p.id))
        e.detalle = {"implicita": True}
        await s.commit()
        (m,) = [m for m in await precision_por_tipo(s) if m.agente == agente]
    assert (m.n, m.aciertos) == (1, 1)


async def test_measure_says_what_it_counts_and_how_it_moves():
    """B5-65: labels by source. B5-70: the last 30 days against the 30 before, by label date."""
    agente, tipo = f"a-{uuid.uuid4().hex[:6]}", "competencia_demanda"
    ahora = datetime.now(UTC)
    casos = [  # (source, right, label age in days)
        (FuenteEtiqueta.codice, True, 1), (FuenteEtiqueta.analista, False, 10),
        (FuenteEtiqueta.codice, True, 40), (FuenteEtiqueta.codice, True, 45),
        (FuenteEtiqueta.desenlace, True, 59), (FuenteEtiqueta.codice, False, 200),
    ]  # fmt: skip
    async with SessionLocal() as s:
        for fuente, correcta, edad in casos:
            p = await _prop(s, agente, tipo, uuid.uuid4(), correcta)
            e = await s.scalar(select(Etiqueta).where(Etiqueta.propuesta_id == p.id))
            e.fuente, e.created_at = fuente, ahora - timedelta(days=edad)
        await s.commit()
        (m,) = [m for m in await precision_por_tipo(s) if m.agente == agente]
    assert m.por_fuente == {"codice": 4, "analista": 1, "desenlace": 1}
    assert (m.reciente, m.anterior) == ((2, 1), (3, 3))
