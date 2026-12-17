from types import SimpleNamespace

import pytest

from app.core.db import SessionLocal
from app.models import Demanda, Entidad
from app.models.base import Alcance, Origen, Rol
from app.models.demanda import EstadoDemanda
from app.services import estados
from app.services.estados import (
    TRANSICIONES,
    TransicionInvalida,
    cambiar_estado,
    estado_por_respuestas,
)
from tests.conftest import login
from tests.test_asignacion import _caso, _cuerpo, _unidad
from tests.test_respuestas import _ahora, _escenario, _registrar, _resps


async def _estado_demanda(demanda_id, estado):
    async with SessionLocal() as s:
        (await s.get(Demanda, demanda_id)).estado = estado
        await s.commit()


def test_state_sets():
    assert estados.DEMANDA_CERRADA == (EstadoDemanda.cumplida, EstadoDemanda.rechazada)
    assert estados.DEMANDA_SIN_RESPUESTA_PENDIENTE == (
        EstadoDemanda.cumplida,
        EstadoDemanda.rechazada,
        EstadoDemanda.atendida,
    )


async def test_assigning_a_fulfilled_or_attended_demanda_is_409(client, make_user, institucion):
    await login(client, (await make_user(Rol.analista)).email)
    unidad = await _unidad(institucion.id)
    for estado in (EstadoDemanda.cumplida, EstadoDemanda.atendida):
        _, demanda, _ = await _caso(institucion)
        await _estado_demanda(demanda.id, estado)
        r = await client.post("/api/asignaciones", json=_cuerpo(demanda.id, unidad.id))
        assert r.status_code == 409, estado


async def test_attended_demanda_gets_no_new_codice_responses(institucion):
    caso, demanda, compromiso, unidad, _, _, nur = await _escenario(institucion)
    await _estado_demanda(demanda.id, EstadoDemanda.atendida)
    await _registrar([_doc_para(nur, unidad)])
    assert [r.compromiso_id for r in await _resps(caso.id)] == [compromiso.id]


def _doc_para(nur, unidad):
    from tests.test_respuestas import _doc

    return _doc(901, nur, unidad.codice_oficina_id, _ahora())


async def test_fulfilled_demanda_counts_in_dashboard_and_ficha_exposes_es_cumplimiento(
    client, make_user, institucion
):
    caso, demanda, _ = await _caso(institucion)
    async with SessionLocal() as s:
        ent = Entidad(nombre="Entidad estados", nivel=Alcance.nacional, origen=Origen.manual)
        s.add(ent)
        await s.flush()
        d = await s.get(Demanda, demanda.id)
        d.estado, d.entidad_responsable_id = EstadoDemanda.cumplida, ent.id
        await s.commit()
    await login(client, (await make_user(Rol.analista)).email)
    t = (await client.get("/api/tablero")).json()
    fila = {c["entidad"]: c for c in t["cumplimiento_por_entidad"]}["Entidad estados"]
    assert fila["cumplidos"] == 1
    ficha = (await client.get(f"/api/casos/{caso.id}")).json()
    assert ficha["acuerdos"] and ficha["acuerdos"][0]["es_cumplimiento"] is False


def test_transiciones_validas_e_invalidas():
    for desde, destinos in TRANSICIONES.items():
        for hacia in TRANSICIONES:
            if hacia == desde:
                continue
            caso = SimpleNamespace(estado=desde)
            if hacia in destinos:
                assert cambiar_estado(caso, hacia) is True
                assert caso.estado == hacia
            else:
                with pytest.raises(TransicionInvalida) as e:
                    cambiar_estado(caso, hacia)
                assert (e.value.desde, e.value.hacia) == (desde, hacia)
    for desde, hacia in (("cerrado", "derivado"), ("recibido", "respondido")):
        with pytest.raises(TransicionInvalida):
            cambiar_estado(SimpleNamespace(estado=desde), hacia)


def test_mismo_estado_no_cambia():
    assert cambiar_estado(SimpleNamespace(estado="derivado"), "derivado") is False


def test_estado_por_respuestas():
    assert estado_por_respuestas([]) == "derivado"
    assert estado_por_respuestas([False, False]) == "derivado"
    assert estado_por_respuestas([True, False]) == "en_atencion"
    assert estado_por_respuestas([True, True]) == "respondido"
