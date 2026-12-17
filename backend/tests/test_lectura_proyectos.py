"""Political reading of PRISMA projects: cache table and agent."""

import uuid
from datetime import date, timedelta
from decimal import Decimal

import pytest
from pydantic import ValidationError
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.agents import llm
from app.agents.lectura_proyectos import agent, tasks
from app.agents.lectura_proyectos.schema import Lectura
from app.core.config import Settings, settings
from app.core.dates import hoy_la_paz
from app.core.db import SessionLocal
from app.models import (
    Caso,
    Demanda,
    Entidad,
    Evento,
    MedidaPresion,
    Municipio,
    Proyecto,
    Seguimiento,
)
from app.models.analisis import AnalisisProyectos
from app.models.auditoria import Auditoria
from app.models.base import Alcance, Origen, Rol
from app.models.caso import TipoOrigen
from app.services import lectura_proyectos as lp
from tests.conftest import login
from tests.test_panorama import _caso, _limpiar, _proyecto, _zona  # noqa: F401
from tests.test_tablero import _nuevo_caso


async def test_analisis_proyectos_round_trip(institucion):
    async with SessionLocal() as s:
        caso = _nuevo_caso(institucion.id, TipoOrigen.pliego, "en_atencion")
        s.add(caso)
        await s.flush()
        s.add(
            AnalisisProyectos(
                caso_id=caso.id,
                huella="h" * 64,
                lectura={"jugada": None, "puntos": []},
                foto={"p1": "ejecucion|a,b"},
            )
        )
        await s.commit()
        caso_id = caso.id
    async with SessionLocal() as s:
        fila = await s.get(AnalisisProyectos, caso_id)
        assert fila.lectura == {"jugada": None, "puntos": []}
        assert fila.foto == {"p1": "ejecucion|a,b"}
        assert fila.version_prompt is None and fila.actualizado_at is not None
        await s.delete(await s.get(Caso, caso_id))
        await s.commit()
        assert (
            await s.execute(select(AnalisisProyectos).where(AnalisisProyectos.caso_id == caso_id))
        ).first() is None


async def _candidatos(caso):
    async with SessionLocal() as s:
        return await lp.candidatos(s, await s.get(Caso, caso.id))


async def test_candidates_dedupe_same_name_and_municipio(institucion):
    codigos, _ = await _zona()
    viejo = await _proyecto(
        nombre="Puente Dedupe", municipio_ine=codigos["A"], fecha_actualizacion_prisma=None
    )
    nuevo = await _proyecto(
        nombre=" puente dedupe ",
        municipio_ine=codigos["A"],
        fecha_actualizacion_prisma=date(2026, 10, 1),
    )
    caso = await _caso(institucion.id, codigos["A"])
    ids = {c["id"] for c in await _candidatos(caso)}
    assert str(nuevo.id) in ids and str(viejo.id) not in ids


async def test_candidates_case_municipio_first_and_capped(institucion):
    codigos, _ = await _zona()
    for i in range(30):
        await _proyecto(
            nombre=f"Propio {i:02}", municipio_ine=codigos["A"],
            estado="conclusion" if i < 10 else "ejecucion",
        )  # fmt: skip
        await _proyecto(nombre=f"Vecino {i:02}", municipio_ine=codigos["B"], estado="ejecucion")
    caso = await _caso(institucion.id, codigos["A"])
    r = await _candidatos(caso)
    assert len(r) == 40
    assert all(c["municipio_ine"] == codigos["A"] for c in r[:25])
    assert all(c["municipio_ine"] == codigos["B"] for c in r[25:])
    assert [c["estado"] for c in r[:25]] == ["ejecucion"] * 20 + ["conclusion"] * 5
    assert r[0]["distancia_km"] == 0.0 and r[25]["distancia_km"] > 0


async def test_candidates_empty_without_municipio(institucion):
    caso = await _caso(institucion.id, None)
    assert await _candidatos(caso) == []


async def test_huella_changes_with_points_measures_phase_and_suggested_state(institucion):
    codigos, _ = await _zona()
    sugerido = await _proyecto(nombre="Sugerido", municipio_ine=codigos["A"], estado="ejecucion")
    otro = await _proyecto(nombre="Otro", municipio_ine=codigos["A"], estado="ejecucion")
    caso = await _caso(institucion.id, codigos["A"], [("Pedimos un puente", None)])
    foto = {str(sugerido.id): "ejecucion|"}

    async def h():
        async with SessionLocal() as s:
            return await lp.huella(s, await s.get(Caso, caso.id), foto)

    async def cambia(accion):
        antes = await h()
        async with SessionLocal() as s:
            await accion(s)
            await s.commit()
        despues = await h()
        assert antes != despues
        return despues

    async with SessionLocal() as s:
        medida = (await s.scalars(select(MedidaPresion.codigo).limit(1))).one()

    async def punto(s):
        s.add(Demanda(caso_id=caso.id, numero=2, texto="Y un camino", origen=Origen.manual))

    async def con_medida(s):
        s.add(
            Seguimiento(
                caso_id=caso.id, fecha=date(2026, 10, 2), medida_presion_id=medida,
                origen=Origen.manual,
            )
        )  # fmt: skip

    async def con_evento(s):
        s.add(
            Evento(
                caso_id=caso.id, tipo_evento_id="bloqueo", estado="activo",
                institucion_id=institucion.id, origen=Origen.manual,
            )
        )  # fmt: skip

    async def fase(s):
        await s.execute(update(Caso).where(Caso.id == caso.id).values(fase="manifiesta"))

    async def estado_sugerido(s):
        await s.execute(
            update(Proyecto).where(Proyecto.id == sugerido.id).values(estado="paralizado")
        )

    async def municipio(s):
        await s.execute(update(Caso).where(Caso.id == caso.id).values(municipio_ine=codigos["B"]))

    for accion in (punto, con_medida, con_evento, fase, estado_sugerido, municipio):
        await cambia(accion)

    async def estado_otro(s):
        await s.execute(update(Proyecto).where(Proyecto.id == otro.id).values(estado="paralizado"))

    antes = await h()
    async with SessionLocal() as s:
        await estado_otro(s)
        await s.commit()
    assert await h() == antes
    assert lp.foto_de(
        [
            {"id": "a", "estado": "ejecucion", "trabas": ["x", "y"]},
            {"id": "b", "estado": None, "trabas": []},
        ],
        {"a"},
    ) == {"a": "ejecucion|x,y"}


# --- the agent (Task 3) ---


class _Redis:
    """In-memory stand-in for the debounce key: tests never need a real broker."""

    claves: dict = {}

    @classmethod
    def from_url(cls, _url):
        return cls()

    vencen: dict = {}

    async def set(self, clave, valor, nx=False, ex=None):
        if nx and clave in self.claves:
            return None
        self.claves[clave] = valor
        self.vencen[clave] = ex
        return True

    async def aclose(self):
        pass


class _Llamadas(list):
    countdown = None


@pytest.fixture
def cola(monkeypatch):
    llamadas = _Llamadas()
    # The sweep is global and capped per run: other files leave dozens of active cases, never
    # read, that would take every slot ahead of this test's own. The cap has its own test.
    monkeypatch.setattr(settings, "lectura_proyectos_max_por_corrida", 10**6)
    monkeypatch.setattr(_Redis, "claves", {})
    monkeypatch.setattr(agent, "Redis", _Redis)
    monkeypatch.setattr(
        tasks.leer,
        "apply_async",
        lambda args, countdown=None: (
            llamadas.append(tuple(args)),
            setattr(llamadas, "countdown", countdown),
        ),
    )
    return llamadas


def _llm(monkeypatch, salida, llamadas=None):
    async def completar(sistema, usuario, esquema, *, contexto=None, agente=None):
        if llamadas is not None:
            llamadas.append((usuario, contexto, agente))
        if salida is None:
            return llm.Resultado(None, 2, 10, "no valida")
        return llm.Resultado(esquema.model_validate(salida, context=contexto), 1, 100)

    monkeypatch.setattr(llm, "completar_json", completar)


async def _caso_con_proyectos(institucion, estado="acuerdo"):
    codigos, _ = await _zona()
    riego = await _proyecto(nombre="Riego Chunavi", municipio_ine=codigos["A"], estado="ejecucion")
    carpa = await _proyecto(nombre="Carpas solares", municipio_ine=codigos["A"], estado="ejecucion")
    caso = await _caso(
        institucion.id, codigos["A"], [("Pedimos riego", None), ("Pedimos un camino", None)]
    )
    if estado != "acuerdo":
        async with SessionLocal() as s:
            await s.execute(update(Caso).where(Caso.id == caso.id).values(estado=estado))
            await s.commit()
    return caso, riego, carpa


async def _leer(caso):
    async with SessionLocal() as s:
        return await agent.leer(s, caso.id)


async def test_reading_stores_only_points_with_projects(institucion, monkeypatch):
    caso, riego, carpa = await _caso_con_proyectos(institucion)
    llamadas = []
    _llm(
        monkeypatch,
        {
            "jugada": "Ofrecer la ampliación del riego Chunavi.",
            "puntos": [
                {
                    "numero": 1,
                    "proyectos": [
                        {"proyecto_id": str(riego.id), "papel": "ampliable", "porque": "A 0 km."}
                    ],
                },
                {"numero": 2, "proyectos": []},
            ],
        },
        llamadas,
    )
    fila = await _leer(caso)
    assert fila.lectura == {
        "jugada": "Ofrecer la ampliación del riego Chunavi.",
        "puntos": [
            {
                "numero": 1,
                "proyectos": [
                    {"proyecto_id": str(riego.id), "papel": "ampliable", "porque": "A 0 km."}
                ],
            }
        ],
    }
    assert fila.foto == {str(riego.id): "ejecucion|"}
    assert fila.version_prompt == agent.PROMPT_VERSION and len(fila.huella) == 64
    usuario, contexto, agente = llamadas[0]
    assert agente == "lectura_proyectos" and contexto["numeros"] == {1, 2}
    assert {str(riego.id), str(carpa.id)} <= contexto["ids"]
    assert "Pedimos riego" in usuario and "Carpas solares" in usuario and str(riego.id) in usuario


def test_unknown_project_or_point_is_invalid():
    ids = [str(uuid.uuid4()) for _ in range(4)]
    contexto = {"ids": set(ids), "numeros": {1, 2}}

    def sug(i):
        return {"proyecto_id": i, "papel": "negociacion", "porque": "Paralizado."}

    def valida(puntos, jugada="Acelerar la obra."):
        return Lectura.model_validate({"jugada": jugada, "puntos": puntos}, context=contexto)

    assert valida([{"numero": 1, "proyectos": [sug(ids[0])]}]).puntos[0].numero == 1
    for malo in (
        [{"numero": 1, "proyectos": [sug(str(uuid.uuid4()))]}],
        [{"numero": 3, "proyectos": [sug(ids[0])]}],
        [{"numero": 1, "proyectos": [sug(i) for i in ids]}],
        [{"numero": 1, "proyectos": []}, {"numero": 1, "proyectos": []}],
    ):
        with pytest.raises(ValidationError):
            valida(malo)
    assert valida([{"numero": 1, "proyectos": []}]).jugada is None


async def test_enqueue_waits_a_minute_for_the_burst(institucion, cola):
    caso, _, _ = await _caso_con_proyectos(institucion)
    async with SessionLocal() as s:
        assert await agent.encolar_si_cambio(s, await s.get(Caso, caso.id)) is True
    assert cola == [(str(caso.id),)]
    assert cola.countdown == 60  # a burst of changes collapses into one read


async def test_budget_exhausted_no_model_call_no_row(institucion, monkeypatch):
    llamadas = []
    _llm(monkeypatch, {"jugada": None, "puntos": []}, llamadas)

    async def agotado(session):
        return False

    monkeypatch.setattr(agent.gasto_ia, "presupuesto_disponible", agotado)
    caso, _, _ = await _caso_con_proyectos(institucion)
    assert await _leer(caso) is None and llamadas == []
    async with SessionLocal() as s:
        assert await s.get(AnalisisProyectos, caso.id) is None


async def test_municipio_without_geometry_has_no_candidates_and_no_model_call(
    institucion, monkeypatch
):
    llamadas = []
    _llm(monkeypatch, {"jugada": None, "puntos": []}, llamadas)
    ine = f"S{uuid.uuid4().hex[:5].upper()}"
    async with SessionLocal() as s:
        s.add(Municipio(codigo_ine=ine, nombre="Sin geometria", departamento="La Paz", geom=None))
        await s.commit()
    caso = None
    try:
        caso = await _caso(institucion.id, ine, [("Pedimos riego", None)])
        assert await _candidatos(caso) == []
        fila = await _leer(caso)
        assert fila.lectura is None and fila.foto == {} and llamadas == []
    finally:
        async with SessionLocal() as s:
            if caso is not None:
                await s.delete(await s.get(Caso, caso.id))
            await s.delete(await s.get(Municipio, ine))
            await s.commit()


async def test_no_candidates_no_model_call(institucion, monkeypatch):
    llamadas = []
    _llm(monkeypatch, {"jugada": None, "puntos": []}, llamadas)
    caso = await _caso(institucion.id, None, [("Pedimos riego", None)])
    fila = await _leer(caso)
    assert fila.lectura is None and fila.foto == {} and llamadas == []


async def test_closed_case_is_not_read(institucion, monkeypatch):
    llamadas = []
    _llm(monkeypatch, {"jugada": None, "puntos": []}, llamadas)
    caso, _, _ = await _caso_con_proyectos(institucion, estado="cerrado")
    assert await _leer(caso) is None and llamadas == []
    async with SessionLocal() as s:
        assert await s.get(AnalisisProyectos, caso.id) is None


async def test_sweep_enqueues_each_changed_case_once(institucion, cola):
    abierto = await _caso(institucion.id, None, [("Pedimos riego", None)])
    otro = await _caso(institucion.id, None, [("Pedimos un camino", None)])
    cerrado = await _caso(institucion.id, None, [("Pedimos una posta", None)])
    async with SessionLocal() as s:
        await s.execute(update(Caso).where(Caso.id == cerrado.id).values(estado="cerrado"))
        await s.commit()
    for _ in range(2):
        async with SessionLocal() as s:
            await agent.revisar(s)
    mios = [c for (c,) in cola if c in {str(abierto.id), str(otro.id), str(cerrado.id)}]
    assert sorted(mios) == sorted([str(abierto.id), str(otro.id)])


async def test_sweep_skips_a_failing_case(institucion, cola, monkeypatch):
    malo = await _caso(institucion.id, None, [("Pedimos riego", None)])
    bueno = await _caso(institucion.id, None, [("Pedimos un camino", None)])
    original = lp.huella

    async def huella(session, caso, foto):
        if caso.id == malo.id:
            raise RuntimeError("boom")
        return await original(session, caso, foto)

    monkeypatch.setattr(lp, "huella", huella)
    async with SessionLocal() as s:
        await agent.revisar(s)
    mios = [c for (c,) in cola if c in {str(malo.id), str(bueno.id)}]
    assert mios == [str(bueno.id)]


def _sugiere(riego):
    return {
        "jugada": "Ampliar el riego.",
        "puntos": [
            {
                "numero": 1,
                "proyectos": [
                    {"proyecto_id": str(riego.id), "papel": "ampliable", "porque": "Cerca."}
                ],
            }
        ],
    }


async def test_reading_with_projects_is_stable_until_change(institucion, monkeypatch, cola):
    caso, riego, _ = await _caso_con_proyectos(institucion)
    _llm(monkeypatch, _sugiere(riego))
    await _leer(caso)
    async with SessionLocal() as s:
        assert await agent.encolar_si_cambio(s, await s.get(Caso, caso.id)) is False
    assert cola == []


async def test_change_during_the_call_is_read_again(institucion, monkeypatch, cola):
    caso, riego, _ = await _caso_con_proyectos(institucion)

    async def completar(sistema, usuario, esquema, *, contexto=None, agente=None):
        async with SessionLocal() as s:  # an analyst adds a point while the model thinks
            s.add(Demanda(caso_id=caso.id, numero=3, texto="Y una posta", origen=Origen.manual))
            await s.commit()
        return llm.Resultado(esquema.model_validate(_sugiere(riego), context=contexto), 1, 100)

    monkeypatch.setattr(llm, "completar_json", completar)
    await _leer(caso)
    async with SessionLocal() as s:
        assert await agent.encolar_si_cambio(s, await s.get(Caso, caso.id)) is True


# --- the endpoint (Task 4) ---


async def _guardar(caso, riego, otro_id=None):
    sug = [{"proyecto_id": str(riego.id), "papel": "ampliable", "porque": "Cerca."}]
    if otro_id:
        sug.append({"proyecto_id": otro_id, "papel": "ya_responde", "porque": "Fantasma."})
    async with SessionLocal() as s:
        async with s.begin():
            h = await lp.huella(s, await s.get(Caso, caso.id), {str(riego.id): "ejecucion|"})
            s.add(
                AnalisisProyectos(
                    caso_id=caso.id,
                    huella=h,
                    lectura={
                        "jugada": "Ampliar el riego.",
                        "puntos": [{"numero": 1, "proyectos": sug}]
                        + ([{"numero": 2, "proyectos": sug[-1:]}] if otro_id else []),
                    },
                    foto={str(riego.id): "ejecucion|"},
                    version_prompt="prompt_v1",
                )
            )


async def _get(client, make_user, caso):
    await login(client, (await make_user(Rol.analista)).email)
    return await client.get(f"/api/casos/{caso.id}/lectura-proyectos")


async def test_endpoint_serves_the_stored_reading_with_live_project_data(
    institucion, client, make_user, cola
):
    caso, riego, _ = await _caso_con_proyectos(institucion)
    async with SessionLocal() as s:
        await s.execute(update(Proyecto).where(Proyecto.id == riego.id).values(avance_fisico=40))
        await s.commit()
    await _guardar(caso, riego)
    r = await _get(client, make_user, caso)
    d = r.json()
    assert r.status_code == 200 and d["estado"] == "listo" and d["jugada"] == "Ampliar el riego."
    assert cola == []
    (punto,) = d["puntos"]
    assert punto["numero"] == 1 and punto["texto"] == "Pedimos riego" and punto["entidad"] is None
    (p,) = punto["proyectos"]
    assert p["id"] == str(riego.id) and p["nombre"] == "Riego Chunavi"
    assert p["avance_fisico"] == 40 and p["distancia_km"] == 0
    assert p["papel"] == "ampliable" and p["porque"] == "Cerca." and p["trabas"] == []
    assert {"municipio", "estado", "sector", "avance_financiero", "inversion_total"} <= p.keys()


async def test_endpoint_is_scoped_by_institution(institucion, client, make_user):
    caso, riego, _ = await _caso_con_proyectos(institucion)
    await _guardar(caso, riego)
    async with SessionLocal() as s:
        otra = Entidad(nombre=f"Otra {uuid.uuid4().hex[:6]}", nivel=Alcance.nacional,
                       origen=Origen.manual)  # fmt: skip
        s.add(otra)
        await s.commit()
    await login(client, (await make_user(Rol.analista, institucion_id=otra.id)).email)
    assert (await client.get(f"/api/casos/{caso.id}/lectura-proyectos")).status_code == 404


async def test_endpoint_drops_projects_gone_from_prisma(institucion, client, make_user, cola):
    caso, riego, carpa = await _caso_con_proyectos(institucion)
    async with SessionLocal() as s:
        await s.execute(
            update(Proyecto)
            .where(Proyecto.id == carpa.id)
            .values(flags_calidad={"ausente_en_prisma": True})
        )
        await s.commit()
    await _guardar(caso, riego, otro_id=str(carpa.id))
    d = (await _get(client, make_user, caso)).json()
    assert [p["numero"] for p in d["puntos"]] == [1]
    assert [x["id"] for x in d["puntos"][0]["proyectos"]] == [str(riego.id)]


async def test_endpoint_pending_enqueues_once(institucion, client, make_user, cola):
    caso, _, _ = await _caso_con_proyectos(institucion)
    await login(client, (await make_user(Rol.analista)).email)
    url = f"/api/casos/{caso.id}/lectura-proyectos"
    d = (await client.get(url)).json()
    assert d == {"estado": "pendiente", "jugada": None, "puntos": []}
    await client.get(url)
    assert cola == [(str(caso.id),)]


async def test_endpoint_stale_reading_stays_shown_while_updating(
    institucion, client, make_user, cola
):
    caso, riego, _ = await _caso_con_proyectos(institucion)
    await _guardar(caso, riego)
    async with SessionLocal() as s:
        s.add(Demanda(caso_id=caso.id, numero=3, texto="Una posta", origen=Origen.manual))
        await s.commit()
    _Redis.claves[f"lectura_proyectos:{caso.id}"] = 1  # debounced: enqueue returns False
    d = (await _get(client, make_user, caso)).json()
    # the last good reading stays on screen while the new one is made
    assert d["estado"] == "listo" and d["puntos"] and d["actualizando"] and cola == []


async def test_endpoint_closed_case_is_listo_without_enqueue(institucion, client, make_user, cola):
    caso, _, _ = await _caso_con_proyectos(institucion, estado="cerrado")
    d = (await _get(client, make_user, caso)).json()
    assert d == {"estado": "listo", "jugada": None, "puntos": [], "actualizado_at": None}
    assert cola == []


async def test_endpoint_serves_a_suggested_project_outside_the_candidate_cap(
    institucion, client, make_user, cola, monkeypatch
):
    caso, riego, _ = await _caso_con_proyectos(institucion)
    await _guardar(caso, riego)
    monkeypatch.setattr(lp, "MAX_CANDIDATOS", 0)
    d = (await _get(client, make_user, caso)).json()
    assert [x["id"] for x in d["puntos"][0]["proyectos"]] == [str(riego.id)]


# --- block 5 fixes: retries, lock per case, cases under watch, attended points, the wider
# huella, 0 % advance and the switch (B5-01, 02, 03, 09, 11, 12, 13) ---


async def _encolar(caso) -> bool:
    _Redis.claves.clear()  # the 10-minute lock has expired by the next hourly sweep
    async with SessionLocal() as s:
        return await agent.encolar_si_cambio(s, await s.get(Caso, caso.id))


async def _estado(caso, estado):
    async with SessionLocal() as s:
        await s.execute(update(Caso).where(Caso.id == caso.id).values(estado=estado))
        await s.commit()


# --- B5-01: a failed reading is retried by itself, never forever, never without a trace ---


async def test_failed_reading_is_retried_on_the_next_sweeps_and_gives_up_after_three(
    institucion, monkeypatch, cola
):
    caso, _, _ = await _caso_con_proyectos(institucion)
    _llm(monkeypatch, None)
    for intento in (1, 2):
        fila = await _leer(caso)
        assert fila.lectura == {"fallida": True, "intentos": intento} and fila.foto == {}
        assert await _encolar(caso) is True
    fila = await _leer(caso)
    assert fila.lectura == {"fallida": True, "intentos": 3}
    assert await _encolar(caso) is False  # gives up until the case or its zone change
    async with SessionLocal() as s:
        s.add(Demanda(caso_id=caso.id, numero=3, texto="Y una posta", origen=Origen.manual))
        await s.commit()
    assert await _encolar(caso) is True
    assert (await _leer(caso)).lectura == {"fallida": True, "intentos": 4}
    assert await _encolar(caso) is False  # one try per change once it gave up


async def test_provider_error_counts_as_a_failed_reading_and_a_good_one_clears_it(
    institucion, monkeypatch, cola
):
    caso, riego, _ = await _caso_con_proyectos(institucion)

    async def caido(*a, **k):
        raise RuntimeError("proveedor caído")

    monkeypatch.setattr(llm, "completar_json", caido)
    assert (await _leer(caso)).lectura == {"fallida": True, "intentos": 1}
    _llm(monkeypatch, _sugiere(riego))
    fila = await _leer(caso)
    assert fila.lectura["jugada"] == "Ampliar el riego." and "fallida" not in fila.lectura
    assert await _encolar(caso) is False


async def test_endpoint_says_the_reading_failed_once_it_gave_up(
    institucion, client, make_user, monkeypatch, cola
):
    caso, _, _ = await _caso_con_proyectos(institucion)
    _llm(monkeypatch, None)
    await _leer(caso)
    d = (await _get(client, make_user, caso)).json()  # retrying: said, not a silent blank
    assert d["estado"] == "fallida"
    assert d["fallo"] == {"intentos": 1, "situacion": "reintenta", "rechaza": False}
    await _leer(caso)
    await _leer(caso)
    d = (await client.get(f"/api/casos/{caso.id}/lectura-proyectos")).json()
    assert d["estado"] == "fallida" and d["puntos"] == []
    assert d["fallo"] == {"intentos": 3, "situacion": "agotado", "rechaza": False}


# --- B5-03: one lock per case; two readings landing together do not collide ---


async def test_two_changes_inside_the_window_enqueue_a_single_reading(institucion, cola):
    caso = await _caso(institucion.id, None, [("Pedimos riego", None)])
    async with SessionLocal() as s:
        assert await agent.encolar_si_cambio(s, await s.get(Caso, caso.id)) is True
        s.add(Demanda(caso_id=caso.id, numero=2, texto="Y un camino", origen=Origen.manual))
        await s.commit()
        assert await agent.encolar_si_cambio(s, await s.get(Caso, caso.id)) is False
    assert cola == [(str(caso.id),)]


async def test_a_reading_that_lands_at_the_same_time_does_not_break_the_save(
    institucion, monkeypatch
):
    caso, riego, _ = await _caso_con_proyectos(institucion)
    _llm(monkeypatch, _sugiere(riego))
    original = AsyncSession.get

    async def get(self, entidad, pk, **kw):
        fila = await original(self, entidad, pk, **kw)
        if entidad is AnalisisProyectos and fila is None:
            async with SessionLocal() as otra:  # the other reading commits right here
                otra.add(AnalisisProyectos(caso_id=pk, huella="x" * 64, lectura=None, foto={}))
                await otra.commit()
        return fila

    monkeypatch.setattr(AsyncSession, "get", get)
    fila = await _leer(caso)
    assert fila.lectura["jugada"] == "Ampliar el riego." and len(fila.huella) == 64
    assert fila.huella != "x" * 64


# --- B5-09: a case under watch is not read (ruling 6) ---


async def test_case_under_watch_is_not_read_nor_swept(institucion, monkeypatch, cola):
    llamadas = []
    _llm(monkeypatch, {"jugada": None, "puntos": []}, llamadas)
    caso, _, _ = await _caso_con_proyectos(institucion, estado="vigilancia")
    assert await _leer(caso) is None and llamadas == []
    async with SessionLocal() as s:
        await agent.revisar(s)
    assert (str(caso.id),) not in cola


async def test_endpoint_case_under_watch_serves_what_is_stored_without_enqueue(
    institucion, client, make_user, cola
):
    caso, riego, _ = await _caso_con_proyectos(institucion)
    await _guardar(caso, riego)
    async with SessionLocal() as s:  # the case changed after the reading, then went under watch
        s.add(Demanda(caso_id=caso.id, numero=3, texto="Una posta", origen=Origen.manual))
        await s.commit()
    await _estado(caso, "vigilancia")
    d = (await _get(client, make_user, caso)).json()
    assert d["estado"] == "listo" and d["jugada"] == "Ampliar el riego." and cola == []


# --- B5-02: an attended point is neither a live request nor overdue ---


async def _atender(caso, numero=1, estado="atendida"):
    async with SessionLocal() as s:
        await s.execute(
            update(Demanda)
            .where(Demanda.caso_id == caso.id, Demanda.numero == numero)
            .values(estado=estado)
        )
        await s.commit()


async def test_attended_point_is_not_sent_to_the_model(institucion, monkeypatch):
    caso, riego, _ = await _caso_con_proyectos(institucion)
    await _atender(caso, 1)
    llamadas = []
    _llm(monkeypatch, {"jugada": None, "puntos": [{"numero": 2, "proyectos": []}]}, llamadas)
    await _leer(caso)
    ((usuario, contexto, _),) = llamadas
    assert "Pedimos riego" not in usuario and "2. Pedimos un camino" in usuario
    assert contexto["numeros"] == {2}


async def test_case_with_every_point_attended_is_not_sent_to_the_model(institucion, monkeypatch):
    caso, _, _ = await _caso_con_proyectos(institucion)
    await _atender(caso, 1)
    await _atender(caso, 2, "cumplida")
    llamadas = []
    _llm(monkeypatch, {"jugada": None, "puntos": []}, llamadas)
    fila = await _leer(caso)
    assert llamadas == [] and fila.lectura is None


async def test_attending_a_point_asks_for_a_new_reading(institucion, cola):
    caso, riego, _ = await _caso_con_proyectos(institucion)
    await _guardar(caso, riego)
    assert await _encolar(caso) is False
    await _atender(caso, 1)
    assert await _encolar(caso) is True


async def test_endpoint_tells_whether_each_point_is_still_open(
    institucion, client, make_user, cola
):
    caso, riego, _ = await _caso_con_proyectos(institucion)
    await _guardar(caso, riego)
    await _atender(caso, 1)
    await _estado(caso, "vigilancia")  # served as stored: the point's state is read live
    (punto,) = (await _get(client, make_user, caso)).json()["puntos"]
    assert punto["estado"] == "atendida" and punto["abierto"] is False


# --- B5-11: the huella sees new works in the zone and the case's own text ---


async def _huella(caso, foto):
    async with SessionLocal() as s:
        return await lp.huella(s, await s.get(Caso, caso.id), foto)


async def test_huella_changes_with_a_new_work_in_the_zone_and_with_the_case_text(institucion):
    caso, riego, carpa = await _caso_con_proyectos(institucion)
    foto = {str(riego.id): "ejecucion|"}
    antes = await _huella(caso, foto)
    async with SessionLocal() as s:
        municipio = (await s.get(Caso, caso.id)).municipio_ine
    await _proyecto(nombre="Riego nuevo", municipio_ine=municipio, estado="licitacion")
    con_obra = await _huella(caso, foto)
    assert con_obra != antes
    async with SessionLocal() as s:
        await s.execute(
            update(Caso).where(Caso.id == caso.id).values(descripcion="Comunidad Chunavi Alto")
        )
        await s.commit()
    assert await _huella(caso, foto) != con_obra


async def test_reading_with_nothing_useful_is_read_again_when_any_work_of_the_zone_changes(
    institucion, monkeypatch, cola
):
    caso, _, carpa = await _caso_con_proyectos(institucion)
    _llm(monkeypatch, {"jugada": None, "puntos": []})
    await _leer(caso)
    assert await _encolar(caso) is False
    async with SessionLocal() as s:  # the next PRISMA load brings a stalled work
        await s.execute(update(Proyecto).where(Proyecto.id == carpa.id).values(estado="paralizado"))
        await s.commit()
    assert await _encolar(caso) is True


# --- B5-12: 0 % of advance is a datum, not "sin dato" ---


def test_zero_advance_reaches_the_model_as_zero():
    base = {
        "id": "p1", "nombre": "Canal", "municipio": "Sacaba", "distancia_km": 0,
        "comunidades": None,
        "sector": None, "estado": "paralizado", "inversion_total": 0, "fecha_conclusion": None,
        "trabas": [], "objeto": None,
    }  # fmt: skip
    cero = agent._proyecto({**base, "avance_fisico": Decimal("0"), "avance_financiero": None})
    assert "avance físico 0%" in cero and "financiero sin dato" in cero
    assert "inversión Bs sin dato" in cero  # amounts keep "sin dato" for zero (designer call 2)


# --- B5-13: the switch ---


async def test_switched_off_reads_nothing_and_enqueues_nothing(
    institucion, client, make_user, monkeypatch, cola
):
    monkeypatch.setattr(settings, "lectura_proyectos_activo", False)
    llamadas = []
    _llm(monkeypatch, {"jugada": None, "puntos": []}, llamadas)
    caso, riego, _ = await _caso_con_proyectos(institucion)
    assert await _leer(caso) is None and llamadas == []
    assert await _encolar(caso) is False
    async with SessionLocal() as s:
        assert await agent.revisar(s) == 0
        assert await s.get(AnalisisProyectos, caso.id) is None
    await login(client, (await make_user(Rol.analista)).email)
    d = (await client.get(f"/api/casos/{caso.id}/lectura-proyectos")).json()
    assert d["estado"] == "listo" and d["puntos"] == [] and cola == []


# --- independent review round of 12/11/2026 ---


async def _auditadas(caso) -> list[dict]:
    async with SessionLocal() as s:
        return list(
            await s.scalars(
                select(Auditoria.despues)
                .where(
                    Auditoria.objeto_tipo == "analisis_proyectos",
                    Auditoria.despues["caso_id"].astext == str(caso.id),
                )
                .order_by(Auditoria.fecha)
            )
        )


async def test_every_stored_reading_leaves_an_audit_row(institucion, monkeypatch):
    """Rule 5: the cache is an exception to rule 1, not to the audit trail."""
    caso, riego, _ = await _caso_con_proyectos(institucion)
    _llm(monkeypatch, _sugiere(riego))
    await _leer(caso)
    _llm(monkeypatch, {"jugada": None, "puntos": []})
    await _leer(caso)
    _llm(monkeypatch, None)
    await _leer(caso)
    filas = await _auditadas(caso)
    assert [d["resultado"] for d in filas] == ["con_sugerencias", "sin_sugerencias", "fallida"]
    assert filas[0]["puntos"] == 1 and filas[2]["intentos"] == 1
    sin_municipio = await _caso(institucion.id, None, [("Pedimos riego", None)])
    await _leer(sin_municipio)
    assert [d["resultado"] for d in await _auditadas(sin_municipio)] == ["sin_candidatos"]


async def test_a_failed_retry_keeps_the_previous_good_reading(
    institucion, client, make_user, monkeypatch, cola
):
    caso, riego, _ = await _caso_con_proyectos(institucion)
    _llm(monkeypatch, _sugiere(riego))
    buena = await _leer(caso)
    async with SessionLocal() as s:
        await s.execute(update(Caso).where(Caso.id == caso.id).values(descripcion="otro texto"))
        await s.commit()
    _llm(monkeypatch, None)
    fila = await _leer(caso)
    assert fila.foto == buena.foto and fila.lectura["puntos"] == buena.lectura["puntos"]
    assert fila.lectura["fallida"] is True and fila.lectura["intentos"] == 1
    assert fila.actualizado_at == buena.actualizado_at  # still the date of the good reading
    async with SessionLocal() as s:  # Palancas and the evaluador keep the roles
        assert await lp.sugeridos(s, caso.id) == {str(riego.id): "ampliable"}
    d = (await _get(client, make_user, caso)).json()
    assert d["estado"] == "listo" and d["jugada"] == "Ampliar el riego."
    assert d["desactualizada"] is True
    assert d["fallo"] == {"intentos": 1, "situacion": "reintenta", "rechaza": False}
    assert await _encolar(caso) is True

    await _leer(caso)
    await _leer(caso)  # the third failure in a row: gives up until a change
    assert await _encolar(caso) is False
    d = (await client.get(f"/api/casos/{caso.id}/lectura-proyectos")).json()
    assert d["estado"] == "listo"
    assert d["fallo"] == {"intentos": 3, "situacion": "agotado", "rechaza": False}

    _llm(monkeypatch, _sugiere(riego))
    assert "fallida" not in (await _leer(caso)).lectura
    d = (await client.get(f"/api/casos/{caso.id}/lectura-proyectos")).json()
    assert d["estado"] == "listo" and d["fallo"] is None and d["desactualizada"] is False


async def test_rate_limit_and_budget_cut_do_not_spend_a_try(
    institucion, client, make_user, monkeypatch, cola
):
    caso, _, _ = await _caso_con_proyectos(institucion)

    class Limite(Exception):
        status_code = 429

    async def saturado(*a, **k):
        raise Limite

    monkeypatch.setattr(llm, "completar_json", saturado)
    fila = await _leer(caso)
    assert fila.lectura == {"fallida": True, "intentos": 0, "limites": 1}
    assert await _encolar(caso) is True  # retried by a next sweep, for free
    d = (await _get(client, make_user, caso)).json()
    assert d["estado"] == "fallida"
    assert d["fallo"] == {"intentos": 0, "situacion": "reintenta", "rechaza": False}

    async def agotado(session):
        return False

    monkeypatch.setattr(agent.gasto_ia, "presupuesto_disponible", agotado)
    assert await _leer(caso) is None
    async with SessionLocal() as s:
        assert (await s.get(AnalisisProyectos, caso.id)).lectura["intentos"] == 0
    url = "/api/casos/{}/lectura-proyectos"
    assert (await client.get(url.format(caso.id))).json()["fallo"]["situacion"] == "sin_presupuesto"
    nuevo, _, _ = await _caso_con_proyectos(institucion)  # never read: waits for budget, visibly
    assert (await client.get(url.format(nuevo.id))).json()["estado"] == "en_espera"


async def test_failed_reading_says_why_it_will_not_be_retried(
    institucion, client, make_user, monkeypatch, cola
):
    caso, _, _ = await _caso_con_proyectos(institucion)
    _llm(monkeypatch, None)
    await _leer(caso)
    await login(client, (await make_user(Rol.analista)).email)

    async def situacion():
        d = (await client.get(f"/api/casos/{caso.id}/lectura-proyectos")).json()
        return d["fallo"]["situacion"]

    await _estado(caso, "vigilancia")
    assert await situacion() == "vigilancia"
    await _estado(caso, "cerrado")
    assert await situacion() == "cerrado"
    await _estado(caso, "acuerdo")
    monkeypatch.setattr(settings, "lectura_proyectos_activo", False)
    assert await situacion() == "apagada"


async def test_midnight_alone_asks_for_no_new_reading(institucion, monkeypatch, cola):
    """The huella is made of stored data: a work passing its end date is not a change."""
    caso, riego, carpa = await _caso_con_proyectos(institucion)
    manana = hoy_la_paz() + timedelta(days=1)
    async with SessionLocal() as s:
        await s.execute(
            update(Proyecto)
            .where(Proyecto.id.in_([riego.id, carpa.id]))
            .values(fecha_conclusion=manana)
        )
        await s.commit()
    llamadas = []
    for salida in ({"jugada": None, "puntos": []}, _sugiere(riego)):  # empty, then with works
        _llm(monkeypatch, salida, llamadas)
        await _leer(caso)
        with monkeypatch.context() as m:
            despues = manana + timedelta(days=3)
            m.setattr(lp, "hoy_la_paz", lambda d=despues: d)
            assert await _encolar(caso) is False
    assert len(llamadas) == 2
    async with SessionLocal() as s:  # a real change of the date in PRISMA still counts
        await s.execute(
            update(Proyecto)
            .where(Proyecto.id == riego.id)
            .values(fecha_conclusion=manana + timedelta(days=30))
        )
        await s.commit()
    assert await _encolar(caso) is True


async def test_sweep_enqueues_at_most_the_cap_per_run_and_staggers_them(institucion, monkeypatch):
    monkeypatch.setattr(settings, "lectura_proyectos_max_por_corrida", 2)
    monkeypatch.setattr(_Redis, "claves", {})
    monkeypatch.setattr(agent, "Redis", _Redis)
    encoladas = []
    monkeypatch.setattr(
        tasks.leer,
        "apply_async",
        lambda args, countdown=None: encoladas.append((args[0], countdown)),
    )
    for _ in range(4):
        await _caso(institucion.id, None, [("Pedimos riego", None)])
    for _ in range(2):  # what does not fit waits for the next run
        async with SessionLocal() as s:
            assert await agent.revisar(s) == 2
    assert len({c for c, _ in encoladas}) == 4
    assert [t for _, t in encoladas] == [60, 60 + agent.ESCALON_S] * 2
    # the lock outlives the staggered start, so a visit in between does not enqueue it twice
    assert _Redis.vencen[f"lectura_proyectos:{encoladas[1][0]}"] == 600 + agent.ESCALON_S


def test_sweep_cap_must_be_at_least_one():
    with pytest.raises(ValidationError):
        Settings(lectura_proyectos_max_por_corrida=0)


# --- second pass of the review: a provider that keeps rejecting, and the order of the queue ---


class _Limite(Exception):
    status_code = 429


async def _saturado(*a, **k):
    raise _Limite


async def test_a_provider_that_keeps_rejecting_is_not_retried_forever(
    institucion, client, make_user, monkeypatch, cola
):
    """An account without credit answers 429 for ever: «never for ever» holds for it too."""
    monkeypatch.setattr(agent, "MAX_LIMITES", 3)
    monkeypatch.setattr(llm, "completar_json", _saturado)
    caso, _, _ = await _caso_con_proyectos(institucion)
    for n in (1, 2):  # a passing rate limit: free retries
        assert (await _leer(caso)).lectura == {"fallida": True, "intentos": 0, "limites": n}
        assert await _encolar(caso) is True
    for intento in (1, 2, 3):  # from the third in a row on, each one is a failed try
        fila = await _leer(caso)
        assert (fila.lectura["intentos"], fila.lectura["limites"]) == (intento, 2 + intento)
    assert await _encolar(caso) is False  # gave up until the case or its zone change
    d = (await _get(client, make_user, caso)).json()
    assert d["fallo"] == {"intentos": 3, "situacion": "agotado", "rechaza": True}


async def test_a_plain_failure_starts_the_count_of_rejections_again(institucion, monkeypatch):
    caso, _, _ = await _caso_con_proyectos(institucion)
    monkeypatch.setattr(llm, "completar_json", _saturado)
    await _leer(caso)
    _llm(monkeypatch, None)
    assert (await _leer(caso)).lectura == {"fallida": True, "intentos": 1}


async def test_sweep_queues_failed_readings_after_the_other_changed_cases(institucion, monkeypatch):
    """A kept reading keeps its old date: without this it would take a slot of every run."""
    fallida, riego, _ = await _caso_con_proyectos(institucion)
    _llm(monkeypatch, _sugiere(riego))
    await _leer(fallida)
    monkeypatch.setattr(llm, "completar_json", _saturado)
    await _leer(fallida)  # rejected: the good reading stays, with its date
    cambiado, riego2, _ = await _caso_con_proyectos(institucion)
    _llm(monkeypatch, _sugiere(riego2))
    await _leer(cambiado)  # read later than the other one
    nunca = await _caso(institucion.id, None, [("Pedimos riego", None)])
    async with SessionLocal() as s:
        fila = [
            i for i in await agent.fila_de_espera(s) if i in (fallida.id, cambiado.id, nunca.id)
        ]
    assert fila == [nunca.id, cambiado.id, fallida.id]
