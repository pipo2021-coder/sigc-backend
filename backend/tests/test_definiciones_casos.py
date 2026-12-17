"""One definition of activo, en conflicto and con vencidos across list, ranking and dashboard."""

import uuid
from datetime import timedelta

from app.core.dates import hoy_la_paz
from app.core.db import SessionLocal
from app.models import Alerta, Demanda, Entidad
from app.models.alerta import NivelAlerta, TipoAlerta
from app.models.base import Alcance, Origen, Rol
from app.models.caso import TipoOrigen
from app.models.demanda import EstadoDemanda
from tests.conftest import login
from tests.test_actores_ranking import _caso, _fila, _org, _ranking
from tests.test_tablero import _nuevo_caso


def _alerta(caso_id):
    return Alerta(tipo=TipoAlerta.alerta_conflicto, nivel=NivelAlerta.critica,
                  objeto_tipo="caso", objeto_id=caso_id, destinatarios=[])  # fmt: skip


async def _incumplida_vencida(institucion_id, ent_id=None):
    """An active case whose only point was marked unfulfilled and is past its deadline."""
    marca = uuid.uuid4().hex[:6]
    async with SessionLocal() as s:
        caso = _nuevo_caso(institucion_id, TipoOrigen.pliego, "en_atencion")
        caso.titulo = f"Incumplida {marca}"
        s.add(caso)
        await s.flush()
        s.add(Demanda(caso_id=caso.id, numero=1, texto="No cumplida", origen=Origen.manual,
                      estado=EstadoDemanda.incumplida, plazo=hoy_la_paz() - timedelta(days=1),
                      entidad_responsable_id=ent_id))  # fmt: skip
        await s.commit()
    return marca, str(caso.id)


async def test_incumplida_vencida_cuenta_en_con_vencidos(client, institucion, make_user):
    marca, caso = await _incumplida_vencida(institucion.id)
    await login(client, (await make_user(Rol.analista)).email)
    r = (await client.get("/api/casos", params={"q": marca, "vencidos": "true"})).json()
    assert [i["id"] for i in r["items"]] == [caso]
    assert r["conteos"]["vencidos"] == 1
    assert r["items"][0]["plazos"]["vencidos"] == 1


async def test_alerta_conflicto_entra_en_chip(client, institucion, make_user):
    marca = uuid.uuid4().hex[:6]
    async with SessionLocal() as s:
        vivo = _nuevo_caso(institucion.id, TipoOrigen.pliego, "en_atencion")
        cerrado = _nuevo_caso(institucion.id, TipoOrigen.pliego, "cerrado")
        vivo.titulo = cerrado.titulo = f"Alerta {marca}"
        s.add_all([vivo, cerrado])
        await s.flush()
        s.add_all([_alerta(vivo.id), _alerta(cerrado.id)])
        await s.commit()
    await login(client, (await make_user(Rol.analista)).email)
    r = (await client.get("/api/casos", params={"q": marca, "conflicto": "true"})).json()
    assert [i["id"] for i in r["items"]] == [str(vivo.id)]
    assert r["conteos"]["conflicto"] == 1
    # estado=conflicto keeps filtering by estado only
    r = (await client.get("/api/casos", params={"q": marca, "estado": "conflicto"})).json()
    assert r["items"] == []


async def test_ranking_activos_excluye_vigilancia(client, institucion, make_user):
    o = await _org(f"Org V {uuid.uuid4().hex[:6]}")
    await _caso(institucion.id, [o], estado="vigilancia")
    cerrado = await _caso(institucion.id, [o], estado="cerrado")
    async with SessionLocal() as s:
        s.add(_alerta(cerrado.id))
        await s.commit()
    f = _fila(await _ranking(client, make_user), o)
    assert (f["casos"], f["activos"], f["en_conflicto"]) == (2, 0, 0)


async def test_tablero_vencidos_incluye_incumplida(client, institucion, make_user):
    async with SessionLocal() as s:
        ent = Entidad(nombre=f"Ent {uuid.uuid4().hex[:6]}", nivel=Alcance.nacional,
                      origen=Origen.manual)  # fmt: skip
        s.add(ent)
        await s.commit()
    await _incumplida_vencida(institucion.id, ent.id)
    await login(client, (await make_user(Rol.analista)).email)
    t = (await client.get("/api/tablero")).json()
    assert t["indicadores"]["demandas_vencidas"] == 1
    fila = next(c for c in t["cumplimiento_por_entidad"] if c["entidad"] == ent.nombre)
    assert fila["vencidos"] == 1
