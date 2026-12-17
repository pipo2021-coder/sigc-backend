"""The two definitions Hoy, the report, the tablero and the room share (rulings of 12/11/2026):
what still counts as urgent (any case but a closed one) and what an active blockade is."""

import uuid
from datetime import datetime, timedelta

from sqlalchemy import func, select

from app.core.dates import LA_PAZ
from app.core.db import SessionLocal
from app.models import Caso, Demanda, Entidad, Evento
from app.models.base import Alcance, Origen, Rol
from app.models.caso import TipoOrigen
from app.services import bloqueos, consultas
from tests.test_tablero import _nuevo_caso

AHORA = datetime(2026, 11, 12, 10, 0, tzinfo=LA_PAZ)


async def _add(*rows):
    async with SessionLocal() as s:
        s.add_all(rows)
        await s.commit()


async def _caso(inst, estado="conflicto"):
    c = _nuevo_caso(inst.id, TipoOrigen.conflicto, estado, "confrontacion")
    await _add(c)
    return c


def _ev(inst, caso=None, estado="activo", tipo="bloqueo", **kw):
    return Evento(
        id=uuid.uuid4(), tipo_evento_id=tipo, estado=estado, institucion_id=inst.id,
        inicio=AHORA - timedelta(hours=2), caso_id=caso.id if caso else None,
        origen=Origen.manual, **kw,
    )  # fmt: skip


async def test_only_a_closed_case_stops_counting_as_urgent(institucion):
    estados = ("conflicto", "derivado", "vigilancia", "cerrado")
    casos = {e: await _caso(institucion, e) for e in estados}
    async with SessionLocal() as s:
        quedan = set(
            await s.scalars(
                select(Caso.estado).where(
                    Caso.id.in_([c.id for c in casos.values()]), consultas.caso_no_cerrado_sql()
                )
            )
        )
    assert quedan == {"conflicto", "derivado", "vigilancia"}  # under watch stays, closed leaves


async def test_active_blockade_is_every_measure_in_course_never_of_a_closed_case(
    institucion, make_user
):
    u = await make_user(Rol.autoridad)
    abierto, vigilado, cerrado = [
        await _caso(institucion, e) for e in ("conflicto", "vigilancia", "cerrado")
    ]
    cuenta = [
        _ev(institucion, abierto),
        _ev(institucion, abierto, "intermitente"),
        _ev(
            institucion, abierto, tipo="toma_instalaciones"
        ),  # any pressure measure, not only roads
        _ev(institucion, vigilado),
        _ev(institucion),  # without a case
    ]
    fuera = [
        _ev(institucion, cerrado),
        _ev(institucion, abierto, "anunciado"),
        _ev(institucion, abierto, "levantado"),
    ]
    await _add(*cuenta, *fuera)
    await _add(_ev(institucion, abierto, fusionado_en_id=cuenta[0].id))  # a merged duplicate
    async with SessionLocal() as s:
        ids = set(await s.scalars(select(Evento.id).where(consultas.bloqueo_activo_sql())))
        total = await consultas.bloqueos_activos(s, u)
    mios = {e.id for e in (*cuenta, *fuera)}
    assert ids & mios == {e.id for e in cuenta}
    assert total == len(cuenta)


async def test_active_blockades_count_stays_in_the_institution(institucion, make_user):
    u = await make_user(Rol.autoridad)
    otra = Entidad(nombre=f"Otra {uuid.uuid4().hex[:6]}", nivel=Alcance.nacional,
                   origen=Origen.manual)  # fmt: skip
    await _add(otra)
    await _add(_ev(institucion), _ev(otra))
    async with SessionLocal() as s:
        assert await consultas.bloqueos_activos(s, u) == 1


async def test_active_blockade_works_as_a_column_and_next_to_a_join_on_caso(institucion, make_user):
    """The liaison's scope joins Caso: the definition must not get tangled with that join."""
    unidad = Entidad(nombre=f"Unidad {uuid.uuid4().hex[:6]}", nivel=Alcance.nacional,
                     origen=Origen.manual, padre_id=institucion.id)  # fmt: skip
    await _add(unidad)
    enlace = await make_user(Rol.entidad, entidad_id=unidad.id)
    suyo, ajeno, cerrado = [
        await _caso(institucion, e) for e in ("conflicto", "conflicto", "cerrado")
    ]
    await _add(
        Demanda(caso_id=suyo.id, numero=1, texto="Punto", origen=Origen.manual,
                entidad_responsable_id=unidad.id),
        Demanda(caso_id=cerrado.id, numero=1, texto="Punto", origen=Origen.manual,
                entidad_responsable_id=unidad.id),
    )  # fmt: skip
    activo, anunciado = _ev(institucion, suyo), _ev(institucion, suyo, "anunciado")
    del_cerrado = _ev(institucion, cerrado)  # visible to the liaison, but not an active blockade
    await _add(activo, anunciado, del_cerrado, _ev(institucion, ajeno), _ev(institucion))
    async with SessionLocal() as s:
        assert await consultas.bloqueos_activos(s, enlace) == 1
        marca = consultas.bloqueo_activo_sql().label("activo")
        filas = (await s.execute(bloqueos.alcance(select(Evento.id, marca), enlace))).all()
        n = await s.scalar(select(func.count(Evento.id)).where(Evento.caso_id == suyo.id, marca))
    assert dict(filas) == {activo.id: True, anunciado.id: False, del_cerrado.id: False}
    assert n == 1


async def test_announced_measures_one_count_for_hoy_and_the_tablero(institucion, make_user):
    """Tablero review (12/11): the tablero said 2 and Hoy 3. One rule: announced, dated from a
    week ago (nobody said whether it started) to a week ahead; never merged nor of a closed case."""
    u = await make_user(Rol.autoridad)
    abierto, cerrado = await _caso(institucion), await _caso(institucion, "cerrado")

    def anun(caso, delta, **kw):
        e = _ev(institucion, caso, "anunciado", **kw)
        e.inicio = None if delta is None else AHORA + delta
        return e

    cuentan = [
        anun(abierto, timedelta(hours=40)),
        anun(abierto, timedelta(days=5)),
        anun(None, timedelta(days=-1)),  # its date passed yesterday: «¿empezó?»
    ]
    fuera = [
        anun(abierto, timedelta(days=-20)),  # too old to still be a question
        anun(abierto, timedelta(days=9)),
        anun(abierto, None),  # without a date
        anun(cerrado, timedelta(days=2)),
        _ev(institucion, abierto),  # active, not announced
    ]
    await _add(*cuentan, *fuera)
    await _add(anun(abierto, timedelta(days=3), fusionado_en_id=cuentan[0].id))
    async with SessionLocal() as s:
        ids = set(await s.scalars(select(Evento.id).where(consultas.anunciada_sql(AHORA))))
        cuenta = await consultas.anunciadas(s, u, AHORA)
    assert ids & {e.id for e in (*cuentan, *fuera)} == {e.id for e in cuentan}
    assert cuenta == {"total": 3, "pasadas": 1}


async def test_escalated_to_gabinete_keeps_a_case_under_watch(institucion, make_user):
    """Tablero review (12/11), ruling 1: what a case under watch has pending stays; only a closed
    case leaves. Hoy said 0 and the tablero 1."""
    from app.models import Cargo, Escalamiento  # noqa: PLC0415
    from app.models.escalamiento import MotivoEscalamiento  # noqa: PLC0415

    u = await make_user(Rol.autoridad)
    vigilado, cerrado = await _caso(institucion, "vigilancia"), await _caso(institucion, "cerrado")
    ministro = Cargo(id=uuid.uuid4(), nombre="Ministro", nivel="ministro", activo=True,
                     institucion_id=institucion.id)  # fmt: skip
    await _add(ministro)
    for caso in (vigilado, cerrado):
        d = Demanda(id=uuid.uuid4(), caso_id=caso.id, numero=1, texto="Punto",
                    origen=Origen.manual)  # fmt: skip
        await _add(d)
        await _add(Escalamiento(caso_id=caso.id, objeto_tipo="demanda", objeto_id=d.id,
                                motivo=MotivoEscalamiento.plazo_vencido, cargo_id=ministro.id,
                                iniciado_at=AHORA - timedelta(days=2)))  # fmt: skip
    async with SessionLocal() as s:
        assert await consultas.escalados_gabinete(s, u) == 1
