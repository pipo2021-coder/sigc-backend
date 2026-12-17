import uuid
from datetime import date

import pytest

from app.api.casos import get_destinos_reader
from app.core.db import SessionLocal
from app.main import app
from app.models import Acuerdo, Caso, Compromiso, Demanda, Entidad
from app.models.base import Alcance, Origen, Rol
from app.models.caso import TipoOrigen
from app.services.asignacion import plazo_sugerido, restar_dias_habiles, sumar_dias_habiles
from tests.conftest import codigo_caso, login

VIERNES = date(2026, 10, 30)
LUNES = date(2026, 11, 2)


def test_business_day_math():
    assert sumar_dias_habiles(VIERNES, 3, {LUNES}) == date(2026, 11, 5)  # Tue, Wed skip Mon
    assert restar_dias_habiles(date(2026, 11, 5), 3, {LUNES}) == VIERNES


def test_suggested_deadline_rules():
    # external deadline close: 3 business days before is in the past -> tomorrow's business day
    assert plazo_sugerido(0.1, LUNES, VIERNES, set()) == (LUNES, "antes_del_externo")
    assert plazo_sugerido(None, date(2026, 11, 20), VIERNES, set()) == (
        date(2026, 11, 17),
        "antes_del_externo",
    )
    assert plazo_sugerido(0.8, None, VIERNES, set()) == (date(2026, 11, 4), "riesgo_alto")
    # B3-17: the rubric's scale (25/50/75), not 0.7/0.4: 0.5 and 0.6 are Alto.
    assert plazo_sugerido(0.5, None, VIERNES, set()) == (date(2026, 11, 4), "riesgo_alto")
    assert plazo_sugerido(0.6, None, VIERNES, set())[1] == "riesgo_alto"
    assert plazo_sugerido(0.3, None, VIERNES, set()) == (date(2026, 11, 10), "riesgo_medio")
    assert plazo_sugerido(0.1, None, VIERNES, set()) == (date(2026, 11, 20), "riesgo_bajo")
    assert plazo_sugerido(None, None, VIERNES, set())[1] == "riesgo_bajo"


def test_agent_level_drives_the_deadline():
    # A validated Alto sits at 0.62 (below the formula's 0.7) and a Medio can be 0.30.
    assert plazo_sugerido(0.62, None, VIERNES, set(), nivel="alto")[1] == "riesgo_alto"
    assert plazo_sugerido(0.9, None, VIERNES, set(), nivel="critico")[1] == "riesgo_alto"
    assert plazo_sugerido(0.3, None, VIERNES, set(), nivel="medio")[1] == "riesgo_medio"
    assert plazo_sugerido(0.45, None, VIERNES, set(), nivel="bajo")[1] == "riesgo_bajo"


@pytest.fixture
def destinos():
    estado = {"valor": []}

    def leer(fuente, nur):
        if isinstance(estado["valor"], Exception):
            raise estado["valor"]
        return estado["valor"]

    app.dependency_overrides[get_destinos_reader] = lambda: leer
    yield estado
    app.dependency_overrides.pop(get_destinos_reader, None)


async def _escenario(institucion, oficina=None, vigente=True, **caso_extra):
    oficina = oficina or uuid.uuid4().int % 10**8
    async with SessionLocal() as session:
        unidad = Entidad(
            nombre=f"Unidad {uuid.uuid4().hex[:6]}",
            nivel=Alcance.nacional,
            origen=Origen.manual,
            padre_id=institucion.id,
            codice_fuente="codice2",
            codice_oficina_id=oficina,
            vigente=vigente,
        )
        caso = Caso(
            id=uuid.uuid4(),
            codigo=codigo_caso(),
            tipo_origen=TipoOrigen.acuerdo,
            titulo="Caso sugerencia",
            estado="acuerdo",
            alcance=Alcance.nacional,
            institucion_propietaria_id=institucion.id,
            origen=Origen.manual,
            codice_expediente="codice2:NUR-1",
            **caso_extra,
        )
        acuerdo = Acuerdo(id=uuid.uuid4(), caso_id=caso.id, origen=Origen.manual)
        demanda = Demanda(
            caso_id=caso.id, numero=1, texto="D", plazo=date(2030, 1, 15), origen=Origen.manual
        )
        compromiso = Compromiso(
            acuerdo_id=acuerdo.id, texto="C", fecha_limite=date(2030, 2, 1), origen=Origen.manual
        )
        session.add_all([unidad, caso])
        await session.flush()
        session.add_all([acuerdo, demanda])
        await session.flush()
        session.add(compromiso)
        await session.commit()
        return unidad, caso, demanda, compromiso


async def _get(client, caso, tipo, objeto):
    return await client.get(
        f"/api/casos/{caso.id}/sugerencia",
        params={"objeto_tipo": tipo, "objeto_id": str(objeto.id)},
    )


async def test_suggests_first_valid_unit_and_deadline(client, make_user, institucion, destinos):
    unidad, caso, demanda, compromiso = await _escenario(institucion, riesgo_manual=0.8)
    destinos["valor"] = [999, unidad.codice_oficina_id]
    await login(client, (await make_user(Rol.analista)).email)
    r = await _get(client, caso, "demanda", demanda)
    body = r.json()
    assert r.status_code == 200
    assert body["entidad"]["id"] == str(unidad.id) and body["motivo"] == "recorrido_codice"
    assert body["plazo_externo"] == "2030-01-15" and body["regla"] == "antes_del_externo"
    r = await _get(client, caso, "compromiso", compromiso)
    assert r.json()["plazo_externo"] == "2030-02-01"


async def test_codice_failure_or_inactive_unit_gives_no_unit(
    client, make_user, institucion, destinos
):
    unidad, caso, demanda, _ = await _escenario(institucion, vigente=False)
    await login(client, (await make_user(Rol.analista)).email)
    destinos["valor"] = [unidad.codice_oficina_id]
    assert (await _get(client, caso, "demanda", demanda)).json()["entidad"] is None
    destinos["valor"] = ConnectionError("down")
    r = await _get(client, caso, "demanda", demanda)
    assert r.status_code == 200 and r.json()["entidad"] is None and r.json()["motivo"] is None


async def test_item_of_another_case_and_role(client, make_user, institucion, destinos):
    _, caso, _, _ = await _escenario(institucion, oficina=1001)
    _, _, otra_demanda, _ = await _escenario(institucion, oficina=1002)
    await login(client, (await make_user(Rol.analista)).email)
    assert (await _get(client, caso, "demanda", otra_demanda)).status_code == 404
    await login(client, (await make_user(Rol.entidad, entidad_id=institucion.id)).email)
    assert (await _get(client, caso, "demanda", otra_demanda)).status_code == 403


async def test_validated_alto_gets_the_high_risk_deadline(client, make_user, institucion, destinos):
    from sqlalchemy import update

    _, caso, demanda, _ = await _escenario(
        institucion, riesgo_calculado=0.62, riesgo_nivel="alto", riesgo_estado="validado"
    )
    async with SessionLocal() as session:
        await session.execute(update(Demanda).where(Demanda.id == demanda.id).values(plazo=None))
        await session.commit()
    await login(client, (await make_user(Rol.analista)).email)
    assert (await _get(client, caso, "demanda", demanda)).json()["regla"] == "riesgo_alto"
