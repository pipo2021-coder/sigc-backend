"""Demands are assigned by the system, with their origin (aplicar-y-corregir, task 1)."""

import uuid

import pytest
from sqlalchemy import select

from app.agents.competencia import tasks as competencia_tasks
from app.core.db import SessionLocal
from app.models import Cargo, Caso, Demanda, Entidad, Propuesta
from app.models.alerta import TipoAlerta
from app.models.base import Origen, Rol
from app.models.demanda import EstadoDemanda
from app.models.propuesta import EstadoPropuesta
from app.services.asignacion import asignar_demandas_nuevas
from app.services.propuestas import revisar
from tests.conftest import login
from tests.test_asignacion import _alertas, _caso, _unidad
from tests.test_carga_codice import _caso as _caso_codice
from tests.test_carga_codice import _propuesta, duena, limpio  # noqa: F401


@pytest.fixture
def cola_competencia(monkeypatch):
    cola = []
    monkeypatch.setattr(competencia_tasks.proponer_competencia, "delay", cola.append)
    return cola


async def _direccion(inst, oficina_de: Entidad | None = None, **extra) -> Cargo:
    """A dirección whose CÓDICE office is the unit's."""
    async with SessionLocal() as s:
        c = Cargo(
            nombre=f"Dirección {uuid.uuid4().hex[:6]}",
            nivel="direccion",
            institucion_id=inst.id,
            codice_oficina_id=oficina_de.codice_oficina_id if oficina_de else None,
            **extra,
        )
        s.add(c)
        await s.commit()
        return c


async def _unidad_codice(padre_id, **extra) -> Entidad:
    return await _unidad(
        padre_id, codice_fuente="codice2", codice_oficina_id=uuid.uuid4().int % 10**9, **extra
    )


async def _demandas(caso_id) -> list[Demanda]:
    async with SessionLocal() as s:
        return list(
            await s.scalars(
                select(Demanda).where(Demanda.caso_id == caso_id).order_by(Demanda.numero)
            )
        )


async def _competencia(demanda: Demanda, cargo: Cargo, confianza=0.72) -> uuid.UUID:
    async with SessionLocal() as s:
        p = Propuesta(
            agente="competencia",
            version_prompt="prompt_v1",
            objeto_tipo="competencia_demanda",
            objeto_id=demanda.id,
            contenido={
                "caso_id": str(demanda.caso_id),
                "cargo_id": str(cargo.id),
                "fuera_de_competencia": False,
            },
            confianza=confianza,
            justificacion="Es su tema.",
            estado=EstadoPropuesta.pendiente,
        )
        s.add(p)
        await s.commit()
        return p.id


async def _aprobar(pid, user):
    async with SessionLocal() as s:
        await revisar(s, pid, user, EstadoPropuesta.aprobada)


async def _asignar_nuevas(caso_id):
    async with SessionLocal() as s:
        res = await asignar_demandas_nuevas(s, await s.get(Caso, caso_id))
        await s.commit()
        return res


async def test_new_case_demands_assigned_by_derivation_and_deadline_starts(
    client,
    make_user,
    duena,  # noqa: F811
    cola_competencia,
):
    tuicion = await _unidad(duena.id, sigla="IPD-PACU", bajo_tuicion=True)
    enlace = await make_user(Rol.entidad, entidad_id=tuicion.id)
    pid, nur = await _propuesta(puntos=[{"texto": "Semillas", "entidad_sigla": "IPD-PACU"}])
    await login(client, (await make_user(Rol.analista)).email)
    r = await client.post(f"/api/propuestas/{pid}/aprobar")
    assert r.status_code == 200, r.text
    caso = await _caso_codice(nur)
    (d,) = await _demandas(caso.id)
    assert d.entidad_responsable_id == tuicion.id and d.asignacion_origen == "derivacion"
    assert d.asignado_at is not None and d.plazo_interno is not None  # the deadline started
    (alerta,) = await _alertas(d.id, TipoAlerta.asignado)
    assert [x["usuario_id"] for x in alerta.destinatarios] == [str(enlace.id)]
    assert caso.estado == "derivado"


async def test_cargo_derivation_maps_to_its_unit(
    client,
    make_user,
    duena,  # noqa: F811
    cola_competencia,
):
    por_oficina = await _unidad_codice(duena.id)
    dire = await _direccion(duena, por_oficina)
    por_nombre = await _unidad(duena.id)
    dire2 = await _direccion(duena, unidad=f"  {por_nombre.nombre.upper()} ")
    pid, nur = await _propuesta(
        puntos=[
            {"texto": "Riego", "cargo_id": str(dire.id)},
            {"texto": "Pozos", "cargo_id": str(dire2.id)},
        ]
    )
    await login(client, (await make_user(Rol.analista)).email)
    assert (await client.post(f"/api/propuestas/{pid}/aprobar")).status_code == 200
    d1, d2 = await _demandas((await _caso_codice(nur)).id)
    assert d1.entidad_responsable_id == por_oficina.id and d1.asignacion_origen == "derivacion"
    assert d2.entidad_responsable_id == por_nombre.id and d2.asignado_at is not None
    assert cola_competencia == []  # a derived cargo needs no competence agent


async def test_no_destination_demand_assigned_by_competencia_with_confidence(
    make_user, institucion, cola_competencia
):
    caso, d, _ = await _caso(institucion)
    assert await _asignar_nuevas(caso.id) == {"asignadas": 0, "competencia": 1}
    assert cola_competencia == [str(d.id)]
    (d,) = await _demandas(caso.id)
    assert d.entidad_responsable_id is None and d.asignado_at is None

    unidad = await _unidad_codice(institucion.id)
    dire = await _direccion(institucion, unidad)
    await _aprobar(await _competencia(d, dire, 0.72), await make_user(Rol.analista))
    (d,) = await _demandas(caso.id)
    assert d.cargo_competente_id == dire.id and d.entidad_responsable_id == unidad.id
    assert d.asignacion_origen == "competencia" and d.asignacion_confianza == 0.72
    assert d.asignado_at is not None and d.plazo_interno is not None


async def test_closed_simat_demands_not_assigned(institucion, cola_competencia):
    unidad = await _unidad_codice(institucion.id)
    dire = await _direccion(institucion, unidad)
    caso, d, _ = await _caso(institucion)
    async with SessionLocal() as s:
        dem = await s.get(Demanda, d.id)
        dem.estado, dem.cargo_competente_id = EstadoDemanda.cumplida, dire.id
        s.add(
            Demanda(
                caso_id=caso.id,
                numero=2,
                texto="Fuera",
                fuera_de_competencia=True,
                origen=Origen.simat,
            )
        )
        await s.commit()
    assert await _asignar_nuevas(caso.id) == {"asignadas": 0, "competencia": 0}
    assert all(x.entidad_responsable_id is None for x in await _demandas(caso.id))
    assert cola_competencia == []


async def test_competencia_disagreement_reassigns_once_then_flags(
    make_user, institucion, cola_competencia
):
    tuicion = await _unidad(institucion.id, sigla="EMAPA", bajo_tuicion=True)
    caso, d, _ = await _caso(institucion)
    async with SessionLocal() as s:
        (await s.get(Demanda, d.id)).entidad_responsable_id = tuicion.id  # as Destinos.aplicar
        await s.commit()
    await _asignar_nuevas(caso.id)
    (d,) = await _demandas(caso.id)
    # The Detector already decided (an entity under tutelage): no second opinion queued.
    assert d.asignacion_origen == "derivacion" and cola_competencia == []

    analista = await make_user(Rol.analista)
    u1, u2 = await _unidad_codice(institucion.id), await _unidad_codice(institucion.id)
    dire1, dire2 = await _direccion(institucion, u1), await _direccion(institucion, u2)
    await _aprobar(await _competencia(d, dire1, 0.8), analista)
    (d,) = await _demandas(caso.id)
    assert d.entidad_responsable_id == u1.id and d.asignacion_origen == "competencia"
    assert d.asignacion_confianza == 0.8

    segunda = await _competencia(d, dire2, 0.9)
    await _aprobar(segunda, analista)
    (d,) = await _demandas(caso.id)
    assert d.entidad_responsable_id == u1.id  # no second reassignment
    async with SessionLocal() as s:
        assert (await s.get(Propuesta, segunda)).contenido["discrepancia_sin_reasignar"] is True


async def test_human_correction_freezes_assignment(client, make_user, institucion):
    analista = await make_user(Rol.analista)
    await login(client, analista.email)
    elegida, otra = await _unidad(institucion.id), await _unidad_codice(institucion.id)
    caso, d, _ = await _caso(institucion)
    r = await client.post(
        "/api/asignaciones",
        json={"objeto_tipo": "demanda", "objeto_id": str(d.id), "entidad_id": str(elegida.id)},
    )
    assert r.status_code == 200, r.text
    await _aprobar(await _competencia(d, await _direccion(institucion, otra)), analista)
    (d,) = await _demandas(caso.id)
    assert d.entidad_responsable_id == elegida.id and d.asignacion_origen == "analista"


async def test_screen_assign_marks_origin_analista(client, make_user, institucion):
    await login(client, (await make_user(Rol.analista)).email)
    unidad = await _unidad(institucion.id)
    caso, d, _ = await _caso(institucion)
    async with SessionLocal() as s:
        dem = await s.get(Demanda, d.id)
        dem.asignacion_origen, dem.asignacion_confianza = "competencia", 0.7
        await s.commit()
    r = await client.post(
        "/api/asignaciones",
        json={"objeto_tipo": "demanda", "objeto_id": str(d.id), "entidad_id": str(unidad.id)},
    )
    assert r.status_code == 200, r.text
    (d,) = await _demandas(caso.id)
    assert d.asignacion_origen == "analista" and d.asignacion_confianza is None
