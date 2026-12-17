import uuid

from sqlalchemy import select

from app.agents.detector.agent import PROMPT_VERSION as DETECTOR_VERSION
from app.core.db import SessionLocal
from app.models import Auditoria, Entidad, Propuesta
from app.models.base import Alcance, Origen, Rol
from app.models.propuesta import EstadoPropuesta
from app.services import carga_simat
from tests.conftest import login
from tests.test_propuestas import _preparar, duena  # noqa: F401 (fixture)

URL = "/api/propuestas/lote/aprobar"


async def _set(id_, **campos):
    async with SessionLocal() as session:
        p = await session.get(Propuesta, id_)
        for k, v in campos.items():
            setattr(p, k, v)
        await session.commit()


async def _analista(client, make_user):
    analista = await make_user(Rol.analista)
    await login(client, analista.email)
    return analista


async def test_three_pending_proposals_are_approved(client, make_user, duena):  # noqa: F811
    ids = [(await _preparar(desplazamiento=40_000 + 100 * i))[0] for i in range(3)]
    analista = await _analista(client, make_user)
    r = await client.post(URL, json={"ids": [str(i) for i in ids]})
    assert r.status_code == 200
    assert r.json()["aprobadas"] == 3
    assert all(x["estado"] == "aprobada" for x in r.json()["resultados"])
    async with SessionLocal() as session:
        for i in ids:
            p = await session.get(Propuesta, i)
            assert p.estado == EstadoPropuesta.aprobada and p.revisor_id == analista.id
        assert await session.scalar(
            select(Auditoria.id).where(Auditoria.objeto_id == str(ids[0])).limit(1)
        )


async def test_errors_are_per_proposal(client, make_user, duena, monkeypatch):  # noqa: F811
    ok, ya, rr, falla = [(await _preparar(desplazamiento=41_000 + 100 * i))[0] for i in range(4)]
    reactivacion = (await _preparar(desplazamiento=41_500))[1]  # an organizacion: valid type
    await _set(ya, estado=EstadoPropuesta.aprobada)
    await _set(rr, estado=EstadoPropuesta.requiere_revision)
    await _set(reactivacion, objeto_tipo="reactivacion_caso")
    original = carga_simat.cargar_caso

    async def cargar(session, p, usuario, correccion):
        if p.id == falla:
            raise carga_simat.CargaError("falla de prueba")
        return await original(session, p, usuario, correccion)

    monkeypatch.setattr(carga_simat, "cargar_caso", cargar)
    await _analista(client, make_user)
    r = await client.post(URL, json={"ids": [str(i) for i in (ok, ya, rr, reactivacion, falla)]})
    por_id = {x["id"]: x for x in r.json()["resultados"]}
    assert por_id[str(ok)]["estado"] == "aprobada"
    assert por_id[str(ya)]["error"]["status"] == 409
    assert por_id[str(rr)]["error"] == {
        "status": 422,
        "detail": "Requiere revisión: ábrala y revísela una por una.",
    }
    assert por_id[str(reactivacion)]["error"] == {
        "status": 422,
        "detail": "Este tipo de propuesta no se aprueba por lote.",
    }
    assert "falla de prueba" in por_id[str(falla)]["error"]["detail"]
    assert r.json()["aprobadas"] == 1


async def test_other_institution_gets_404_per_id(client, make_user, duena):  # noqa: F811
    pid = (await _preparar(desplazamiento=42_000))[0]
    async with SessionLocal() as session:
        otra = Entidad(nombre="Otra de prueba", nivel=Alcance.departamental, origen=Origen.manual)
        session.add(otra)
        await session.commit()
    admin = await make_user(Rol.admin, institucion_id=otra.id)
    await login(client, admin.email)
    r = await client.post(URL, json={"ids": [str(pid)]})
    assert r.json()["resultados"][0]["error"]["status"] == 404


async def test_batch_size_is_validated(client, make_user, duena):  # noqa: F811
    await _analista(client, make_user)
    assert (await client.post(URL, json={"ids": []})).status_code == 422
    ids = [str(uuid.uuid4()) for _ in range(101)]
    assert (await client.post(URL, json={"ids": ids})).status_code == 422
    assert (await client.post(URL, json={"ids": [ids[0], ids[0]]})).status_code == 422


async def test_listing_filters(client, make_user, duena):  # noqa: F811
    clasif, _ = await _preparar(desplazamiento=43_000)
    await _analista(client, make_user)
    await _set(clasif, confianza=0.9)

    async def ids(**params):
        r = await client.get("/api/propuestas", params={"limit": 200, **params})
        return {i["id"] for i in r.json()["items"]}

    assert str(clasif) in await ids(confianza_min=0.8)
    assert str(clasif) not in await ids(confianza_min=0.95)
    assert str(clasif) in await ids(agente="classifier")
    assert str(clasif) not in await ids(agente="detector")
    async with SessionLocal() as session:
        d = Propuesta(
            agente="detector", version_prompt=DETECTOR_VERSION, objeto_tipo="caso_codice",
            contenido={}, confianza=0.5, objeto_id=(await session.get(Propuesta, clasif)).objeto_id,
        )  # fmt: skip
        session.add(d)
        await session.commit()
    por_caso = await ids(caso_id=str(d.objeto_id))
    assert por_caso == {str(clasif), str(d.id)}
    assert str(d.id) not in await ids(agente="detector", confianza_min=0.8)
    assert str(d.id) in await ids(agente="detector")


async def test_stale_loaded_row_does_not_reapply_a_reviewed_proposal(make_user, duena):  # noqa: F811
    from app.services import propuestas

    pid = (await _preparar(desplazamiento=44_000))[1]  # organizacion: re-applying would not fail
    analista = await make_user(Rol.analista)
    async with SessionLocal() as a, SessionLocal() as b:
        await a.get(Propuesta, pid)  # a holds a stale "pendiente" copy
        await propuestas.revisar(b, pid, analista, EstadoPropuesta.aprobada)
        try:
            await propuestas.revisar(a, pid, analista, EstadoPropuesta.aprobada)
        except propuestas.RevisionError as e:
            assert e.status_code == 409
        else:
            raise AssertionError("second approval was applied")


async def test_unexpected_error_is_reported_per_id(client, make_user, duena, monkeypatch):  # noqa: F811
    malo, bueno = [(await _preparar(desplazamiento=45_000 + 100 * i))[0] for i in range(2)]
    original = carga_simat.cargar_caso

    async def cargar(session, p, usuario, correccion):
        if p.id == malo:
            raise RuntimeError("boom")
        return await original(session, p, usuario, correccion)

    monkeypatch.setattr(carga_simat, "cargar_caso", cargar)
    await _analista(client, make_user)
    r = await client.post(URL, json={"ids": [str(malo), str(bueno)]})
    por_id = {x["id"]: x for x in r.json()["resultados"]}
    assert por_id[str(malo)]["error"]["status"] == 500
    assert por_id[str(bueno)]["estado"] == "aprobada"


async def test_listing_counts_pending_per_type(client, make_user, duena):  # noqa: F811
    clasif, _ = await _preparar(desplazamiento=45_000)
    await _analista(client, make_user)
    async with SessionLocal() as session:
        caso = (await session.get(Propuesta, clasif)).objeto_id

    async def por_tipo():
        # the counts ignore the chosen type, so the selector can say what waits in each one
        params = {"caso_id": str(caso), "tipo": "organizacion"}
        return (await client.get("/api/propuestas", params=params)).json()["por_tipo"]

    antes = await por_tipo()  # shared test DB: other tests may reuse this case
    async with SessionLocal() as session:
        nueva = dict(
            agente="detector", version_prompt=DETECTOR_VERSION, objeto_tipo="caso_codice",
            contenido={}, objeto_id=caso,
        )  # fmt: skip
        session.add_all([Propuesta(**nueva), Propuesta(**nueva, estado=EstadoPropuesta.aprobada)])
        await session.commit()
    despues = await por_tipo()
    assert antes["clasificacion_caso"] >= 1
    assert despues == {**antes, "caso_codice": antes.get("caso_codice", 0) + 1}


async def test_listing_only_what_waits_for_review(client, make_user, duena):  # noqa: F811
    pendiente, revisada = (
        (await _preparar(desplazamiento=46_000))[0],
        (await _preparar(desplazamiento=46_100))[0],
    )
    await _set(revisada, estado=EstadoPropuesta.aprobada)
    await _analista(client, make_user)
    r = await client.get("/api/propuestas", params={"limit": 200, "por_revisar": "true"})
    ids = {i["id"] for i in r.json()["items"]}
    assert str(pendiente) in ids and str(revisada) not in ids
