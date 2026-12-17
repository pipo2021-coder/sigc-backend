from datetime import date, datetime, timedelta

from sqlalchemy import update

from app.api.casos import _bloque_riesgo
from app.core.dates import LA_PAZ
from app.core.db import SessionLocal
from app.models import Caso, Propuesta
from app.models.base import Rol
from app.models.historial import RiesgoHistorial
from app.models.propuesta import EstadoPropuesta
from tests.test_riesgo_caso import _caso, _contenido, _proponer


async def _bloque(caso_id, user):
    async with SessionLocal() as s:
        c = await s.get(Caso, caso_id, populate_existing=True)
        return await _bloque_riesgo(s, c, user)


async def test_block_for_formula_case(institucion, make_user):
    caso = await _caso(institucion)
    hoy = date.today()
    async with SessionLocal() as s:
        s.add_all(
            RiesgoHistorial(caso_id=caso.id, fecha=hoy - timedelta(days=i), riesgo=0.2)
            for i in range(35)
        )
        await s.commit()
    b = await _bloque(caso.id, await make_user())
    assert b["estado"] == "formula" and b["provisional"] is False
    assert b["nivel"] == "bajo" and b["calculado"] == 0.2  # old keys kept
    assert b["propuesta_id"] is None and b["inicio_agente"] is None
    assert b["subidas"] == [] and b["razones"] == []
    assert len(b["historial"]) == 30 and b["historial"][-1]["fecha"] == hoy.isoformat()
    assert b["historial"][0]["fecha"] < b["historial"][-1]["fecha"]


async def test_block_pending_shows_subidas_in_plain_text(institucion, make_user):
    caso = await _caso(institucion)
    c1 = _contenido("medio", 0.37)
    c1["puntos"].update(medida_presion=1, violencia=1)
    p1 = await _proponer(caso, "medio", 0.37)
    async with SessionLocal() as s:
        await s.execute(
            update(Propuesta)
            .where(Propuesta.id == p1.id)
            .values(contenido=c1, estado=EstadoPropuesta.aprobada)
        )
        await s.commit()
    p2 = await _proponer(caso, "alto", 0.62)  # medida_presion 1 -> 3; violencia unchanged
    analista, lector = await make_user(), await make_user(Rol.autoridad)
    b = await _bloque(caso.id, analista)
    assert b["estado"] == "propuesto" and b["propuesta_id"] == str(p2.id)
    assert b["inicio_agente"] is not None
    (s0,) = b["subidas"]
    assert s0["cita"] == "Cita de medida_presion" and s0["texto"] == "Razón de medida_presion."
    assert s0["fecha"]
    razones = b["razones"]
    assert len(razones) == 4 and razones[0]["texto"] == "Razón de medida_presion."
    assert all(set(r) == {"texto", "cita"} for r in razones)
    assert (await _bloque(caso.id, lector))["propuesta_id"] is None


async def test_manual_overrides_level(institucion, make_user):
    caso = await _caso(institucion)
    await _proponer(caso, "bajo", 0.1)
    async with SessionLocal() as s:
        await s.execute(update(Caso).where(Caso.id == caso.id).values(riesgo_manual=0.9))
        await s.commit()
    b = await _bloque(caso.id, await make_user())
    assert b["estado"] == "manual" and b["nivel"] == "critico"


async def _fechar(p, cuando):
    async with SessionLocal() as s:
        await s.execute(update(Propuesta).where(Propuesta.id == p.id).values(created_at=cuando))
        await s.commit()


async def test_subidas_compare_against_replaced_proposal_in_la_paz_time(institucion, make_user):
    caso = await _caso(institucion)
    c1 = _contenido("medio", 0.37)
    c1["puntos"].update(medida_presion=1)
    p1 = await _proponer(caso, "medio", 0.37)
    async with SessionLocal() as s:  # p1 was pending, a newer evaluation replaced it
        await s.execute(
            update(Propuesta)
            .where(Propuesta.id == p1.id)
            .values(contenido=c1, estado=EstadoPropuesta.reemplazada)
        )
        await s.commit()
    await _fechar(p1, datetime(2026, 10, 26, 12, 0, tzinfo=LA_PAZ))
    p2 = await _proponer(caso, "alto", 0.62)  # medida_presion 1 -> 3
    await _fechar(p2, datetime(2026, 10, 27, 21, 0, tzinfo=LA_PAZ))  # 01:00 UTC on the 28th
    b = await _bloque(caso.id, await make_user())
    (s0,) = b["subidas"]
    assert s0["texto"] == "Razón de medida_presion."
    assert s0["fecha"].startswith("2026-10-27T21:00") and s0["fecha"].endswith("-04:00")
    assert b["inicio_agente"].startswith("2026-10-26T12:00")


async def test_provisional_only_while_proposed(institucion, make_user):
    caso = await _caso(institucion)
    p = await _proponer(caso)
    c = _contenido()
    c["calculo"]["provisional"] = True
    async with SessionLocal() as s:
        await s.execute(update(Propuesta).where(Propuesta.id == p.id).values(contenido=c))
        await s.commit()
    user = await make_user()
    assert (await _bloque(caso.id, user))["provisional"] is True
    async with SessionLocal() as s:
        await s.execute(update(Caso).where(Caso.id == caso.id).values(riesgo_estado="validado"))
        await s.commit()
    assert (await _bloque(caso.id, user))["provisional"] is False
    async with SessionLocal() as s:
        await s.execute(
            update(Caso)
            .where(Caso.id == caso.id)
            .values(riesgo_estado="propuesto", riesgo_manual=0.9)
        )
        await s.commit()
    assert (await _bloque(caso.id, user))["provisional"] is False


async def test_a_new_case_says_the_risk_is_being_calculated(institucion, make_user):
    # Álvaro 05/11/2026: right after approving, the ficha showed the formula's "alto" with no
    # reasons until the agent's reading arrived seconds later.
    caso = await _caso(institucion)
    user = await make_user()
    assert (await _bloque(caso.id, user))["calculando"] is True
    await _proponer(caso, "medio", 0.37)
    assert (await _bloque(caso.id, user))["calculando"] is False


async def test_an_old_formula_case_is_not_waiting_for_anything(institucion, make_user):
    caso = await _caso(institucion)
    async with SessionLocal() as s:
        await s.execute(
            update(Caso)
            .where(Caso.id == caso.id)
            .values(created_at=datetime.now(LA_PAZ) - timedelta(hours=2))
        )
        await s.commit()
    assert (await _bloque(caso.id, await make_user()))["calculando"] is False


async def test_a_closed_case_is_not_waiting_for_the_risk_agent(institucion, make_user):
    # B2-08: the agents skip closed cases, so a new case closed before its first reading would
    # show «Calculando el riesgo» forever.
    caso = await _caso(institucion)
    async with SessionLocal() as s:
        await s.execute(update(Caso).where(Caso.id == caso.id).values(estado="cerrado"))
        await s.commit()
    assert (await _bloque(caso.id, await make_user()))["calculando"] is False
