# ruff: noqa: F811 (limpio is the autouse fixture imported from test_documento_caso)
"""E20 (simulacro 06/11/2026): a claim about a point the case already has entered as a new point.
The reiteracion agent marks it on the proposal; approving turns it into a follow-up."""

import uuid

import pytest
from pydantic import ValidationError
from sqlalchemy import select

from app.agents import llm
from app.agents.reiteracion import agent as reiteracion
from app.agents.reiteracion.schema import Reiteraciones
from app.core.db import SessionLocal
from app.models import Demanda, Propuesta, Seguimiento
from app.models.base import Rol
from app.services.carga_codice import reiteran
from tests.conftest import login
from tests.test_documento_caso import _caso, _proponer, limpio  # noqa: F401 (autouse fixture)


def _llm(puntos, llamadas=None):
    async def completar(sistema, texto, esquema, *, contexto=None):
        if llamadas is not None:
            llamadas.append(texto)
        datos = Reiteraciones.model_validate(
            {"puntos": puntos, "justificacion": "El punto 2 reclama la misma tubería."},
            context=contexto,
        )
        return llm.Resultado(datos, 1, 100)

    return completar


def test_each_point_is_new_or_an_open_demand_of_the_case():
    ctx = {"n": 2, "numeros": {1, 2, 3}}
    assert Reiteraciones.model_validate(
        {"puntos": [None, 2], "justificacion": "x"}, context=ctx
    ).puntos == [None, 2]
    for malo in ([None, 9], [2]):  # unknown demand; one mark per point
        with pytest.raises(ValidationError):
            Reiteraciones.model_validate({"puntos": malo, "justificacion": "x"}, context=ctx)


async def _pliego(client, make_user, institucion, limpio):
    caso = await _caso(institucion)
    user = await make_user(Rol.analista)
    await login(client, user.email)
    _, p = await _proponer(client, caso, "pliego", limpio, user)
    return caso, p


async def test_a_pliego_on_a_case_is_queued_for_marking(
    client, make_user, institucion, limpio, cola_reiteracion
):
    _, p = await _pliego(client, make_user, institucion, limpio)
    assert str(p.id) in cola_reiteracion


@pytest.mark.usefixtures("sin_aplicacion_automatica")
async def test_a_claim_on_an_open_point_becomes_its_follow_up(
    client, make_user, institucion, limpio
):
    caso, p = await _pliego(client, make_user, institucion, limpio)
    llamadas = []
    async with SessionLocal() as s:
        marcas = await reiteracion.marcar(s, p.id, completar=_llm([None, 2], llamadas))
    assert marcas["caso_id"] == str(caso.id) and marcas["puntos"] == {"1": 2}
    assert "2. d2" in llamadas[0] and "2. Entregar tuberías" in llamadas[0]
    r = await client.post(f"/api/propuestas/{p.id}/aprobar")
    assert r.status_code == 200, r.text
    async with SessionLocal() as s:
        textos = list(
            await s.scalars(
                select(Demanda.texto).where(Demanda.caso_id == caso.id).order_by(Demanda.numero)
            )
        )
        segs = list(
            await s.scalars(select(Seguimiento.situacion).where(Seguimiento.caso_id == caso.id))
        )
        omitidos = (await s.get(Propuesta, p.id)).contenido["omitidos"]
    assert textos == ["d1", "d2", "d3", "Construir represa"]
    assert "Reclamo sobre el punto 2: Entregar tuberías" in segs
    assert omitidos == [{"texto": "Entregar tuberías", "igual_a": 2, "reclamo": True}]


@pytest.mark.usefixtures("sin_aplicacion_automatica")
async def test_the_analyst_can_keep_a_marked_point_as_new(client, make_user, institucion, limpio):
    caso, p = await _pliego(client, make_user, institucion, limpio)
    async with SessionLocal() as s:
        await reiteracion.marcar(s, p.id, completar=_llm([None, 2]))
    r = await client.post(
        f"/api/propuestas/{p.id}/corregir",
        json={"correccion": {"nuevos": [1]}, "motivo": "Es otro pedido"},
    )
    assert r.status_code == 200, r.text
    async with SessionLocal() as s:
        n = len(list(await s.scalars(select(Demanda.id).where(Demanda.caso_id == caso.id))))
    assert n == 5


async def test_nothing_to_mark_without_open_demands_or_on_an_acta(
    client, make_user, institucion, limpio
):
    caso = await _caso(institucion, demandas=0)
    user = await make_user(Rol.analista)
    await login(client, user.email)
    _, p = await _proponer(client, caso, "pliego", limpio, user)
    _, acta = await _proponer(client, await _caso(institucion), "acuerdo", limpio, user)
    llamadas = []
    async with SessionLocal() as s:
        assert await reiteracion.marcar(s, p.id, completar=_llm([], llamadas)) is None
        assert await reiteracion.marcar(s, acta.id, completar=_llm([], llamadas)) is None
    assert llamadas == []  # no model call


def test_marks_count_only_for_the_case_they_were_read_against():
    caso, otro = uuid.uuid4(), uuid.uuid4()
    c = {"reiteraciones": {"caso_id": str(caso), "puntos": {"0": 3, "2": 1}}}
    assert reiteran(c, caso, {}) == {0: 3, 2: 1}
    assert reiteran(c, caso, {"nuevos": [2]}) == {0: 3}
    assert reiteran(c, otro, {}) == {}  # the analyst chose another case
    assert reiteran({}, caso, {}) == {}


async def test_a_claimed_point_brings_its_deadline_to_an_open_point_without_one(
    institucion, limpio
):
    """Simulacro 06/11 (caso 3): the pliego's "hasta fin de mes" was lost because its point
    became a claim on point 1, which had no deadline. A deadline already set is kept."""
    from datetime import date

    from app.models import Auditoria
    from app.services.carga_codice import crear_demandas

    caso = await _caso(institucion)
    async with SessionLocal() as s:
        d1 = await s.scalar(select(Demanda).where(Demanda.caso_id == caso.id, Demanda.numero == 1))
        d1.plazo = date(2026, 12, 15)
        await s.commit()
    puntos = [
        {"texto": "Frenar la tala", "plazo": "2026-11-30"},
        {"texto": "Otro reclamo", "plazo": "2026-11-20"},
    ]
    async with SessionLocal() as s:
        creadas, omitidos = await crear_demandas(s, caso, puntos, {0: 2, 1: 1})
        await s.commit()
    assert creadas == 0 and len(omitidos) == 2
    async with SessionLocal() as s:
        filas = await s.execute(
            select(Demanda.numero, Demanda.plazo).where(Demanda.caso_id == caso.id)
        )
        plazos = dict(filas.all())
        audit = list(
            await s.scalars(
                select(Auditoria.despues).where(
                    Auditoria.objeto_tipo == "demanda", Auditoria.accion == "adoptar_plazo"
                )
            )
        )
    assert plazos == {1: date(2026, 12, 15), 2: date(2026, 11, 30), 3: None}
    assert {"plazo": "2026-11-30"} in audit


@pytest.mark.parametrize("falla", ["error", "invalida"])
async def test_a_failed_run_leaves_the_pliego_waiting_for_a_person(
    client, make_user, institucion, limpio, falla
):
    async def completar(sistema, texto, esquema, *, contexto=None):
        if falla == "error":
            raise RuntimeError("caído")
        return llm.Resultado(None, 2, 100, "no validó")

    caso, p = await _pliego(client, make_user, institucion, limpio)
    async with SessionLocal() as s:
        antes = sorted(await s.scalars(select(Demanda.numero).where(Demanda.caso_id == caso.id)))
        assert await reiteracion.marcar(s, p.id, completar=completar) is None
    async with SessionLocal() as s:
        p = await s.get(Propuesta, p.id)
        demandas = await s.scalars(select(Demanda.numero).where(Demanda.caso_id == caso.id))
        assert p.estado.value == "pendiente" and not p.aprobada_por_sistema
        assert "salida_invalida" in p.contenido["revision"]
        assert sorted(demandas) == antes  # no point became a new demand
