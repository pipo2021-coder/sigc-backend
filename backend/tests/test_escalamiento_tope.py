"""Daily reminder while a point sits at the top of the ladder (Gabinete + responsible cargo)."""

import asyncio
from datetime import date

import pytest
from sqlalchemy import select, update

from app.core.config import settings
from app.core.db import SessionLocal
from app.models import Aviso, Cargo, Caso, Demanda, Escalamiento, Respuesta
from app.models.base import Origen
from app.models.escalamiento import MotivoEscalamiento
from tests.test_escalamiento import T0, H, _avisos, _esc, _escenario, _run, _set

RECORDATORIO = "SIGC - Recordatorio"
LUNES = T0 + 120 * H  # Monday 02/11 09:05, two business days after the arrival at the top


@pytest.fixture(autouse=True)
def _sin_feriados(monkeypatch):
    """02/11/2026 is Todos Santos: the dates below only hold with no holidays configured."""
    monkeypatch.setattr(settings, "feriados", "")


async def _subir_al_tope():
    for horas in (0, 24, 48):  # arrival Friday 30/10 09:05
        await _run(T0 + horas * H)


async def _al_tope(institucion):
    esc = await _escenario(institucion)
    await _subir_al_tope()
    return esc


async def _textos(cargo_id) -> list[str]:
    async with SessionLocal() as s:
        return list(
            await s.scalars(
                select(Aviso.texto).where(
                    Aviso.cargo_id == cargo_id,
                    Aviso.canal == "email",
                    Aviso.asunto.startswith(RECORDATORIO),
                )
            )
        )


async def _demanda_extra(caso_id, numero, cargo_id):
    async with SessionLocal() as s:
        d = Demanda(
            caso_id=caso_id,
            numero=numero,
            texto=f"Obra {numero}",
            plazo=date(2026, 10, 20),
            cargo_competente_id=cargo_id,
            origen=Origen.manual,
        )
        s.add(d)
        await s.commit()
        return d


async def test_reminder_next_business_day_to_gabinete_and_responsible(institucion):
    _, d, _, vice, mini = await _al_tope(institucion)
    await _run(T0 + 72 * H)  # Saturday 31/10: nothing
    assert await _avisos(mini.id, RECORDATORIO) == 0
    conteo = await _run(LUNES)
    assert conteo["recordados"] >= 1  # other modules may leave cases at the top
    assert await _avisos(mini.id, RECORDATORIO) == 1
    assert await _avisos(vice.id, RECORDATORIO) == 1
    (esc,) = await _esc(d.id)
    assert esc.ultimo_recordatorio_at == LUNES and esc.ultimo_aviso_at == T0 + 48 * H


async def test_reminder_once_per_day_and_not_before_the_hour(institucion, monkeypatch):
    monkeypatch.setattr(settings, "escalamiento_recordatorio_hora", 9)
    _, _, _, _, mini = await _al_tope(institucion)
    await _run(LUNES.replace(hour=8, minute=30))
    assert await _avisos(mini.id, RECORDATORIO) == 0
    await _run(LUNES)
    assert await _avisos(mini.id, RECORDATORIO) == 1
    await _run(LUNES + H)
    assert await _avisos(mini.id, RECORDATORIO) == 1


async def test_reminder_groups_the_points_of_a_case(institucion):
    caso, _, dire, vice, mini = await _escenario(institucion)
    await _demanda_extra(caso.id, 2, dire.id)
    await _demanda_extra(caso.id, 3, dire.id)
    await _subir_al_tope()
    await _run(LUNES)
    assert await _avisos(mini.id, RECORDATORIO) == 1
    assert await _avisos(vice.id, RECORDATORIO) == 1
    (texto,) = await _textos(mini.id)
    assert texto.count("Punto ") == 3


async def test_reminder_splits_by_responsible_cargo(institucion):
    caso, _, _, vice, mini = await _escenario(institucion)
    async with SessionLocal() as s:
        vice2 = Cargo(
            nombre="Vice 2",
            nivel="viceministerio",
            institucion_id=institucion.id,
            activo=True,
            superior_id=mini.id,
            email="vice2@x.bo",
        )
        s.add(vice2)
        await s.flush()
        dire2 = Cargo(
            nombre="Dir 2",
            nivel="direccion",
            institucion_id=institucion.id,
            activo=True,
            superior_id=vice2.id,
            email="dir2@x.bo",
        )
        s.add(dire2)
        await s.commit()
    await _demanda_extra(caso.id, 2, dire2.id)
    await _subir_al_tope()
    await _run(LUNES)
    assert await _avisos(mini.id, RECORDATORIO) == 1
    assert await _avisos(vice.id, RECORDATORIO) == 1 and await _avisos(vice2.id, RECORDATORIO) == 1
    (texto_mini,) = await _textos(mini.id)
    (texto_vice,) = await _textos(vice.id)
    (texto_vice2,) = await _textos(vice2.id)
    assert texto_mini.count("Punto ") == 2
    assert texto_vice.count("Punto ") == 1 and "Asfaltado" in texto_vice
    assert texto_vice2.count("Punto ") == 1 and "Obra 2" in texto_vice2


async def test_reminder_skips_default_start_escalations(institucion):
    _, d, _, vice, mini = await _escenario(institucion, competente=False)
    await _set(Cargo, vice.id, por_defecto=False)
    await _set(Cargo, mini.id, por_defecto=True)
    for horas in (0, 24, 48, 120):
        await _run(T0 + horas * H)
    (esc,) = await _esc(d.id)
    assert esc.tope_desde is None and esc.ultimo_recordatorio_at is None
    assert await _avisos(mini.id, RECORDATORIO) == 0


async def test_no_reminder_in_vigilancia_or_for_events(institucion):
    caso, d, _, _, mini = await _al_tope(institucion)
    await _set(Caso, caso.id, estado="vigilancia")
    await _run(LUNES)
    assert await _avisos(mini.id, RECORDATORIO) == 0
    await _set(Caso, caso.id, estado="acuerdo")
    (esc,) = await _esc(d.id)
    await _set(Escalamiento, esc.id, objeto_tipo="evento")
    await _run(LUNES + H)
    assert await _avisos(mini.id, RECORDATORIO) == 0


async def test_no_reminder_for_a_real_media_event_escalation(institucion):
    _, d, _, _, mini = await _al_tope(institucion)
    (esc,) = await _esc(d.id)
    await _set(Escalamiento, esc.id, motivo=MotivoEscalamiento.evento_medios)  # objeto_tipo stays
    await _run(LUNES)
    assert await _avisos(mini.id, RECORDATORIO) == 0


async def test_no_reminder_on_a_holiday(institucion, monkeypatch):
    _, _, _, _, mini = await _al_tope(institucion)
    monkeypatch.setattr(settings, "feriados", "2026-11-02")
    await _run(LUNES)
    assert await _avisos(mini.id, RECORDATORIO) == 0


async def test_response_resolves_and_stops_reminders(institucion):
    _, d, _, _, mini = await _al_tope(institucion)
    await _run(LUNES)
    assert await _avisos(mini.id, RECORDATORIO) == 1
    async with SessionLocal() as s:
        s.add(
            Respuesta(
                demanda_id=d.id,
                fecha=date(2026, 11, 2),
                origen=Origen.manual,
                evaluacion={"resultado": "satisface"},
            )  # fmt: skip
        )
        await s.commit()
    await _run(LUNES + H)
    (esc,) = await _esc(d.id)
    assert esc.resuelto_at == LUNES + H
    assert await _avisos(mini.id, "SIGC - Cierre") == 1
    await _run(LUNES + 24 * H)  # Tuesday 03/11
    assert await _avisos(mini.id, RECORDATORIO) == 1


async def test_point_reaching_the_top_today_is_listed_but_does_not_trigger(institucion):
    caso, _, dire, _, mini = await _al_tope(institucion)
    await _demanda_extra(caso.id, 2, dire.id)  # opens Monday, reaches the top Wednesday 04/11
    await _run(LUNES)
    await _run(LUNES + 24 * H)
    antes = await _avisos(mini.id, RECORDATORIO)  # the first point keeps being reminded alone
    await _run(LUNES + 48 * H)
    assert await _avisos(mini.id, RECORDATORIO) == antes + 1
    assert sorted(t.count("Punto ") for t in await _textos(mini.id)) == [1, 1, 2]


async def test_case_with_only_todays_point_waits_for_the_next_business_day(institucion):
    _, d, _, _, mini = await _escenario(institucion)
    for horas in (120, 144, 168):  # opens Monday 02/11, reaches the top Wednesday 04/11
        await _run(T0 + horas * H)
    (esc,) = await _esc(d.id)
    assert esc.tope_desde == T0 + 168 * H and esc.ultimo_recordatorio_at is None
    assert await _avisos(mini.id, RECORDATORIO) == 0
    await _run(T0 + 192 * H)
    assert await _avisos(mini.id, RECORDATORIO) == 1


async def test_reminder_waits_for_a_locked_row_and_does_not_repeat(institucion):
    """Another transaction holds the case's rows and reminds the whole case; the run waits (no
    SKIP LOCKED), sees the fresh marks and sends nothing; the next run the same day neither."""
    caso, d, dire, vice, mini = await _escenario(institucion)
    await _demanda_extra(caso.id, 2, dire.id)
    await _subir_al_tope()
    async with SessionLocal() as otra:
        await otra.execute(
            select(Escalamiento).where(Escalamiento.caso_id == caso.id).with_for_update()
        )
        tarea = asyncio.create_task(_run(LUNES))
        await asyncio.sleep(1)
        assert not tarea.done()  # blocked on the lock, not skipping the rows
        await otra.execute(
            update(Escalamiento)
            .where(Escalamiento.caso_id == caso.id)
            .values(ultimo_recordatorio_at=LUNES)
        )
        await otra.commit()
    await tarea
    assert await _avisos(mini.id, RECORDATORIO) == 0
    await _run(LUNES + H)
    assert await _avisos(mini.id, RECORDATORIO) == 0
    assert await _avisos(vice.id, RECORDATORIO) == 0


async def test_inherited_escalation_keeps_the_reminder_of_the_day(institucion):
    from app.services import escalamiento as svc

    _, d, _, _, mini = await _al_tope(institucion)
    await _run(LUNES)
    assert await _avisos(mini.id, RECORDATORIO) == 1
    (previa,) = await _esc(d.id)
    async with SessionLocal() as s:
        previa = await s.get(Escalamiento, previa.id)
        nueva = await svc.abrir(
            s, caso_id=previa.caso_id, objeto_tipo="demanda", objeto_id=d.id,
            motivo=MotivoEscalamiento.respuesta_incompleta, ahora=LUNES, heredar=previa,
        )  # fmt: skip
        await svc.resolver(s, previa, LUNES, avisar=False)
        await s.commit()
    assert nueva is not None and nueva.ultimo_recordatorio_at == LUNES
    await _run(LUNES + H)
    assert await _avisos(mini.id, RECORDATORIO) == 1  # not reminded again the same day
