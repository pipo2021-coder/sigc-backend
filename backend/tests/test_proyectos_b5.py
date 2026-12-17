"""Block 5 fixes of Proyectos: the partial PRISMA load, what counts as late, the sector filter,
cases under watch in the investment alerts and the levers tied to a point by the reading
(B5-04, 06, 08, 09, 10)."""

import uuid
from datetime import date

import pytest
from sqlalchemy import delete, func, select, update

from app.agents.normalizer import __main__ as normalizer
from app.core.config import settings
from app.core.db import SessionLocal
from app.integrations import prisma as conector
from app.models import Alerta, Caso, Proyecto, StagingPrismaProyecto
from app.models.alerta import TipoAlerta
from app.models.analisis import AnalisisProyectos
from app.models.auditoria import Auditoria
from app.models.base import Rol
from app.models.historial import Palanca
from app.services.mapa import _categoria
from app.services.panorama import recalcular_alertas, trabas
from app.workers import prisma_tasks
from tests.conftest import login
from tests.test_embeddings import FakeEmbedder
from tests.test_palancas_api import _palanca
from tests.test_panorama import HOY as HOY_PANORAMA
from tests.test_panorama import VENCIDO, _caso, _limpiar, _p, _proyecto, _zona  # noqa: F401
from tests.test_prisma_import import fila
from tests.test_proyectos_api import HOY, _crear, _ver


@pytest.fixture(autouse=True)
async def _sin_restos():
    """test_prisma_import counts every project: leave none of `_crear`'s behind either."""
    yield
    async with SessionLocal() as s:
        await s.execute(delete(Proyecto).where(Proyecto.prisma_id >= 9_000_000))
        await s.commit()


# --- B5-04: a partial load is told, and the administrator can accept it ---


async def _carga(**despues) -> uuid.UUID:
    async with SessionLocal() as s:
        a = Auditoria(accion="carga", objeto_tipo="proyecto", despues=despues)
        s.add(a)
        await s.commit()
        return a.id


async def test_carga_endpoint_tells_the_last_load_and_only_the_admin_accepts_it(
    client, make_user, monkeypatch
):
    encoladas = []
    monkeypatch.setattr(prisma_tasks.importar_prisma, "delay", lambda **kw: encoladas.append(kw))
    monkeypatch.setattr(settings, "prisma_db_host", "prisma.test")
    ids = [
        await _carga(
            leidos=50, vigentes=69, faltan=19, incompleta=True, ausentes=0,
            aviso="Carga incompleta: 50 de 69; no se marcó ningún ausente.",
        )
    ]  # fmt: skip
    try:
        await login(client, (await make_user(Rol.analista)).email)
        d = (await client.get("/api/proyectos/carga")).json()
        assert d["incompleta"] is True and d["aceptada"] is False
        assert (d["leidos"], d["vigentes"], d["faltan"]) == (50, 69, 19)
        assert (await client.post("/api/proyectos/carga/aceptar")).status_code == 403

        admin = await make_user(Rol.admin)
        await login(client, admin.email)
        assert (await client.post("/api/proyectos/carga/aceptar")).status_code == 202
        assert encoladas == [{"aceptar_desde": 50}]
        async with SessionLocal() as s:
            rastro = await s.scalar(
                select(Auditoria).where(
                    Auditoria.accion == "aceptar_carga", Auditoria.usuario_id == admin.id
                )
            )
            assert rastro.despues["leidos"] == 50  # rule 5: who accepted what
            ids.append(rastro.id)
        assert (await client.get("/api/proyectos/carga")).json()["aceptada"] is True
        assert (await client.post("/api/proyectos/carga/aceptar")).status_code == 409  # once

        ids.append(await _carga(leidos=50, vigentes=69, faltan=19, incompleta=False, ausentes=19))
        d = (await client.get("/api/proyectos/carga")).json()
        assert d["incompleta"] is False and d["aceptada"] is False
        assert (await client.post("/api/proyectos/carga/aceptar")).status_code == 409
        assert len(encoladas) == 1
    finally:
        async with SessionLocal() as s:
            await s.execute(delete(Auditoria).where(Auditoria.id.in_(ids)))
            await s.commit()


async def test_an_empty_load_cannot_be_accepted(client, make_user, monkeypatch):
    """Accepting «0 de 69» would mark every project absent: that is a failed read, not a purge."""
    encoladas = []
    monkeypatch.setattr(prisma_tasks.importar_prisma, "delay", lambda **kw: encoladas.append(kw))
    monkeypatch.setattr(settings, "prisma_db_host", "prisma.test")
    carga_id = await _carga(leidos=0, vigentes=69, faltan=69, incompleta=True, ausentes=0)
    try:
        await login(client, (await make_user(Rol.admin)).email)
        r = await client.post("/api/proyectos/carga/aceptar")
        assert r.status_code == 409 and "vacía" in r.json()["detail"] and encoladas == []
    finally:
        async with SessionLocal() as s:
            await s.execute(delete(Auditoria).where(Auditoria.id == carga_id))
            await s.commit()


async def test_accepted_reload_marks_the_missing_ones(monkeypatch):
    """The task end to end with a fake reader: never the real PRISMA."""
    ids = list(range(9_700_000, 9_700_010))

    async def leer_todo():
        return [fila(i) for i in ids]

    async def leer_poco():
        return [fila(i) for i in ids[:3]]

    async def ausentes():
        async with SessionLocal() as s:
            return set(
                await s.scalars(
                    select(Proyecto.prisma_id).where(
                        Proyecto.prisma_id.in_(ids),
                        Proyecto.flags_calidad["ausente_en_prisma"].as_boolean(),
                    )
                )
            )

    monkeypatch.setattr(normalizer, "build_embedder", lambda: FakeEmbedder())
    try:
        monkeypatch.setattr(conector, "leer_proyectos", leer_todo)
        await prisma_tasks._importar()
        monkeypatch.setattr(conector, "leer_proyectos", leer_poco)
        r = await prisma_tasks._importar()
        assert r["incompleta"] is True and await ausentes() == set()
        r = await prisma_tasks._importar(aceptar_desde=3)
        assert r["incompleta"] is False and await ausentes() == set(ids[3:])
    finally:
        async with SessionLocal() as s:
            await s.execute(
                delete(StagingPrismaProyecto).where(
                    StagingPrismaProyecto.id_fuente.in_([str(i) for i in ids])
                )
            )
            await s.execute(
                delete(Auditoria).where(
                    Auditoria.objeto_tipo == "proyecto", Auditoria.accion == "carga"
                )
            )
            await s.commit()


# --- B5-06: without a state it is bad data, not a late work (ruling 4) ---


async def test_no_state_is_not_late_and_provisional_reception_says_so(
    client, make_user, monkeypatch
):
    monkeypatch.setattr("app.api.proyectos.hoy_la_paz", lambda: HOY)
    tag = uuid.uuid4().hex[:8].upper()
    vencido = date(2026, 1, 1)
    obra = await _crear(nombre=f"A {tag}", fecha_conclusion=vencido, estado="ejecucion")
    sin = await _crear(
        nombre=f"B {tag}", fecha_conclusion=vencido, estado=None,
        flags_calidad={"sin_estado": True},
    )  # fmt: skip
    dos = await _crear(
        nombre=f"C {tag}", fecha_conclusion=vencido, estado=None,
        flags_calidad={"varios_estados": True},
    )  # fmt: skip
    prov = await _crear(nombre=f"D {tag}", fecha_conclusion=vencido, estado="recepcion_provisional")
    await _crear(nombre=f"E {tag}", fecha_conclusion=date(2027, 1, 1), estado=None)

    tarde = await _ver(client, make_user, q=tag, atrasado=True)
    assert {i["id"]: i["atraso"] for i in tarde["items"]} == {
        str(obra.id): "fuera_de_plazo",
        str(prov.id): "recepcion_provisional",
    }
    todos = await _ver(client, make_user, q=tag)
    assert todos["resumen"]["atrasados"] == 2 and todos["resumen"]["plazo_sin_estado"] == 2
    por_id = {i["id"]: i for i in todos["items"]}
    for p in (sin, dos):
        assert por_id[str(p.id)]["atrasado"] is False
        assert por_id[str(p.id)]["atraso"] == "sin_estado"
    detalle = (await client.get(f"/api/proyectos/{sin.id}")).json()
    assert detalle["atrasado"] is False and detalle["atraso"] == "sin_estado"
    assert len((await _ver(client, make_user, q=tag, atrasado=False))["items"]) == 3


def test_work_without_state_is_not_out_of_term():
    assert trabas(_p(estado=None, fecha_conclusion=VENCIDO), HOY_PANORAMA, 20) == []
    en_recepcion = _p(estado="recepcion_provisional", fecha_conclusion=VENCIDO)
    assert trabas(en_recepcion, HOY_PANORAMA, 20) == ["fuera_de_plazo"]


def test_work_without_state_is_no_longer_a_serious_stall_on_the_map():
    """Ruling 4 reaches the map and the room's TV: such a municipio shows `sin_dato`."""
    sin_estado = _p(estado=None, fecha_conclusion=VENCIDO)
    assert _categoria(None, trabas(sin_estado, HOY_PANORAMA, 20)) == "sin_dato"
    tarde = _p(estado="ejecucion", fecha_conclusion=VENCIDO)
    assert _categoria("ejecucion", trabas(tarde, HOY_PANORAMA, 20)) == "trabado_grave"


async def test_no_project_of_this_file_is_left_behind():
    async with SessionLocal() as s:  # runs after the tests above: the fixture cleaned them
        restos = await s.scalar(
            select(func.count()).select_from(Proyecto).where(Proyecto.prisma_id >= 9_000_000)
        )
    assert restos == 0


# --- B5-08: one option per sector, only of projects still in PRISMA (rule 4) ---


async def test_sector_filter_has_one_option_per_sector_and_only_of_present_projects(
    client, make_user
):
    tag = uuid.uuid4().hex[:8].upper()
    for sector in (f"Agropecuario {tag}", f"Agropecuario {tag}", f"AGROPECUARIO {tag} "):
        await _crear(nombre=f"P {tag}", sector=sector, estado="ejecucion")
    await _crear(
        nombre=f"X {tag}", sector=f"MINERIA {tag}", estado=f"E{tag}",
        flags_calidad={"ausente_en_prisma": True},
    )  # fmt: skip
    await login(client, (await make_user(Rol.analista)).email)
    f = (await client.get("/api/proyectos/filtros")).json()
    assert [s for s in f["sectores"] if tag in s] == [f"Agropecuario {tag}"]
    assert f"E{tag}" not in f["estados"]
    for escrito in (f"Agropecuario {tag}", f"agropecuario {tag.lower()}"):
        r = await client.get("/api/proyectos", params={"sector": escrito})
        assert r.json()["total"] == 3, escrito


async def test_palancas_sector_filter_ignores_spelling(client, institucion, make_user):
    z, _ = await _zona()
    caso = await _caso(institucion.id, z["A"])
    await _palanca(caso, await _proyecto(nombre="A", municipio_ine=z["B"], sector="RIEGO "))
    await _palanca(caso, await _proyecto(nombre="B", municipio_ine=z["B"], sector="Riego"))
    await login(client, (await make_user()).email)
    r = await client.get("/api/palancas", params={"sector": "Riego"})
    assert sorted(i["proyecto"]["nombre"] for i in r.json()["items"]) == ["A", "B"]


# --- B5-09: a case under watch gets no investment alert (ruling 6) ---


async def test_case_under_watch_loses_its_investment_alert_and_levers(institucion, make_user):
    await make_user(Rol.analista)
    z, _ = await _zona()
    caso = await _caso(institucion.id, z["A"])
    await _proyecto(municipio_ine=z["B"], estado="paralizado")

    async def estado_del_caso():
        async with SessionLocal() as s:
            await recalcular_alertas(s)
            alertas = await s.scalars(
                select(Alerta.id).where(
                    Alerta.objeto_id == caso.id, Alerta.tipo == TipoAlerta.inversion_trabada
                )
            )
            palancas = await s.scalars(
                select(Palanca.proyecto_id).where(Palanca.caso_id == caso.id)
            )
            return len(alertas.all()), len(palancas.all())

    assert await estado_del_caso() == (1, 1)
    async with SessionLocal() as s:
        await s.execute(update(Caso).where(Caso.id == caso.id).values(estado="vigilancia"))
        await s.commit()
    assert await estado_del_caso() == (0, 0)


# --- B5-10: «afines a un punto» is what the reading says, not the embeddings ---


async def test_solo_afines_follows_the_reading_of_the_case(client, institucion, make_user):
    z, _ = await _zona()
    caso = await _caso(institucion.id, z["A"], [("Pedimos riego", None), ("Y un puente", None)])
    a = await _proyecto(nombre="A", municipio_ine=z["B"], estado="paralizado")
    b = await _proyecto(nombre="B", municipio_ine=z["B"], estado="paralizado")
    await _palanca(caso, a, demanda_numero=1, similitud=0.7)  # the old embedding affinity
    await _palanca(caso, b)
    sug = {"proyecto_id": str(b.id), "papel": "negociacion", "porque": "Puente paralizado."}
    async with SessionLocal() as s:
        s.add(
            AnalisisProyectos(
                caso_id=caso.id,
                huella="h" * 64,
                lectura={"jugada": "Destrabar.", "puntos": [{"numero": 2, "proyectos": [sug]}]},
                foto={str(b.id): "paralizado|paralizado"},
            )
        )
        await s.commit()
    await login(client, (await make_user()).email)
    d = (await client.get("/api/palancas", params={"solo_afines": True})).json()
    assert [i["proyecto"]["nombre"] for i in d["items"]] == ["B"]
    assert d["resumen"]["afines"] == 1 and d["resumen"]["palancas"] == 1
    (item,) = d["items"]
    assert item["demanda_numero"] == 2 and item["papel"] == "negociacion"
    todas = (await client.get("/api/palancas")).json()
    assert todas["resumen"]["afines"] == 1
    por_nombre = {i["proyecto"]["nombre"]: i for i in todas["items"]}
    assert por_nombre["A"]["demanda_numero"] is None and por_nombre["A"]["papel"] is None


# --- B5-05: the municipio filter offers the municipios that have projects ---


async def test_filters_offer_the_municipios_of_present_projects(client, make_user):
    z, _ = await _zona()
    await _proyecto(nombre="Con obra", municipio_ine=z["A"])
    await _proyecto(
        nombre="Ya no está", municipio_ine=z["B"], flags_calidad={"ausente_en_prisma": True}
    )
    await login(client, (await make_user(Rol.analista)).email)
    municipios = (await client.get("/api/proyectos/filtros")).json()["municipios"]
    codigos = [m["codigo_ine"] for m in municipios]
    assert z["A"] in codigos and z["B"] not in codigos
    assert {"codigo_ine", "nombre", "departamento"} == municipios[0].keys()
    assert [m["nombre"] for m in municipios] == sorted(m["nombre"] for m in municipios)
