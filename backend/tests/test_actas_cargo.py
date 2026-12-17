"""Every commitment of an acta gets the unit its text names (Álvaro, 04/11/2026): the detector
derives it like a pliego point, approval applies and assigns it, and the ladder starts there."""

import uuid

import pytest
from sqlalchemy import select

from app.agents.competencia import tasks as competencia_tasks
from app.core.db import SessionLocal
from app.models import Acuerdo, Compromiso
from app.models.base import Rol
from tests.conftest import login
from tests.test_asignacion import _unidad
from tests.test_asignacion_automatica import _direccion, _unidad_codice
from tests.test_carga_codice import _caso, _propuesta, duena, limpio  # noqa: F401


@pytest.fixture(autouse=True)
def cola_competencia(monkeypatch):
    cola = []
    monkeypatch.setattr(competencia_tasks.proponer_competencia, "delay", cola.append)
    return cola


async def _compromisos(caso_id) -> dict[str, Compromiso]:
    async with SessionLocal() as s:
        filas = await s.scalars(
            select(Compromiso)
            .join(Acuerdo, Acuerdo.id == Compromiso.acuerdo_id)
            .where(Acuerdo.caso_id == caso_id)
        )
        return {c.texto: c for c in filas}


async def test_acta_commitments_get_their_derived_unit(client, make_user, duena):  # noqa: F811
    unidad = await _unidad_codice(duena.id)
    dire = await _direccion(duena, unidad)
    epsas = await _unidad(duena.id, sigla="EPSAS-T", bajo_tuicion=True)
    puntos = [
        {"texto": "Estudio de la red", "cargo_id": str(dire.id)},
        {"texto": "Piletas", "entidad_sigla": "EPSAS-T"},
        {"texto": "Un hospital", "fuera_de_competencia": True, "ministerio": "salud_deportes"},
        {"texto": "Algo sin dueño"},
    ]
    pid, nur = await _propuesta(tipo="acta", puntos=puntos, municipio_ine=None)
    await login(client, (await make_user(Rol.analista)).email)
    det = (await client.get(f"/api/propuestas/{pid}")).json()["detalle"]
    assert det["puntos"][0]["destino"]["tipo"] == "cargo"  # Validación shows the real one
    r = await client.post(f"/api/propuestas/{pid}/aprobar")
    assert r.status_code == 200, r.text
    caso = await _caso(nur)
    comp = await _compromisos(caso.id)
    assert set(comp) == {"Estudio de la red", "Piletas", "Algo sin dueño"}  # other ministry: out
    estudio, piletas, nada = comp["Estudio de la red"], comp["Piletas"], comp["Algo sin dueño"]
    assert estudio.cargo_competente_id == dire.id and estudio.entidad_responsable_id == unidad.id
    assert estudio.asignado_at is not None and estudio.plazo_interno is not None
    assert piletas.entidad_responsable_id == epsas.id and piletas.asignado_at is not None
    assert nada.cargo_competente_id is None and nada.entidad_responsable_id is None
    assert nada.asignado_at is None
    ficha = (await client.get(f"/api/casos/{caso.id}")).json()
    unidades = {k["texto"]: k["entidad"] for k in ficha["acuerdos"][0]["compromisos"]}
    assert unidades["Estudio de la red"]["nombre"] == unidad.nombre
    assert unidades["Algo sin dueño"] is None


async def test_analyst_correction_sets_the_commitment_unit(client, make_user, duena):  # noqa: F811
    unidad = await _unidad_codice(duena.id)
    dire = await _direccion(duena, unidad)
    pid, nur = await _propuesta(tipo="acta", puntos=[{"texto": "Inspección"}], municipio_ine=None)
    await login(client, (await make_user(Rol.analista)).email)
    r = await client.post(
        f"/api/propuestas/{pid}/corregir",
        json={"correccion": {"puntos": [{"numero": 1, "cargo_id": str(dire.id)}]},
              "motivo": "Lo atiende la dirección"},
    )  # fmt: skip
    assert r.status_code == 200, r.text
    (k,) = (await _compromisos((await _caso(nur)).id)).values()
    assert k.cargo_competente_id == dire.id and k.entidad_responsable_id == unidad.id


async def test_a_commitment_cargo_outside_the_catalog_is_refused(client, make_user, duena):  # noqa: F811
    puntos = [{"texto": "Inspección", "cargo_id": str(uuid.uuid4())}]
    pid, _ = await _propuesta(tipo="acta", puntos=puntos, municipio_ine=None)
    await login(client, (await make_user(Rol.analista)).email)
    r = await client.post(f"/api/propuestas/{pid}/aprobar")
    assert r.status_code == 422 and "cargo_id" in r.json()["detail"]
