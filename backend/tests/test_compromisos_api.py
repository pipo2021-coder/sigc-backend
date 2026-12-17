import uuid
from datetime import UTC, datetime, timedelta

from sqlalchemy import select

from app.core.dates import hoy_la_paz
from app.core.db import SessionLocal
from app.models import Acuerdo, Caso, Compromiso, Demanda, Entidad
from app.models.base import Alcance, Origen, Rol
from app.models.caso import TipoOrigen
from app.models.demanda import EstadoCompromiso, EstadoDemanda
from tests.conftest import codigo_caso, login


async def test_commitments_list_by_situation_and_entity(client, institucion, make_user):
    hoy = hoy_la_paz()
    async with SessionLocal() as session:
        emagua = Entidad(nombre="EMAGUA prueba", nivel=Alcance.nacional, origen=Origen.manual)
        otra = Entidad(nombre="Otra institución", nivel=Alcance.nacional, origen=Origen.manual)
        session.add_all([emagua, otra])
        await session.flush()
        caso = Caso(
            id=uuid.uuid4(),
            codigo=codigo_caso(),
            tipo_origen=TipoOrigen.acuerdo,
            titulo="Caso compromisos",
            estado="acuerdo",
            alcance=Alcance.nacional,
            institucion_propietaria_id=institucion.id,
            origen=Origen.manual,
        )
        ajeno = Caso(
            id=uuid.uuid4(),
            codigo=codigo_caso(),
            tipo_origen=TipoOrigen.pliego,
            titulo="Caso ajeno",
            estado="en_atencion",
            alcance=Alcance.nacional,
            institucion_propietaria_id=otra.id,
            origen=Origen.manual,
        )
        acuerdo = Acuerdo(id=uuid.uuid4(), caso_id=caso.id, origen=Origen.manual)
        session.add_all([caso, ajeno, acuerdo])
        session.add_all(
            [
                Demanda(
                    caso_id=caso.id,
                    numero=1,
                    texto="Vencida",
                    plazo=hoy - timedelta(days=2),
                    entidad_responsable_id=emagua.id,
                    origen=Origen.manual,
                ),
                Demanda(
                    caso_id=caso.id,
                    numero=2,
                    texto="Atendida",
                    plazo=hoy - timedelta(days=9),
                    estado=EstadoDemanda.cumplida,
                    origen=Origen.manual,
                ),
                Compromiso(
                    acuerdo_id=acuerdo.id,
                    texto="Por vencer",
                    fecha_limite=hoy + timedelta(days=3),
                    entidad_responsable_id=emagua.id,
                    origen=Origen.manual,
                ),
                Compromiso(
                    acuerdo_id=acuerdo.id,
                    texto="En plazo",
                    fecha_limite=hoy + timedelta(days=40),
                    origen=Origen.manual,
                ),
                Compromiso(
                    acuerdo_id=acuerdo.id,
                    texto="Sin plazo",
                    origen=Origen.manual,
                    estado=EstadoCompromiso.en_cumplimiento,
                ),
                Demanda(
                    caso_id=ajeno.id,
                    numero=1,
                    texto="De otra institución",
                    plazo=hoy - timedelta(days=1),
                    origen=Origen.manual,
                ),
            ]
        )
        await session.commit()

    await login(client, (await make_user(Rol.analista)).email)
    todo = (await client.get("/api/compromisos")).json()
    situaciones = {i["texto"]: i["situacion"] for i in todo["items"]}
    assert situaciones == {
        "Vencida": "vencido",
        "Atendida": "cerrado",
        "Por vencer": "por_vencer",
        "En plazo": "en_plazo",
        "Sin plazo": "sin_plazo",
    }  # the other institution's demand is not listed (project rule)
    assert todo["resumen"] == {
        "vencido": 1,
        "por_vencer": 1,
        "en_plazo": 1,
        "sin_plazo": 1,
        "cerrado": 1,
    }
    vencida = next(i for i in todo["items"] if i["texto"] == "Vencida")
    assert vencida["tipo"] == "demanda" and vencida["entidad"]["nombre"] == "EMAGUA prueba"
    assert vencida["caso"]["titulo"] == "Caso compromisos"

    solo_vencidos = (await client.get("/api/compromisos", params={"situacion": "vencido"})).json()
    assert [i["texto"] for i in solo_vencidos["items"]] == ["Vencida"]
    de_emagua = (await client.get("/api/compromisos", params={"entidad_id": str(emagua.id)})).json()
    assert sorted(i["texto"] for i in de_emagua["items"]) == ["Por vencer", "Vencida"]
    assert (await client.get("/api/compromisos", params={"situacion": "otra"})).status_code == 422


async def test_entity_user_sees_only_its_own_items_and_their_cases(client, institucion, make_user):
    hoy = hoy_la_paz()
    async with SessionLocal() as session:
        fps = Entidad(nombre="FPS prueba", nivel=Alcance.nacional, origen=Origen.manual)
        emagua = Entidad(nombre="EMAGUA entidad", nivel=Alcance.nacional, origen=Origen.manual)
        session.add_all([fps, emagua])
        await session.flush()
        caso = Caso(
            id=uuid.uuid4(),
            codigo=codigo_caso(),
            tipo_origen=TipoOrigen.acuerdo,
            titulo="Caso con compromiso de FPS",
            estado="acuerdo",
            alcance=Alcance.nacional,
            institucion_propietaria_id=institucion.id,
            origen=Origen.manual,
        )
        acuerdo = Acuerdo(id=uuid.uuid4(), caso_id=caso.id, origen=Origen.manual)
        session.add_all([caso, acuerdo])
        session.add_all(
            [
                # FPS only has a commitment here, no demand.
                Compromiso(
                    acuerdo_id=acuerdo.id,
                    texto="De FPS",
                    fecha_limite=hoy + timedelta(days=1),
                    entidad_responsable_id=fps.id,
                    origen=Origen.manual,
                ),
                Demanda(
                    caso_id=caso.id,
                    numero=1,
                    texto="De EMAGUA",
                    plazo=hoy - timedelta(days=1),
                    entidad_responsable_id=emagua.id,
                    origen=Origen.manual,
                ),
            ]
        )
        await session.commit()

    usuario_fps = await make_user(Rol.entidad, entidad_id=fps.id)
    await login(client, usuario_fps.email)
    assert (await client.get(f"/api/casos/{caso.id}")).status_code == 200  # alerts link here
    items = (await client.get("/api/compromisos")).json()["items"]
    assert [i["texto"] for i in items if i["caso"]["id"] == str(caso.id)] == ["De FPS"]


async def _escenario(institucion):
    """Two units with points (one overdue, one on time), a unit without points, a returned
    demand and a fulfilment-record commitment, all under one tagged case."""
    hoy, tag = hoy_la_paz(), uuid.uuid4().hex[:8]
    async with SessionLocal() as s:
        a = Entidad(nombre=f"Unidad A {tag}", nivel=Alcance.nacional, origen=Origen.manual)
        b = Entidad(nombre=f"Unidad B {tag}", nivel=Alcance.nacional, origen=Origen.manual)
        sin = Entidad(nombre=f"Unidad C {tag}", nivel=Alcance.nacional, origen=Origen.manual)
        caso = Caso(id=uuid.uuid4(), codigo=codigo_caso(), tipo_origen=TipoOrigen.acuerdo,
                    titulo=f"Camión cisterna {tag}", estado="acuerdo", alcance=Alcance.nacional,
                    institucion_propietaria_id=institucion.id, origen=Origen.manual)  # fmt: skip
        s.add_all([a, b, sin, caso])
        await s.flush()
        acta = Acuerdo(caso_id=caso.id, origen=Origen.manual)
        cumpl = Acuerdo(caso_id=caso.id, origen=Origen.manual, es_cumplimiento=True)
        s.add_all([acta, cumpl])
        await s.flush()
        s.add_all([
            Demanda(caso_id=caso.id, numero=1, texto="dem vencida", origen=Origen.manual,
                    plazo=hoy - timedelta(days=3), entidad_responsable_id=a.id),
            Demanda(caso_id=caso.id, numero=2, texto="dem devuelta", origen=Origen.manual,
                    devuelto_at=datetime.now(UTC), devuelto_motivo="No es de la unidad"),
            Compromiso(acuerdo_id=acta.id, texto="comp en plazo", origen=Origen.manual,
                       fecha_limite=hoy + timedelta(days=40), entidad_responsable_id=b.id),
            Compromiso(acuerdo_id=cumpl.id, texto="comp de cumplimiento", origen=Origen.manual,
                       fecha_limite=hoy - timedelta(days=1), entidad_responsable_id=b.id),
        ])  # fmt: skip
        await s.commit()
    return tag, a, b, sin


async def test_unidades_no_dependen_del_filtro(client, institucion, make_user):
    tag, a, b, _ = await _escenario(institucion)
    await login(client, (await make_user(Rol.analista)).email)
    r = await client.get("/api/compromisos/unidades", params={"situacion": "vencido"})
    assert r.status_code == 200
    ids = {u["id"] for u in r.json()}
    assert {str(a.id), str(b.id)} <= ids  # B has nothing overdue, still listed


async def test_unidades_sin_repetidos_y_solo_con_puntos(client, institucion, make_user):
    tag, a, b, sin = await _escenario(institucion)
    await login(client, (await make_user(Rol.analista)).email)
    lista = (await client.get("/api/compromisos/unidades")).json()
    ids = [u["id"] for u in lista]
    assert str(sin.id) not in ids
    assert ids.count(str(b.id)) == 1  # two commitments, one row
    assert {"id": str(a.id), "nombre": a.nombre, "sigla": a.sigla} in lista
    assert ids.index(str(a.id)) < ids.index(str(b.id))  # by name


async def test_tipo_y_q_filtran_antes_del_resumen(client, institucion, make_user):
    tag, *_ = await _escenario(institucion)
    await login(client, (await make_user(Rol.analista)).email)
    r = await client.get(
        "/api/compromisos", params={"tipo": "demanda", "q": f"CAMIÓN CISTERNA {tag}"}
    )
    body = r.json()
    assert {i["tipo"] for i in body["items"]} == {"demanda"}
    assert body["resumen"]["vencido"] == 1  # the overdue commitment is not in the count
    r = await client.get("/api/compromisos", params={"q": tag})
    assert len(r.json()["items"]) == 4
    r = await client.get("/api/compromisos", params={"q": "texto que no existe " + tag})
    assert r.json()["items"] == []


async def test_devuelto_se_marca_y_filtra(client, institucion, make_user):
    tag, *_ = await _escenario(institucion)
    await login(client, (await make_user(Rol.analista)).email)
    items = (await client.get("/api/compromisos", params={"q": tag})).json()["items"]
    dev = next(i for i in items if i["texto"] == "dem devuelta")
    assert dev["devuelto"]["motivo"] == "No es de la unidad" and dev["devuelto"]["fecha"]
    assert all(i["devuelto"] is None for i in items if i is not dev)
    solo = (await client.get("/api/compromisos", params={"q": tag, "devueltos": True})).json()
    assert [i["texto"] for i in solo["items"]] == ["dem devuelta"]


async def test_es_cumplimiento(client, institucion, make_user):
    tag, *_ = await _escenario(institucion)
    await login(client, (await make_user(Rol.analista)).email)
    items = (await client.get("/api/compromisos", params={"q": tag})).json()["items"]
    por_texto = {i["texto"]: i["es_cumplimiento"] for i in items}
    assert por_texto == {"dem vencida": False, "dem devuelta": False, "comp en plazo": False,
                         "comp de cumplimiento": True}  # fmt: skip


async def test_unidades_del_enlace_solo_su_unidad_o_debajo(client, institucion, make_user):
    tag, a, b, _ = await _escenario(institucion)
    async with SessionLocal() as s:
        hija = Entidad(nombre=f"Unidad A1 {tag}", nivel=Alcance.nacional, origen=Origen.manual,
                       padre_id=a.id)  # fmt: skip
        s.add(hija)
        await s.flush()
        caso_id = await s.scalar(
            select(Demanda.caso_id).where(Demanda.entidad_responsable_id == a.id)
        )
        s.add(Demanda(caso_id=caso_id, numero=3, texto="dem de la hija", origen=Origen.manual,
                      entidad_responsable_id=hija.id))  # fmt: skip
        await s.commit()
    await login(client, (await make_user(Rol.entidad, entidad_id=a.id)).email)
    ids = {u["id"] for u in (await client.get("/api/compromisos/unidades")).json()}
    assert ids == {str(a.id), str(hija.id)}  # B is in the same case, not the liaison's
