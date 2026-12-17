"""B2-06 / B2-18: assigning a point to a unit, and telling the system's unit from a person's."""

import uuid
from datetime import timedelta

import pytest
from sqlalchemy import select

from app.core.dates import hoy_la_paz
from app.core.db import SessionLocal
from app.models import Demanda, Etiqueta, MuestraRevision, Propuesta, Usuario
from app.models.aprendizaje import FuenteEtiqueta
from app.models.base import Rol
from app.models.propuesta import EstadoPropuesta
from app.services import aprobacion_automatica as aa
from app.services import ejemplos
from tests.conftest import login
from tests.test_asignacion import _caso, _unidad
from tests.test_asignacion_automatica import (  # noqa: F401
    _competencia,
    _direccion,
    _unidad_codice,
    cola_competencia,
)
from tests.test_b2_riesgo import encendida
from tests.test_riesgo_automatico import _Siempre


@pytest.fixture(autouse=True)
async def _competencia_encendida():
    async with encendida("competencia", "competencia_demanda"):
        yield


async def _asignar(client, d, unidad, plazo=None):
    cuerpo = {"objeto_tipo": "demanda", "objeto_id": str(d.id), "entidad_id": str(unidad.id)}
    if plazo:
        cuerpo["plazo_interno"] = plazo.isoformat()
    return await client.post("/api/asignaciones", json=cuerpo)


async def _punto(client, caso, d) -> dict:
    body = (await client.get(f"/api/casos/{caso.id}")).json()
    return next(x for x in body["demandas"] if x["id"] == str(d.id))


async def _nombrado(make_user, nombre: str, rol=Rol.analista) -> Usuario:
    u = await make_user(rol)
    async with SessionLocal() as s:
        (await s.get(Usuario, u.id)).nombre = nombre
        await s.commit()
    return u


async def _intentar(pid) -> None:
    async with SessionLocal() as s:
        assert await aa.intentar(s, await s.get(Propuesta, pid), _Siempre())  # and in the sample
        await s.commit()


async def _aplicada_por_sistema(institucion, d):
    """The competence agent's unit, applied by the system and drawn into the sample."""
    unidad = await _unidad_codice(institucion.id)
    pid = await _competencia(d, await _direccion(institucion, unidad), 0.8)
    await _intentar(pid)
    return pid, unidad


async def _fuera_por_sistema(d) -> uuid.UUID:
    """The system applies «another ministry's» to the demand (its unit, if any, stays)."""
    async with SessionLocal() as s:
        p = Propuesta(
            agente="competencia", version_prompt="prompt_v1", objeto_tipo="competencia_demanda",
            objeto_id=d.id, confianza=0.8, justificacion="Es de otro ministerio.",
            contenido={"caso_id": str(d.caso_id), "cargo_id": None, "fuera_de_competencia": True},
            estado=EstadoPropuesta.pendiente,
        )  # fmt: skip
        s.add(p)
        await s.commit()
    await _intentar(p.id)
    return p.id


async def _estado(pid):
    async with SessionLocal() as s:
        p = await s.get(Propuesta, pid)
        e = await s.scalar(select(Etiqueta).where(Etiqueta.propuesta_id == pid))
        m = await s.get(MuestraRevision, pid)
    return p, e, m


async def test_assigning_an_out_of_competence_point_clears_the_mark(
    client, make_user, institucion, cola_competencia  # noqa: F811
):  # fmt: skip
    """B2-06: a point assigned to a ministry unit is ours again: it falls due and climbs."""
    await login(client, (await make_user(Rol.analista)).email)
    caso, d, _ = await _caso(institucion)
    async with SessionLocal() as s:
        dem = await s.get(Demanda, d.id)
        dem.fuera_de_competencia, dem.ministerio_competente = True, "educacion"
        await s.commit()
    unidad = await _unidad(institucion.id)
    r = await _asignar(client, d, unidad, hoy_la_paz() + timedelta(days=5))
    assert r.status_code == 200, r.text
    async with SessionLocal() as s:
        dem = await s.get(Demanda, d.id)
    assert (dem.fuera_de_competencia, dem.ministerio_competente) == (False, None)
    punto = await _punto(client, caso, d)
    assert (punto["fuera_de_competencia"], punto["corresponde_a"]) == (False, None)
    assert punto["entidad"]["id"] == str(unidad.id)


async def test_ficha_tells_the_systems_unit_from_a_persons(
    client, make_user, institucion, cola_competencia  # noqa: F811
):  # fmt: skip
    """B2-18 (a): each demand says whether the system or a person put its unit, and who."""
    analista = await _nombrado(make_user, "Ana Asigna")
    await login(client, analista.email)

    caso, d, _ = await _caso(institucion)
    pid, _u = await _aplicada_por_sistema(institucion, d)
    punto = await _punto(client, caso, d)
    assert (punto["asignacion_origen"], punto["asignado_por"]) == ("sistema", None)
    assert punto["asignacion_propuesta_id"] == str(pid)  # Confirmar acts on it
    assert punto["asignado_at"]

    autoridad = await make_user(Rol.autoridad)  # no `validar`: nothing to confirm with
    await login(client, autoridad.email)
    assert (await _punto(client, caso, d))["asignacion_propuesta_id"] is None
    await login(client, analista.email)

    r = await client.post(f"/api/propuestas/{pid}/confirmar")
    assert r.status_code == 200, r.text
    punto = await _punto(client, caso, d)
    assert (punto["asignacion_origen"], punto["asignado_por"]) == ("persona", "Ana Asigna")
    assert punto["asignacion_propuesta_id"] is None

    # Approved in Validación by a person: theirs.
    caso2, d2, _ = await _caso(institucion)
    unidad = await _unidad_codice(institucion.id)
    revisor = await _nombrado(make_user, "Rita Revisa")
    await login(client, revisor.email)  # through the API: the audit row names the person
    pid2 = await _competencia(d2, await _direccion(institucion, unidad))
    assert (await client.post(f"/api/propuestas/{pid2}/aprobar")).status_code == 200
    await login(client, analista.email)
    punto = await _punto(client, caso2, d2)
    assert (punto["asignacion_origen"], punto["asignado_por"]) == ("persona", "Rita Revisa")

    # Assigned from the screen.
    caso3, d3, _ = await _caso(institucion)
    assert (await _asignar(client, d3, await _unidad(institucion.id))).status_code == 200
    punto = await _punto(client, caso3, d3)
    assert (punto["asignacion_origen"], punto["asignado_por"]) == ("persona", "Ana Asigna")

    # Not assigned yet: no origin.
    caso4, d4, _ = await _caso(institucion)
    punto = await _punto(client, caso4, d4)
    assert (punto["asignacion_origen"], punto["asignado_por"]) == (None, None)


async def test_a_sample_judged_right_is_validated(
    client, make_user, institucion, cola_competencia  # noqa: F811
):  # fmt: skip
    """Judged right in the sample: the reviewer's, nothing offered to confirm or correct."""
    revisor = await _nombrado(make_user, "Mara Muestra")
    await login(client, revisor.email)
    caso, d, _ = await _caso(institucion)
    pid, _u = await _aplicada_por_sistema(institucion, d)
    async with SessionLocal() as s:
        await aa.revisar_muestra(s, pid, True, await s.get(Usuario, revisor.id))
        await s.commit()
    punto = await _punto(client, caso, d)
    assert (punto["asignacion_origen"], punto["asignado_por"]) == ("persona", "Mara Muestra")
    assert punto["asignacion_propuesta_id"] is None
    assert (await _asignar(client, d, await _unidad(institucion.id))).status_code == 200
    assert (await _estado(pid))[0].estado == EstadoPropuesta.aprobada


async def test_detector_derivation_is_the_system(
    client, make_user, institucion, cola_competencia  # noqa: F811
):  # fmt: skip
    """A unit the detector set when the case was created counts as the system's."""
    await login(client, (await make_user(Rol.analista)).email)
    caso, d, _ = await _caso(institucion)
    unidad = await _unidad(institucion.id)
    async with SessionLocal() as s:
        dem = await s.get(Demanda, d.id)
        dem.entidad_responsable_id, dem.asignacion_origen = unidad.id, "derivacion"
        dem.asignado_at = hoy_la_paz()
        await s.commit()
    punto = await _punto(client, caso, d)
    assert (punto["asignacion_origen"], punto["asignado_por"]) == ("sistema", None)
    assert punto["asignacion_propuesta_id"] is None  # nothing to confirm: Corregir only


async def test_reassigning_corrects_the_systems_unit(
    client, make_user, institucion, cola_competencia  # noqa: F811
):  # fmt: skip
    """B2-18 (b): a person's reassignment turns the system's proposal `corregida` with no
    correction (the unit is in the reason), labels it wrong, answers its sample wrong, and
    teaches the agent nothing it could misread as its answer."""
    analista = await _nombrado(make_user, "Ana Corrige")
    await login(client, analista.email)
    caso, d, _ = await _caso(institucion)
    pid, _u = await _aplicada_por_sistema(institucion, d)

    otra = await _unidad(institucion.id)
    assert (await _asignar(client, d, otra)).status_code == 200
    p, e, m = await _estado(pid)
    assert (p.estado, p.revisor_id, p.correccion) == (EstadoPropuesta.corregida, analista.id, None)
    assert otra.nombre in p.motivo
    assert (e.fuente, e.correcta) == (FuenteEtiqueta.analista, False)
    assert (m.revisada, m.acierto, m.revisor_id) == (True, False, analista.id)
    async with SessionLocal() as s:
        assert await ejemplos._armar(s, p, e, institucion.id) is None
    punto = await _punto(client, caso, d)
    assert (punto["asignacion_origen"], punto["asignado_por"]) == ("persona", "Ana Corrige")


async def test_a_discrepant_proposal_is_not_the_one_in_force(
    client, make_user, institucion, cola_competencia  # noqa: F811
):  # fmt: skip
    """A later system competence that disagreed but did not move the unit is neither offered for
    Confirmar nor corrected: the one that put «Lo atiende A» is."""
    await login(client, (await make_user(Rol.analista)).email)
    caso, d, _ = await _caso(institucion)
    primera, unidad = await _aplicada_por_sistema(institucion, d)
    segunda = await _competencia(
        d, await _direccion(institucion, await _unidad_codice(institucion.id))
    )
    await _intentar(segunda)
    async with SessionLocal() as s:
        assert (await s.get(Propuesta, segunda)).contenido["discrepancia_sin_reasignar"] is True
        assert (await s.get(Demanda, d.id)).entidad_responsable_id == unidad.id
    assert (await _punto(client, caso, d))["asignacion_propuesta_id"] == str(primera)
    assert (await _asignar(client, d, await _unidad(institucion.id))).status_code == 200
    assert (await _estado(primera))[0].estado == EstadoPropuesta.corregida
    assert (await _estado(segunda))[0].estado == EstadoPropuesta.aprobada


async def test_overriding_the_systems_fuera_on_a_demand_with_a_unit(
    client, make_user, institucion, cola_competencia  # noqa: F811
):  # fmt: skip
    """B2-06 + B2-18: the system put unit A, then «another ministry's» (A stays). A person assigns
    A again: the mark goes, the «fuera» proposal, not A's, turns `corregida`, and A is the
    person's choice now (no «Aplicado por el sistema», nothing to confirm)."""
    analista = await _nombrado(make_user, "Ana Anula")
    await login(client, analista.email)
    caso, d, _ = await _caso(institucion)
    primera, unidad = await _aplicada_por_sistema(institucion, d)
    fuera = await _fuera_por_sistema(d)
    async with SessionLocal() as s:
        dem = await s.get(Demanda, d.id)
    assert dem.fuera_de_competencia is True and dem.entidad_responsable_id == unidad.id
    punto = await _punto(client, caso, d)
    assert punto["asignacion_propuesta_id"] == str(primera)  # never the «fuera» one

    r = await _asignar(client, d, unidad, hoy_la_paz() + timedelta(days=5))
    assert r.status_code == 200, r.text
    p, e, m = await _estado(fuera)
    assert (p.estado, p.correccion) == (EstadoPropuesta.corregida, None)
    assert (e.correcta, m.acierto) == (False, False)
    assert (await _estado(primera))[0].estado == EstadoPropuesta.aprobada
    async with SessionLocal() as s:
        assert (await s.get(Demanda, d.id)).fuera_de_competencia is False
    punto = await _punto(client, caso, d)
    assert (punto["asignacion_origen"], punto["asignado_por"]) == ("persona", "Ana Anula")
    assert punto["asignacion_propuesta_id"] is None


async def test_a_new_deadline_keeps_the_systems_unit(
    client, make_user, institucion, cola_competencia  # noqa: F811
):  # fmt: skip
    """Re-saving the system's unit with another deadline is no correction and no takeover: the
    mark stays «Aplicado por el sistema»; a later real reassignment still corrects it."""
    await login(client, (await make_user(Rol.analista)).email)
    caso, d, _ = await _caso(institucion)
    pid, unidad = await _aplicada_por_sistema(institucion, d)
    r = await _asignar(client, d, unidad, hoy_la_paz() + timedelta(days=9))
    assert r.status_code == 200, r.text
    punto = await _punto(client, caso, d)
    assert (punto["asignacion_origen"], punto["asignacion_propuesta_id"]) == ("sistema", str(pid))
    p, _e, m = await _estado(pid)
    assert (p.estado, m.revisada) == (EstadoPropuesta.aprobada, False)
    assert (await _asignar(client, d, await _unidad(institucion.id))).status_code == 200
    assert (await _estado(pid))[0].estado == EstadoPropuesta.corregida


async def test_a_deadline_save_still_freezes_the_unit(
    client, make_user, institucion, cola_competencia  # noqa: F811
):  # fmt: skip
    """A person's save (even of a new deadline alone) makes the unit theirs for the system: a
    later disagreeing competence does not reassign a detector's unit."""
    await login(client, (await make_user(Rol.analista)).email)
    caso, d, _ = await _caso(institucion)
    unidad = await _unidad(institucion.id)
    async with SessionLocal() as s:
        dem = await s.get(Demanda, d.id)
        dem.entidad_responsable_id, dem.asignacion_origen = unidad.id, "derivacion"
        dem.asignado_at = hoy_la_paz()
        await s.commit()
    r = await _asignar(client, d, unidad, hoy_la_paz() + timedelta(days=9))
    assert r.status_code == 200, r.text
    otra = await _unidad_codice(institucion.id)
    await _intentar(await _competencia(d, await _direccion(institucion, otra)))
    async with SessionLocal() as s:
        dem = await s.get(Demanda, d.id)
    assert (dem.entidad_responsable_id, dem.asignacion_origen) == (unidad.id, "analista")


async def test_reassigning_after_a_confirmation_keeps_the_decision(
    client, make_user, institucion, cola_competencia  # noqa: F811
):  # fmt: skip
    """Once a person confirmed the system's unit, the decision is theirs (as corregir_riesgo)."""
    analista = await make_user(Rol.analista)
    await login(client, analista.email)
    caso, d, _ = await _caso(institucion)
    pid, _u = await _aplicada_por_sistema(institucion, d)
    assert (await client.post(f"/api/propuestas/{pid}/confirmar")).status_code == 200
    assert (await _asignar(client, d, await _unidad(institucion.id))).status_code == 200
    assert (await _estado(pid))[0].estado == EstadoPropuesta.aprobada
