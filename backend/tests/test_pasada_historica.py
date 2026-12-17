"""Historical 2026 pass over the Batch API: the batch client is faked, nothing leaves the test."""

import json
import uuid
from types import SimpleNamespace

import pytest
from sqlalchemy import delete, select

from app.agents.riesgo.rubrica import FACTORES
from app.core.dates import LA_PAZ
from app.core.db import SessionLocal
from app.models import Alerta, Caso, CasoHdr, Propuesta, StagingCodiceDocumento
from app.models.aprendizaje import Configuracion
from app.models.base import Rol
from app.models.propuesta import EstadoPropuesta
from app.services import precision
from scripts import pasada_historica as ph
from tests.conftest import login
from tests.test_detector import PLIEGO, _doc
from tests.test_escalamiento import _escenario
from tests.test_propuestas import _preparar, duena  # noqa: F401 (fixture)

FECHA = "2026-09-01 10:00:00"  # first tranche
HDR = "Solicitamos construir la represa."


def _nur() -> str:
    """Unique per test: other modules tie HDRs such as "N1" to cases in the shared database."""
    return f"NH{uuid.uuid4().hex[:8]}"


class Cliente:
    """Stands in for anthropic.AsyncAnthropic: `responder(request)` gives (text, in, out), None
    (expired), or "errored" / "canceled"."""

    def __init__(self, responder=None, falla_create=None, falla_retrieve=None):
        self.responder = responder
        self.falla_create, self.falla_retrieve = falla_create, falla_retrieve
        self.lotes: list[list[dict]] = []
        self.creados = 0
        self.messages = SimpleNamespace(batches=self)

    async def create(self, requests):
        if self.responder is None:
            raise AssertionError("no API call expected")
        if self.falla_create:
            raise self.falla_create
        self.creados += 1
        self.lotes.append(requests)
        return SimpleNamespace(id=f"lote{len(self.lotes)}")

    async def retrieve(self, id_):
        if self.falla_retrieve:
            raise self.falla_retrieve
        return SimpleNamespace(processing_status="ended")

    async def results(self, id_):
        requests = self.lotes[int(id_[4:]) - 1]

        async def gen():
            for r in reversed(requests):  # any order
                salida = self.responder(r)
                if salida is None or isinstance(salida, str):
                    tipo = salida or "expired"
                    yield SimpleNamespace(
                        custom_id=r["custom_id"], result=SimpleNamespace(type=tipo)
                    )
                    continue
                texto, ent, sal = salida
                msg = SimpleNamespace(
                    content=[SimpleNamespace(type="text", text=texto)],
                    usage=SimpleNamespace(input_tokens=ent, output_tokens=sal),
                )
                yield SimpleNamespace(
                    custom_id=r["custom_id"], result=SimpleNamespace(type="succeeded", message=msg)
                )

        return gen()


@pytest.fixture(autouse=True)
async def limpio(monkeypatch):
    async def sin_etiquetas(session):
        return {}

    monkeypatch.setattr(ph.etiquetas, "etiquetar_todo", sin_etiquetas)  # no CÓDICE in tests

    async def borrar():
        async with SessionLocal() as s:
            await s.execute(delete(Propuesta).where(Propuesta.historica.is_(True)))
            await s.execute(delete(Propuesta).where(Propuesta.objeto_tipo == "caso_codice"))
            await s.execute(delete(StagingCodiceDocumento))
            await s.execute(delete(Configuracion).where(Configuracion.clave.like("pasada_%")))
            await s.commit()

    await borrar()
    yield
    await borrar()


async def _docs(*docs):
    async with SessionLocal() as s:
        s.add_all(docs)
        await s.commit()
        return [d.id for d in docs]


async def _correr(cliente, **kw):
    async with SessionLocal() as s:
        return await ph.correr(s, cliente, lector=lambda fuente, nur: HDR, espera=0, **kw)


async def _gasto() -> float | None:
    async with SessionLocal() as s:
        v = await s.scalar(select(Configuracion.valor).where(Configuracion.clave == ph.CLAVE_GASTO))
    return float(v) if v is not None else None


async def _historicas():
    async with SessionLocal() as s:
        return list(await s.scalars(select(Propuesta).where(Propuesta.historica.is_(True))))


async def test_stops_before_exceeding_cap(capsys):
    await _docs(_doc(1, _nur(), "Pliego petitorio", fecha=FECHA))
    async with SessionLocal() as s:
        s.add(Configuracion(clave=ph.CLAVE_GASTO, valor="39.999"))  # a previous run's spend
        await s.commit()
    cliente = Cliente(lambda r: (json.dumps(PLIEGO), 10, 10))
    await _correr(cliente, tope=40)
    assert cliente.lotes == []  # estimate would pass the cap: nothing submitted
    assert await _gasto() == pytest.approx(39.999)  # never reset
    assert await _historicas() == []
    assert "se omite" in capsys.readouterr().out


async def test_invalid_result_stored_as_requiere_revision_and_costed(capsys):
    malo, vencido = await _docs(
        _doc(1, _nur(), "Pliego petitorio", fecha=FECHA),
        _doc(2, _nur(), "Pliego de regantes", fecha=FECHA),
    )

    def responder(r):
        return ("esto no es JSON", 1_000, 200) if r["custom_id"] == f"det-{malo.hex}" else None

    cliente = Cliente(responder)
    await _correr(cliente, tope=40)
    [p] = await _historicas()
    assert p.objeto_id == malo and p.objeto_tipo == "caso_codice"
    assert p.estado == EstadoPropuesta.requiere_revision
    assert "salida_invalida" in p.contenido["revision"]
    # 1,000 in at $1/M + 200 out at $5/M; the expired request is not billed
    assert await _gasto() == pytest.approx(0.002)
    assert "Tramo 1: $0.00 gastado, acumulado $0.00 de $40" in capsys.readouterr().out
    params = cliente.lotes[0][0]["params"]
    assert params["model"] == "claude-sonnet-5-5" and params["max_tokens"] == 4_000
    assert not {"temperature", "top_p", "top_k", "thinking"} & set(params)
    # A re-run continues the count and only retries what never came back.
    await _correr(cliente, tope=40)
    assert [r["custom_id"] for r in cliente.lotes[1]] == [f"det-{vencido.hex}"]
    assert await _gasto() == pytest.approx(0.002)


async def test_stops_when_types_reach_100(monkeypatch, capsys):
    await _docs(_doc(1, _nur(), "Pliego petitorio", fecha=FECHA))

    async def llenas(session):
        return [precision.Medida(a, t, n=100, aciertos=100) for a, t in precision.REVERSIBLES]

    monkeypatch.setattr(ph.precision, "precision_por_tipo", llenas)
    cliente = Cliente(lambda r: (json.dumps(PLIEGO), 10, 10))
    await _correr(cliente, tope=40)
    assert cliente.lotes == []
    assert "100" in capsys.readouterr().out


async def test_stops_when_labellable_types_reach_100_without_classifier(monkeypatch, capsys):
    await _docs(_doc(1, _nur(), "Pliego petitorio", fecha=FECHA))

    async def sin_clasificador(session):
        return [
            precision.Medida(a, t, n=100, aciertos=100)
            for a, t in precision.REVERSIBLES
            if a != "classifier"
        ]

    monkeypatch.setattr(ph.precision, "precision_por_tipo", sin_clasificador)
    cliente = Cliente(lambda r: (json.dumps(PLIEGO), 10, 10))
    await _correr(cliente, tope=40)
    assert cliente.lotes == []
    assert "classifier" not in capsys.readouterr().out


async def test_simular_makes_no_calls(capsys):
    await _docs(_doc(1, _nur(), "Pliego petitorio", fecha=FECHA))
    await _correr(Cliente(), tope=40, simular=True)  # create() would raise
    out = capsys.readouterr().out
    assert "Tramo 1" in out and "Estimado total" in out
    assert await _gasto() is None and await _historicas() == []


async def test_detected_pliego_runs_case_agents_as_historical(institucion):
    caso, demanda, dire, *_ = await _escenario(institucion, competente=False)
    nur = _nur()
    [doc] = await _docs(_doc(1, nur, "Pliego petitorio", fecha=FECHA))
    async with SessionLocal() as s:
        s.add(CasoHdr(caso_id=caso.id, fuente="codice2", nur=nur, origen="manual"))
        await s.commit()
    salidas = {
        "det": PLIEGO,
        "cls": {"sector": None, "tipo_origen": "pliego", "fase": None, "alcance": "municipal",
                "confianza": 0.9, "justificacion": "Pliego de riego."},
        "cmp": {"cargo_id": str(dire.id), "fuera_de_competencia": False,
                "justificacion": "Es suyo.", "confianza": 0.99},
        "rsg": {"factores": {f: {"puntos": None, "razon": "sin dato"} for f in FACTORES},
                "medida_estatal": False, "confianza": 0.99},
    }  # fmt: skip
    cliente = Cliente(lambda r: (json.dumps(salidas[r["custom_id"][:3]]), 100, 50))
    await _correr(cliente, tope=40)
    assert len(cliente.lotes) == 2
    # No classifier request: a historical classification can never get a label.
    assert not any(r["custom_id"].startswith("cls-") for lote in cliente.lotes for r in lote)
    por_tipo = {p.objeto_tipo: p for p in await _historicas()}
    assert set(por_tipo) == {"caso_codice", "competencia_demanda", "riesgo_caso"}
    assert por_tipo["caso_codice"].objeto_id == doc
    assert por_tipo["competencia_demanda"].objeto_id == demanda.id
    assert por_tipo["riesgo_caso"].objeto_id == caso.id
    # never applied, auto-approved or mirrored on the case
    assert all(p.estado == EstadoPropuesta.pendiente for p in por_tipo.values())
    async with SessionLocal() as s:
        ids = [p.id for p in por_tipo.values()]
        assert not await s.scalar(select(Alerta.id).where(Alerta.objeto_id.in_(ids)).limit(1))
    async with SessionLocal() as s:
        c = await s.get(Caso, caso.id)
        assert c.riesgo_propuesta_id is None and c.riesgo_estado != "propuesto"
    assert await _gasto() == pytest.approx(3 * (100 / 1e6 + 50 * 5 / 1e6))


async def test_historical_not_in_inbox_nor_batch(client, make_user, duena):  # noqa: F811
    pid, _ = await _preparar(desplazamiento=47_000)
    async with SessionLocal() as s:
        (await s.get(Propuesta, pid)).historica = True
        await s.commit()
    await login(client, (await make_user(Rol.analista)).email)
    r = await client.get("/api/propuestas", params={"limit": 200})
    assert str(pid) not in {x["id"] for x in r.json()["items"]}
    r = await client.post("/api/propuestas/lote/aprobar", json={"ids": [str(pid)]})
    assert r.json()["resultados"][0]["error"]["status"] == 404
    r = await client.post(f"/api/propuestas/{pid}/aprobar")
    assert r.status_code == 404
    assert (await client.get(f"/api/propuestas/{pid}")).status_code == 404
    async with SessionLocal() as s:
        assert (await s.get(Propuesta, pid)).estado == EstadoPropuesta.pendiente


async def test_historical_never_blocks_live_competencia(institucion, monkeypatch):
    from app.agents import llm
    from app.agents.competencia import agent as competencia

    _, demanda, dire, *_ = await _escenario(institucion, competente=False)
    async with SessionLocal() as s:
        s.add(Propuesta(agente="competencia", objeto_tipo="competencia_demanda",
                        objeto_id=demanda.id, contenido={}, historica=True))  # fmt: skip
        await s.commit()

    async def fake(sistema, usuario, esquema, *, contexto=None):
        datos = {"cargo_id": str(dire.id), "justificacion": "x", "confianza": 0.9}
        return llm.Resultado(esquema.model_validate(datos, context=contexto), 1, 10)

    monkeypatch.setattr(llm, "completar_json", fake)
    async with SessionLocal() as s:
        p = await competencia.proponer_competencia(s, demanda.id)
    assert p is not None and not p.historica


# Historical proposals never change what the live agents and screens do.


async def _historica(**campos) -> Propuesta:
    async with SessionLocal() as s:
        p = Propuesta(contenido={}, historica=True, **campos)
        s.add(p)
        await s.commit()
        return p


async def test_historical_not_a_detector_duplicate_nor_retired():
    from app.agents.detector.agent import _duplicada, _retirar_previas

    fila_id = uuid.uuid4()
    p = await _historica(agente="detector", objeto_tipo="caso_codice", objeto_id=fila_id)
    async with SessionLocal() as s:
        p = await s.get(Propuesta, p.id)
        p.contenido = {"fuente": "codice2", "nur": "NH1"}
        await s.commit()
        assert not await _duplicada(s, "codice2", "NH1")
        await _retirar_previas(s, fila_id)
        await s.commit()
        assert await s.get(Propuesta, p.id) is not None


async def test_historical_not_an_enrichment_candidate():
    from app.agents.detector.enriquecer import _candidatas

    vivo, viejo = await _docs(_doc(1, _nur(), "Pliego"), _doc(2, _nur(), "Pliego"))
    async with SessionLocal() as s:
        for fila_id, historica in ((vivo, False), (viejo, True)):
            s.add(Propuesta(agente="detector", objeto_tipo="caso_codice", objeto_id=fila_id,
                            contenido={"fuente": "codice2"}, historica=historica))  # fmt: skip
        await s.commit()
        candidatas = await _candidatas(s)
    ids = {pid for pid, _ in candidatas}
    async with SessionLocal() as s:
        por_fila = {
            p.objeto_id: p.id
            for p in await s.scalars(
                select(Propuesta).where(Propuesta.objeto_id.in_([vivo, viejo]))
            )
        }
    assert por_fila[vivo] in ids and por_fila[viejo] not in ids


async def test_historical_never_blocks_live_classifier(duena):  # noqa: F811
    from app.agents import llm
    from app.agents.classifier import casos
    from tests.test_riesgo_caso import _caso

    async def completar(sistema, usuario, esquema, *, contexto=None):
        return llm.Resultado(None, 2, 0, "no validó")

    barrido, escalado = await _caso(duena), await _caso(duena)
    for c in (barrido, escalado):
        await _historica(agente="classifier", objeto_tipo=casos.OBJETO, objeto_id=c.id)
    async with SessionLocal() as s:
        assert await casos.reclasificar(s, [escalado.id], completar) == 1
        await casos._run(s, completar)
        vivas = set(
            await s.scalars(
                select(Propuesta.objeto_id).where(
                    Propuesta.objeto_tipo == casos.OBJETO, Propuesta.historica.is_(False)
                )
            )
        )
    assert {barrido.id, escalado.id} <= vivas


async def test_historical_riesgo_not_replaced_nor_counted_as_recent(institucion, monkeypatch):
    from app.agents import llm
    from app.agents.riesgo import agent, tasks
    from app.core.config import settings
    from tests.test_agente_riesgo import AHORA, _salida
    from tests.test_agente_riesgo import _caso as _caso_riesgo

    caso = await _caso_riesgo(institucion)
    vieja = await _historica(agente="riesgo", objeto_tipo="riesgo_caso", objeto_id=caso.id)
    monkeypatch.setattr(settings, "riesgo_diario_max", 100_000)
    encolados: list[str] = []
    monkeypatch.setattr(tasks.evaluar, "delay", encolados.append)
    async with SessionLocal() as s:
        await tasks.encolar_vencidos(s)
    assert str(caso.id) in encolados  # a historical evaluation is not a recent one

    async def fake(sistema, usuario, esquema, *, contexto=None):
        return llm.Resultado(esquema.model_validate(_salida()), 1, 10)

    monkeypatch.setattr(llm, "completar_json", fake)
    async with SessionLocal() as s:
        await agent.evaluar_riesgo(s, caso.id, AHORA)
        assert (await s.get(Propuesta, vieja.id)).estado == EstadoPropuesta.pendiente


async def test_case_page_ignores_historical_riesgo(institucion, make_user):
    from sqlalchemy import update

    from tests.test_ficha_riesgo import _bloque
    from tests.test_riesgo_caso import _caso, _contenido, _proponer

    caso = await _caso(institucion)
    antes = _contenido("medio", 0.37)
    antes["puntos"].update(medida_presion=1, violencia=1)
    vieja = await _proponer(caso, "medio", 0.37)
    async with SessionLocal() as s:
        await s.execute(
            update(Propuesta)
            .where(Propuesta.id == vieja.id)
            .values(contenido=antes, historica=True)
        )
        await s.commit()
    actual = await _proponer(caso, "alto", 0.62)
    b = await _bloque(caso.id, await make_user())
    assert b["subidas"] == []  # no earlier live evaluation to compare with
    assert b["inicio_agente"] == actual.created_at.astimezone(LA_PAZ).isoformat()


# Fix round 2: lock, additive and resumable spend, headroom.


def _uno_por_dolar(monkeypatch):
    """Every request estimated at $1, so the cap arithmetic is readable."""
    monkeypatch.setattr(ph, "estimar", lambda pedidos: float(len(pedidos)))


async def _pliegos_con_caso(institucion, n=1):
    """n pliego documents, each tied to a case with one demand and a dirección."""
    from app.models import Entidad
    from app.models.base import Alcance, Origen

    casos = []
    for i in range(n):
        if i:  # one escalation ladder (por_defecto vice) per institution
            async with SessionLocal() as s:
                institucion = Entidad(nombre=f"Inst {uuid.uuid4().hex[:6]}",
                                      nivel=Alcance.nacional, origen=Origen.manual)  # fmt: skip
                s.add(institucion)
                await s.commit()
        caso, *_ = await _escenario(institucion, competente=False)
        nur = f"NP{uuid.uuid4().hex[:6]}"
        await _docs(_doc(100 + i, nur, "Pliego petitorio", fecha=FECHA))
        async with SessionLocal() as s:
            s.add(CasoHdr(caso_id=caso.id, fuente="codice2", nur=nur, origen="manual"))
            await s.commit()
        casos.append(caso)
    return casos


def _todo_valido(r):
    """A valid answer for each agent (competencia picks fuera_de_competencia: no cargo id)."""
    salidas = {
        "det": PLIEGO,
        "cls": {"sector": None, "tipo_origen": "pliego", "fase": None, "alcance": "municipal",
                "confianza": 0.9, "justificacion": "Pliego."},
        "cmp": {"fuera_de_competencia": True, "justificacion": "No es suyo.", "confianza": 0.9},
        "rsg": {"factores": {f: {"puntos": None, "razon": "sin dato"} for f in FACTORES},
                "medida_estatal": False, "confianza": 0.9},
    }  # fmt: skip
    return json.dumps(salidas[r["custom_id"][:3]]), 100, 50


async def test_second_run_exits_while_first_holds_lock(capsys):
    from sqlalchemy import text

    from app.core.db import engine

    await _docs(_doc(1, _nur(), "Pliego petitorio", fecha=FECHA))
    cliente = Cliente(_todo_valido)
    async with engine.connect() as primera:
        assert await primera.scalar(text("SELECT pg_try_advisory_lock(:k)"), {"k": ph.LOCK_KEY})
        try:
            await _correr(cliente, tope=40)
        finally:
            await primera.scalar(text("SELECT pg_advisory_unlock(:k)"), {"k": ph.LOCK_KEY})
    assert cliente.lotes == [] and await _gasto() is None
    assert "Otra corrida" in capsys.readouterr().out


async def test_crash_after_create_keeps_reservation(monkeypatch):
    _uno_por_dolar(monkeypatch)
    await _docs(_doc(1, _nur(), "Pliego petitorio", fecha=FECHA))
    cliente = Cliente(_todo_valido, falla_retrieve=RuntimeError("se cortó"))
    with pytest.raises(RuntimeError):
        await _correr(cliente, tope=40)
    assert await _gasto() == pytest.approx(1.0)  # the reservation stays: the batch may bill
    async with SessionLocal() as s:
        lotes = json.loads(await s.scalar(
            select(Configuracion.valor).where(Configuracion.clave == ph.CLAVE_LOTES)
        ))  # fmt: skip
    assert lotes == [{"tramo": 1, "nombre": "detector", "id": "lote1", "estimado": 1.0,
                      "estado": "pendiente"}]  # fmt: skip


async def test_create_failure_releases_reservation(monkeypatch):
    _uno_por_dolar(monkeypatch)
    await _docs(_doc(1, _nur(), "Pliego petitorio", fecha=FECHA))
    with pytest.raises(RuntimeError):
        await _correr(Cliente(_todo_valido, falla_create=RuntimeError("400")), tope=40)
    assert await _gasto() == pytest.approx(0.0)  # nothing was submitted


async def test_resumes_persisted_batch_without_resubmitting(capsys):
    [doc] = await _docs(_doc(1, _nur(), "Pliego petitorio", fecha=FECHA))
    lote = {"tramo": 1, "nombre": "detector", "id": "lote1", "estimado": 2.0,
            "estado": "pendiente"}  # fmt: skip
    async with SessionLocal() as s:
        s.add_all([
            Configuracion(clave=ph.CLAVE_GASTO, valor="2.0"),  # the crashed run's reservation
            Configuracion(clave=ph.CLAVE_LOTES, valor=json.dumps([lote])),
        ])  # fmt: skip
        await s.commit()
    cliente = Cliente(_todo_valido)
    cliente.lotes = [[{"custom_id": f"det-{doc.hex}", "params": {}}]]  # submitted earlier
    await _correr(cliente, tope=40)
    assert cliente.creados == 0  # collected, never sent again
    assert await _gasto() == pytest.approx(100 / 1e6 + 50 * 5 / 1e6)  # actual replaces estimate
    [p] = await _historicas()
    assert p.objeto_id == doc
    async with SessionLocal() as s:
        valor = await s.scalar(
            select(Configuracion.valor).where(Configuracion.clave == ph.CLAVE_LOTES)
        )
    assert json.loads(valor)[0]["estado"] == "terminado"


async def test_second_batch_refused_on_actual_plus_estimate(institucion, monkeypatch, capsys):
    _uno_por_dolar(monkeypatch)
    await _pliegos_con_caso(institucion)
    cliente = Cliente(_todo_valido)
    # detector: $1 fits $1.5; cases: 2 requests, $1.5 - actual - $1 margin leaves room for none
    await _correr(cliente, tope=1.5)
    assert len(cliente.lotes) == 1
    assert "casos se omite" in capsys.readouterr().out


async def test_batch_shrinks_to_fit_headroom(institucion, monkeypatch):
    _uno_por_dolar(monkeypatch)
    await _pliegos_con_caso(institucion, n=2)
    cliente = Cliente(_todo_valido)
    await _correr(cliente, tope=4.0)  # cases: $4 does not fit 4.0 - actual; cut to < $3 - margin
    assert [len(lote) for lote in cliente.lotes] == [2, 2]
    assert await _gasto() <= 4.0


def test_ajustar_keeps_one_dollar_margin(monkeypatch):
    _uno_por_dolar(monkeypatch)
    pedidos = list(range(5))
    assert ph.ajustar(pedidos, 5.0) == pedidos  # fits whole: no margin needed
    assert ph.ajustar(pedidos, 4.5) == [0, 1, 2]  # shrunk to 4.5 - 1
    assert ph.ajustar(pedidos, 0.9) == []


async def test_errored_and_canceled_not_costed_and_counted(capsys):
    ok, err, can = await _docs(
        *(_doc(i, _nur(), "Pliego petitorio", fecha=FECHA) for i in (1, 2, 3))
    )
    tipos = {f"det-{err.hex}": "errored", f"det-{can.hex}": "canceled"}
    cliente = Cliente(lambda r: tipos.get(r["custom_id"]) or (json.dumps(PLIEGO), 1_000, 0))
    await _correr(cliente, tope=40)
    assert await _gasto() == pytest.approx(0.001)
    assert [p.objeto_id for p in await _historicas()] == [ok]
    out = capsys.readouterr().out
    assert "errored=1" in out and "canceled=1" in out


async def test_simular_applies_cap(capsys):
    await _docs(_doc(1, _nur(), "Pliego petitorio", fecha=FECHA))
    async with SessionLocal() as s:
        s.add(Configuracion(clave=ph.CLAVE_GASTO, valor="39.999"))
        await s.commit()
    await _correr(Cliente(), tope=40, simular=True)
    assert "detector se omite" in capsys.readouterr().out


async def test_similar_cases_failure_does_not_break_pass(institucion, monkeypatch):
    from app.agents.riesgo import agent as riesgo_agent

    primero, segundo = await _pliegos_con_caso(institucion, n=2)
    from sqlalchemy import text

    original = riesgo_agent.buscar_parecidos
    llamadas = []

    async def buscar(session, caso):
        llamadas.append(caso.id)
        if len(llamadas) == 2:  # after the first case's requests exist
            await session.execute(text("SELECT 1/0"))  # a database error: the session rolls back
        return await original(session, caso)

    monkeypatch.setattr(riesgo_agent, "buscar_parecidos", buscar)
    await _correr(Cliente(_todo_valido), tope=40)
    tipos = sorted(p.objeto_tipo for p in await _historicas())
    assert tipos.count("competencia_demanda") == 2 and tipos.count("riesgo_caso") == 2


async def test_case_page_never_lists_historical_proposals(client, make_user, institucion):
    import hashlib

    from app.models import StagingSimatCaso
    from tests.test_riesgo_caso import _caso

    caso = await _caso(institucion)
    simat_id = int(uuid.uuid4().int % 10**8)
    async with SessionLocal() as s:
        (await s.get(Caso, caso.id)).simat_id = simat_id
        fila = StagingSimatCaso(archivo="simat:principal", id_fuente=f"h{simat_id}",
                                payload={"id": simat_id},
                                hash_registro=hashlib.sha256(b"x").hexdigest())  # fmt: skip
        s.add(fila)
        await s.flush()
        viva = Propuesta(agente="classifier", objeto_tipo="clasificacion_caso",
                         objeto_id=fila.id, contenido={})  # fmt: skip
        vieja = Propuesta(agente="classifier", objeto_tipo="clasificacion_caso",
                          objeto_id=fila.id, contenido={}, historica=True)  # fmt: skip
        s.add_all([viva, vieja])
        await s.commit()
    await login(client, (await make_user(Rol.analista)).email)
    ids = {p["id"] for p in (await client.get(f"/api/casos/{caso.id}")).json()["propuestas"]}
    assert str(viva.id) in ids and str(vieja.id) not in ids


def test_asociador_is_not_labelled_by_the_historical_pass():
    assert ("asociador", "asociacion_hdr") not in ph.ETIQUETABLES
    assert ("detector", "caso_codice") not in ph.ETIQUETABLES


async def _pliego_con_caso(institucion):
    caso, _, dire, *_ = await _escenario(institucion, competente=False)
    nur = _nur()
    await _docs(_doc(1, nur, "Pliego petitorio", fecha=FECHA))
    async with SessionLocal() as s:
        s.add(CasoHdr(caso_id=caso.id, fuente="codice2", nur=nur, origen="manual"))
        await s.commit()
    salidas = {
        "det": PLIEGO,
        "cmp": {"cargo_id": str(dire.id), "fuera_de_competencia": False,
                "justificacion": "Es suyo.", "confianza": 0.99},
        "rsg": {"factores": {f: {"puntos": None, "razon": "sin dato"} for f in FACTORES},
                "medida_estatal": False, "confianza": 0.99},
    }  # fmt: skip
    return Cliente(lambda r: (json.dumps(salidas[r["custom_id"][:3]]), 100, 50))


async def test_riesgo_off_sends_no_risk_request(institucion, monkeypatch):
    """RIESGO_ACTIVO=false holds for the historical pass too: the other agents still go."""
    monkeypatch.setattr(ph.settings, "riesgo_activo", False)
    cliente = await _pliego_con_caso(institucion)
    await _correr(cliente, tope=40)
    enviados = [r["custom_id"][:3] for lote in cliente.lotes for r in lote]
    assert "rsg" not in enviados and "cmp" in enviados


async def test_monthly_ai_budget_spent_sends_nothing(institucion, monkeypatch, capsys):
    async def agotado(_session):
        return False

    monkeypatch.setattr(ph.gasto_ia, "presupuesto_disponible", agotado)
    cliente = await _pliego_con_caso(institucion)
    await _correr(cliente, tope=40)
    assert cliente.lotes == [] and await _historicas() == []
    assert "presupuesto mensual de IA agotado" in capsys.readouterr().out
