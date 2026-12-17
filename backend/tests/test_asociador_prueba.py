import hashlib
import json
import uuid
from datetime import timedelta

import pytest
from sqlalchemy import delete, func, select, text

from app.agents import llm
from app.agents.asociador.schema import Juicio
from app.core.config import settings
from app.core.dates import hoy_la_paz
from app.core.db import SessionLocal, engine
from app.models import Caso, CasoHdr, Propuesta, StagingCodiceDocumento
from app.models.aprendizaje import Configuracion, Etiqueta, FuenteEtiqueta
from app.models.base import Alcance, Origen
from app.models.caso import TipoOrigen
from app.models.propuesta import EstadoPropuesta
from scripts import asociador_prueba as ap
from scripts.pasada_historica import CLAVE_GASTO, LOCK_KEY
from tests.conftest import codigo_caso

TITULO = "Pliego de regantes de Sucre"
REF = "PLIEGO PETITORIO REGANTES SUCRE"
DESC = "Presentado por: ASOCIACION DE REGANTES YOTALA\ntest asociador prueba"
REM = "ASOCIACION DE REGANTES YOTALA"


@pytest.fixture(autouse=True)
async def limpio():
    async def borrar():
        async with SessionLocal() as s:
            await s.execute(delete(Propuesta).where(Propuesta.objeto_tipo == "asociacion_hdr"))
            await s.execute(delete(StagingCodiceDocumento))
            await s.execute(
                delete(Configuracion).where(Configuracion.clave.in_([CLAVE_GASTO, ap.CLAVE_HECHOS]))
            )
            await s.execute(delete(Caso).where(Caso.descripcion.like("%test asociador prueba")))
            await s.commit()

    await borrar()
    yield
    await borrar()


@pytest.fixture
def ia(monkeypatch):
    """Verdicts by NUR found in the prompt's user text; default no_relacionado."""
    veredictos: dict[str, str] = {}
    llamadas: list[str] = []

    async def falso(sistema, usuario, esquema, **k):
        llamadas.append(usuario)
        rel = next((v for nur, v in veredictos.items() if f"CITE-{nur}" in usuario), None)
        j = Juicio(relacion=rel or "no_relacionado", justificacion="x", confianza=0.9)
        return llm.Resultado(j, 1, 100)

    monkeypatch.setattr("app.agents.llm.completar_json", falso)
    ia.veredictos, ia.llamadas = veredictos, llamadas
    return ia


async def _caso(institucion, nurs=("E-1",), dias=10) -> uuid.UUID:
    async with SessionLocal() as s:
        caso = Caso(
            id=uuid.uuid4(), codigo=codigo_caso(),
            tipo_origen=TipoOrigen.pliego, titulo=TITULO, descripcion=DESC,
            estado="recibido", alcance=Alcance.nacional, institucion_propietaria_id=institucion.id,
            origen=Origen.codice, fecha_inicio=hoy_la_paz() - timedelta(days=dias),
        )  # fmt: skip
        s.add(caso)
        await s.flush()
        for nur in nurs:
            s.add(CasoHdr(caso_id=caso.id, fuente="codice2", nur=nur, origen="codice"))
        await s.commit()
        return caso.id


async def _doc(nur, dias=10, referencia=REF):
    fecha = (hoy_la_paz() - timedelta(days=dias)).isoformat() + " 10:00:00"
    payload = {
        "id": nur, "nur": nur, "codigo": f"CITE-{nur}", "referencia": referencia,
        "institucion_remitente": REM, "fecha_creacion": fecha,
    }  # fmt: skip
    async with SessionLocal() as s:
        s.add(StagingCodiceDocumento(
            archivo="codice2", id_fuente=nur, payload=payload,
            hash_registro=hashlib.sha256(nur.encode()).hexdigest(),
        ))  # fmt: skip
        await s.commit()


async def _main(**k):
    async with SessionLocal() as s:
        return await ap.main(s, **k)


async def _props(caso_id):
    async with SessionLocal() as s:
        props = list(await s.scalars(select(Propuesta).where(Propuesta.objeto_id == caso_id)))
        etiquetas = list(
            await s.scalars(
                select(Etiqueta).where(Etiqueta.propuesta_id.in_([p.id for p in props]))
            )
        )
        return props, etiquetas


async def test_finds_true_hdr_and_labels_correct(institucion, ia):
    caso_id = await _caso(institucion)
    await _doc("E-1")
    await _doc("E-2")
    ia.veredictos |= {"E-1": "misma_nota", "E-2": "no_relacionado"}
    r = await _main()
    assert (r["casos"], r["propuestas"], r["correctas"], r["encontradas"]) == (1, 1, 1, 1)
    props, etiquetas = await _props(caso_id)
    assert len(props) == 1 and props[0].historica
    assert props[0].estado == EstadoPropuesta.pendiente
    assert [(e.fuente, e.correcta) for e in etiquetas] == [(FuenteEtiqueta.codice, True)]
    async with SessionLocal() as s:  # never applied
        n = await s.scalar(
            select(func.count()).select_from(CasoHdr).where(CasoHdr.caso_id == caso_id)
        )
    assert n == 1


async def test_wrong_hdr_labels_incorrect(institucion, ia):
    caso_id = await _caso(institucion)
    await _doc("E-1")
    await _doc("E-2")
    ia.veredictos |= {"E-2": "misma_nota"}
    r = await _main()
    assert (r["propuestas"], r["correctas"], r["encontradas"]) == (1, 0, 0)
    _, etiquetas = await _props(caso_id)
    assert [e.correcta for e in etiquetas] == [False]


async def test_other_cases_hdrs_stay_as_distractors(institucion, ia):
    caso_id = await _caso(institucion)
    await _caso(institucion, nurs=("E-9",), dias=200)  # out of the 15-day window of the first
    await _doc("E-1")
    await _doc("E-9")  # belongs to the other case, near this one
    ia.veredictos |= {"E-9": "misma_nota"}
    r = await _main()
    props, etiquetas = await _props(caso_id)
    assert [p.contenido["nur"] for p in props] == ["E-9"]
    assert [e.correcta for e in etiquetas] == [False]
    assert r["encontradas"] == 0


async def test_rerun_skips_done_cases_and_spends_nothing(institucion, ia):
    await _caso(institucion)
    await _doc("E-1")
    ia.veredictos |= {"E-1": "misma_nota"}
    await _main()
    llamadas = len(ia.llamadas)
    async with SessionLocal() as s:
        gasto = await s.scalar(
            select(Configuracion.valor).where(Configuracion.clave == CLAVE_GASTO)
        )
    assert float(gasto) > 0
    r = await _main()
    assert r["casos"] == 0 and r["gasto_usd_centavos"] == 0
    assert len(ia.llamadas) == llamadas
    async with SessionLocal() as s:
        assert (
            await s.scalar(select(Configuracion.valor).where(Configuracion.clave == CLAVE_GASTO))
            == gasto
        )


async def test_stops_at_budget(institucion, ia, monkeypatch):
    caso_id = await _caso(institucion)
    await _doc("E-1")
    async with SessionLocal() as s:
        s.add(Configuracion(clave=CLAVE_GASTO, valor=json.dumps(settings.pasada_tope_usd)))
        await s.commit()
    r = await _main()
    assert ia.llamadas == [] and r["propuestas"] == 0
    assert (await _props(caso_id))[0] == []


async def test_simular_calls_nothing(institucion, ia):
    caso_id = await _caso(institucion)
    await _doc("E-1")
    r = await _main(simular=True)
    assert ia.llamadas == [] and r["propuestas"] == 0 and r["gasto_usd_centavos"] >= 0
    assert (await _props(caso_id))[0] == []
    async with SessionLocal() as s:
        assert await s.get(Configuracion, CLAVE_GASTO) is None


async def test_all_non_unen_case_is_not_charged_again(institucion, ia):
    await _caso(institucion)
    await _doc("E-1")  # the model answers no_relacionado: no proposal is stored
    r1 = await _main()
    assert r1["casos"] == 1 and r1["propuestas"] == 0 and len(ia.llamadas) == 1
    async with SessionLocal() as s:
        gasto = await s.scalar(
            select(Configuracion.valor).where(Configuracion.clave == CLAVE_GASTO)
        )
    r2 = await _main()
    assert r2["casos"] == 0 and len(ia.llamadas) == 1
    async with SessionLocal() as s:
        assert (
            await s.scalar(select(Configuracion.valor).where(Configuracion.clave == CLAVE_GASTO))
            == gasto
        )


async def test_skips_when_another_pass_holds_the_lock(institucion, ia, capsys):
    await _caso(institucion)
    await _doc("E-1")
    async with engine.connect() as lock:
        await lock.scalar(text("SELECT pg_advisory_lock(:k)"), {"k": LOCK_KEY})
        try:
            r = await _main()
        finally:
            await lock.scalar(text("SELECT pg_advisory_unlock(:k)"), {"k": LOCK_KEY})
    assert r == {} and ia.llamadas == []
    assert "Otra pasada en curso, se omite." in capsys.readouterr().out


async def test_provider_errors_leave_no_proposal_retry_and_stop_after_three(
    institucion, ia, monkeypatch
):
    casos = [await _caso(institucion, nurs=(f"E-{i}",)) for i in range(4)]
    await _doc("E-0")
    llamadas = []

    async def caido(*a, **k):
        llamadas.append(1)
        raise RuntimeError("caído")

    monkeypatch.setattr("app.agents.llm.completar_json", caido)
    r = await _main()
    assert len(llamadas) == 3 and r["interrumpido"] == 1
    for c in casos:
        assert await _props(c) == ([], [])
    async with SessionLocal() as s:
        hechos = await s.get(Configuracion, ap.CLAVE_HECHOS)
    assert not hechos or json.loads(hechos.valor) == []  # none marked done: all retried
