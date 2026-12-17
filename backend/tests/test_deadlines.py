import uuid
from datetime import date, timedelta

import pytest
from sqlalchemy import select

from app.agents.deadlines.agent import evaluar, run
from app.core.db import SessionLocal
from app.models import Acuerdo, Alerta, Caso, Compromiso, Demanda, Entidad, RiesgoHistorial
from app.models.alerta import TipoAlerta
from app.models.base import Alcance, Origen, Rol
from app.models.caso import TipoOrigen
from app.models.demanda import EstadoCompromiso, EstadoDemanda
from tests.conftest import codigo_caso

HOY = date(2026, 3, 10)


@pytest.mark.parametrize(
    ("plazo", "esperado"),
    [
        (None, None),
        (date(2026, 3, 16), None),  # 6 days left: still in time
        (date(2026, 3, 15), TipoAlerta.por_vencer),  # 5 days left
        (date(2026, 3, 10), TipoAlerta.por_vencer),  # due today
        (date(2026, 3, 9), TipoAlerta.vencido),
    ],
)
def test_deadline_rule(plazo, esperado):
    assert evaluar(plazo, HOY, dias_aviso=5) == esperado


async def _caso(session, institucion_id, responsable_id):
    caso = Caso(
        id=uuid.uuid4(),
        codigo=codigo_caso(),
        tipo_origen=TipoOrigen.acuerdo,
        titulo="Caso de prueba de plazos",
        estado="acuerdo",
        alcance=Alcance.nacional,
        institucion_propietaria_id=institucion_id,
        origen=Origen.manual,
    )
    vencida = Demanda(
        id=uuid.uuid4(),
        caso_id=caso.id,
        numero=1,
        texto="Vencida y pendiente",
        plazo=HOY - timedelta(days=3),
        entidad_responsable_id=responsable_id,
        origen=Origen.manual,
    )
    atendida = Demanda(
        caso_id=caso.id,
        numero=2,
        texto="Vencida pero ya atendida",
        plazo=HOY - timedelta(days=3),
        estado=EstadoDemanda.cumplida,
        entidad_responsable_id=responsable_id,
        origen=Origen.manual,
    )
    acuerdo = Acuerdo(id=uuid.uuid4(), caso_id=caso.id, origen=Origen.manual)
    por_vencer = Compromiso(
        id=uuid.uuid4(),
        acuerdo_id=acuerdo.id,
        texto="Vence en dos días",
        fecha_limite=HOY + timedelta(days=2),
        entidad_responsable_id=responsable_id,
        origen=Origen.manual,
    )
    cumplido = Compromiso(
        acuerdo_id=acuerdo.id,
        texto="Ya cumplido",
        fecha_limite=HOY - timedelta(days=1),
        estado=EstadoCompromiso.cumplido,
        origen=Origen.manual,
    )
    session.add_all([caso, vencida, atendida, acuerdo, por_vencer, cumplido])
    await session.commit()
    return vencida, por_vencer


async def test_alerts_once_per_deadline_for_responsible_entity_and_analysts(institucion, make_user):
    async with SessionLocal() as session:
        responsable = Entidad(
            nombre=f"Entidad responsable {uuid.uuid4().hex[:4]}",
            nivel=Alcance.nacional,
            origen=Origen.manual,
        )
        session.add(responsable)
        await session.commit()
    de_la_entidad = await make_user(Rol.entidad, entidad_id=responsable.id)
    async with SessionLocal() as session:
        otra = Entidad(nombre="Otra institución", nivel=Alcance.nacional, origen=Origen.manual)
        session.add(otra)
        await session.commit()
    # Same responsible entity, but the user belongs to another institution: never alerted.
    de_otra_institucion = await make_user(
        Rol.entidad, entidad_id=responsable.id, institucion_id=otra.id
    )
    analista = await make_user(Rol.analista)
    consulta = await make_user(Rol.consulta)

    async def alertas_del_caso(session):
        filas = await session.scalars(select(Alerta).where(Alerta.objeto_id.in_(ids)))
        return sorted((a.objeto_id == vencida.id, a.tipo.value) for a in filas)

    async with SessionLocal() as session:
        vencida, por_vencer = await _caso(session, institucion.id, responsable.id)
        ids = [vencida.id, por_vencer.id]
        await run(session, hoy=HOY)
        await run(session, hoy=HOY)
        tras_dos_corridas = await alertas_del_caso(session)
        de_vencida = await session.scalar(select(Alerta).where(Alerta.objeto_id == vencida.id))

    # Exactly one alert per pending deadline; finished items and reruns add nothing.
    assert tras_dos_corridas == [(False, "por_vencer"), (True, "vencido")]
    destinatarios = {d["usuario_id"] for d in de_vencida.destinatarios}
    assert destinatarios == {str(de_la_entidad.id), str(analista.id)}
    assert str(consulta.id) not in destinatarios
    assert str(de_otra_institucion.id) not in destinatarios

    # Once the commitment's date passes it escalates to a new "vencido" alert.
    async with SessionLocal() as session:
        await run(session, hoy=HOY + timedelta(days=3))
        assert await alertas_del_caso(session) == [
            (False, "por_vencer"),
            (False, "vencido"),
            (True, "vencido"),
        ]


async def test_vencido_avisa_al_enlace_de_la_unidad_padre(institucion, make_user):
    async with SessionLocal() as session:
        abuela = Entidad(
            nombre=f"Abuela {uuid.uuid4().hex[:4]}", nivel=Alcance.nacional, origen=Origen.manual
        )
        session.add(abuela)
        await session.flush()
        padre = Entidad(
            nombre=f"Padre {uuid.uuid4().hex[:4]}",
            nivel=Alcance.nacional,
            origen=Origen.manual,
            padre_id=abuela.id,
        )
        session.add(padre)
        await session.flush()
        hija = Entidad(
            nombre=f"Hija {uuid.uuid4().hex[:4]}",
            nivel=Alcance.nacional,
            origen=Origen.manual,
            padre_id=padre.id,
        )
        session.add(hija)
        await session.commit()
    del_padre = await make_user(Rol.entidad, entidad_id=padre.id)
    de_la_abuela = await make_user(Rol.entidad, entidad_id=abuela.id)
    inactivo = await make_user(Rol.entidad, entidad_id=padre.id, activo=False)

    async with SessionLocal() as session:
        vencida, _ = await _caso(session, institucion.id, hija.id)
        await run(session, hoy=HOY)
        alerta = await session.scalar(select(Alerta).where(Alerta.objeto_id == vencida.id))

    destinatarios = {d["usuario_id"] for d in alerta.destinatarios}
    assert str(del_padre.id) in destinatarios
    assert str(de_la_abuela.id) not in destinatarios
    assert str(inactivo.id) not in destinatarios


async def test_daily_run_writes_risk_snapshot(institucion):
    async with SessionLocal() as session:
        vencida, _ = await _caso(session, institucion.id, None)
        await run(session, hoy=HOY)
        filas = list(
            await session.scalars(
                select(RiesgoHistorial).where(RiesgoHistorial.caso_id == vencida.caso_id)
            )
        )
    assert [f.fecha for f in filas] == [HOY]


async def test_pendings_of_a_closed_case_raise_no_deadline_alert(institucion, make_user):
    """Review 12 (ruling 1, «todo Vencidos»): a closed case's point no longer warns by mail or
    in the group; one under watch still does."""
    await make_user(Rol.analista)
    async with SessionLocal() as session:
        de_cerrado, _ = await _caso(session, institucion.id, None)
        de_vigilado, _ = await _caso(session, institucion.id, None)
        (await session.get(Caso, de_cerrado.caso_id)).estado = "cerrado"
        (await session.get(Caso, de_vigilado.caso_id)).estado = "vigilancia"
        await session.commit()
        await run(session, HOY)
        avisadas = set(
            await session.scalars(
                select(Alerta.objeto_id).where(
                    Alerta.objeto_id.in_([de_cerrado.id, de_vigilado.id]),
                    Alerta.tipo == TipoAlerta.vencido,
                )
            )
        )
    assert avisadas == {de_vigilado.id}
