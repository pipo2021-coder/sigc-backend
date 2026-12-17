import uuid

from app.core.db import SessionLocal
from app.models import Alerta, Caso, CasoActor, Demanda, Entidad, Organizacion
from app.models.base import Alcance, Origen, Rol
from app.models.caso import RolActor, TipoOrigen
from tests.conftest import codigo_caso, login


def _caso(institucion, titulo, **kw):
    return Caso(
        id=uuid.uuid4(),
        codigo=codigo_caso(),
        tipo_origen=TipoOrigen.conflicto,
        titulo=titulo,
        estado=kw.pop("estado", "acuerdo"),
        alcance=Alcance.nacional,
        institucion_propietaria_id=institucion.id,
        origen=Origen.manual,
        **kw,
    )


async def _listar(client, **params):
    r = await client.get("/api/casos", params={"limit": 200, **params})
    assert r.status_code == 200, r.text
    body = r.json()
    return body["total"], {i["titulo"] for i in body["items"]}


async def test_search_and_filters(client, institucion, make_user):
    tag = uuid.uuid4().hex[:8]
    async with SessionLocal() as session:
        org = Organizacion(
            nombre_normalizado=f"Federación {tag}",
            sigla=f"FERE{tag}",
            alias=[],
            origen=Origen.manual,
        )
        unidad = Entidad(nombre=f"Dir {tag}", nivel=Alcance.nacional, origen=Origen.manual)
        otra = Entidad(nombre=f"Otra {tag}", nivel=Alcance.nacional, origen=Origen.manual)
        session.add_all([org, unidad, otra])
        await session.flush()
        hija = Entidad(
            nombre=f"Hija {tag}", nivel=Alcance.nacional, origen=Origen.manual, padre_id=unidad.id
        )
        session.add(hija)
        c_riego = _caso(institucion, f"Sistema de riego {tag}")
        c_conf = _caso(
            institucion, f"Gran conflicto {tag}", estado="derivado", municipio_ine="010101"
        )
        c_pct = _caso(institucion, f"Reclamo 50% {tag}")
        c_plano = _caso(institucion, f"Reclamo 500 {tag}")
        c_fase = _caso(institucion, f"Con fase {tag}", fase="manifiesta", sector_id="riego")
        ajeno = Entidad(nombre=f"Ajena {tag}", nivel=Alcance.nacional, origen=Origen.manual)
        session.add(ajeno)
        await session.flush()
        c_ajeno = _caso(ajeno, f"Sistema de riego ajeno {tag}")
        session.add_all([c_riego, c_conf, c_pct, c_plano, c_fase, c_ajeno])
        await session.flush()
        session.add(CasoActor(caso_id=c_conf.id, organizacion_id=org.id, rol=RolActor.demandante))
        for caso, ent in ((c_riego, hija), (c_plano, otra)):
            session.add(
                Demanda(
                    caso_id=caso.id,
                    numero=1,
                    texto="d",
                    entidad_responsable_id=ent.id,
                    origen=Origen.manual,
                )
            )
        await session.commit()
    await login(client, (await make_user(Rol.analista)).email)

    assert await _listar(client, q=f"riego {tag}") == (1, {c_riego.titulo})
    assert await _listar(client, q=f"FERE{tag}") == (1, {c_conf.titulo})
    assert await _listar(client, q=f"50% {tag}") == (1, {c_pct.titulo})  # % is literal
    assert c_conf.titulo in (await _listar(client, q="gran conflíct"))[1]  # accent folded
    assert await _listar(client, q=f"{tag}", estado="derivado", departamento="Chuquisaca") == (
        1,
        {c_conf.titulo},
    )
    assert await _listar(client, q=tag, unidad=str(unidad.id)) == (1, {c_riego.titulo})
    assert await _listar(client, q=tag, fase="manifiesta", sector="riego") == (1, {c_fase.titulo})
    total, _ = await _listar(client, q=tag)
    assert total == 5  # the other institution's case never shows


async def test_unknown_catalog_code_is_422(client, make_user):
    await login(client, (await make_user(Rol.analista)).email)
    for p in ({"fase": "inexistente"}, {"estado": "x"}, {"sector": "x"}, {"departamento": "x"}):
        assert (await client.get("/api/casos", params=p)).status_code == 422


async def test_filtro_actor_y_periodo(client, institucion, make_user):
    from datetime import date

    tag = uuid.uuid4().hex[:8]
    async with SessionLocal() as session:
        org = Organizacion(nombre_normalizado=f"Actor {tag}", alias=[], origen=Origen.manual)
        session.add(org)
        await session.flush()
        viejo = _caso(institucion, f"Viejo {tag}", fecha_inicio=date(2026, 1, 5))
        nuevo = _caso(institucion, f"Nuevo {tag}", fecha_inicio=date(2026, 6, 5))
        otro = _caso(institucion, f"Otro {tag}", fecha_inicio=date(2026, 6, 5))
        cerrado = _caso(institucion, f"Cerrado {tag}", estado="cerrado")
        session.add_all([viejo, nuevo, otro, cerrado])
        await session.flush()
        for c in (viejo, nuevo, cerrado):
            session.add(CasoActor(caso_id=c.id, organizacion_id=org.id, rol=RolActor.demandante))
        from app.models.alerta import NivelAlerta, TipoAlerta

        session.add(Alerta(tipo=TipoAlerta.alerta_conflicto, nivel=NivelAlerta.critica,
                           objeto_tipo="caso", objeto_id=cerrado.id, destinatarios=[]))  # fmt: skip
        await session.commit()
    await login(client, (await make_user(Rol.analista)).email)
    r = await client.get("/api/casos", params={"actor": str(org.id), "desde": "2026-03-01"})
    assert r.status_code == 200
    body = r.json()
    assert {i["titulo"] for i in body["items"]} == {f"Nuevo {tag}"}  # other org and old date out
    assert body["actor"] == {"id": str(org.id), "nombre": f"Actor {tag}"}
    r = await client.get("/api/casos", params={"actor": str(org.id), "q": tag})
    assert {i["titulo"] for i in r.json()["items"]} == {
        f"Viejo {tag}",
        f"Nuevo {tag}",
        f"Cerrado {tag}",
    }
    marca = {i["titulo"]: i["conflicto"] for i in r.json()["items"]}
    assert marca[f"Cerrado {tag}"] is None  # a closed case carries no fire mark
    assert (await client.get("/api/casos", params={"q": tag})).json()["actor"] is None


async def test_actor_of_another_institution_has_no_name(client, institucion, make_user):
    tag = uuid.uuid4().hex[:8]
    async with SessionLocal() as session:
        org = Organizacion(nombre_normalizado=f"Ajeno {tag}", alias=[], origen=Origen.manual)
        ajena = Entidad(nombre=f"Ajena {tag}", nivel=Alcance.nacional, origen=Origen.manual)
        session.add_all([org, ajena])
        await session.flush()
        c = _caso(ajena, f"Caso ajeno {tag}")
        session.add(c)
        await session.flush()
        session.add(CasoActor(caso_id=c.id, organizacion_id=org.id, rol=RolActor.demandante))
        await session.commit()
    await login(client, (await make_user(Rol.analista)).email)
    body = (await client.get("/api/casos", params={"actor": str(org.id)})).json()
    assert body["items"] == [] and body["actor"] is None  # rule 8: not even the name
