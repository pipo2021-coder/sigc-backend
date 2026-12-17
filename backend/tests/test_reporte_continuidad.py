"""The daily report keeps going: it waits for the recommender (B4-25) and survives restarts, a
failing group post or a failing institution (B4-09). Redis is faked: no Redis in the test box."""

from datetime import datetime, time

import pytest
from sqlalchemy import select

from app.core.config import settings
from app.core.dates import LA_PAZ, hoy_la_paz
from app.core.db import SessionLocal
from app.models import Alerta
from app.models.alerta import TipoAlerta
from app.models.base import Rol
from app.services import reporte_urgente


class RedisFalso:
    def __init__(self):
        self.d: dict = {}

    async def set(self, k, v, ex=None, nx=False):
        if nx and k in self.d:
            return None
        self.d[k] = v
        return True

    async def get(self, k):
        return self.d.get(k)

    async def delete(self, k):
        self.d.pop(k, None)

    async def expire(self, k, segundos):
        self.renovadas = getattr(self, "renovadas", 0) + (k in self.d)

    async def aclose(self):
        pass


@pytest.fixture
def redis_falso(monkeypatch):
    r = RedisFalso()
    monkeypatch.setattr(reporte_urgente, "_redis", lambda: r)
    return r


def _a(h, m=0):
    """Today in La Paz at h:m."""
    return datetime.combine(hoy_la_paz(), time(h, m), LA_PAZ)


async def _alertas_de(u) -> int:
    async with SessionLocal() as s:
        alertas = await s.scalars(select(Alerta).where(Alerta.tipo == TipoAlerta.reporte_urgente))
        return sum(a.destinatarios[0]["usuario_id"] == str(u.id) for a in alertas)


# ---- B4-25 -----------------------------------------------------------------------------------


async def test_report_waits_for_the_recommender_run_of_the_day(
    institucion, make_user, monkeypatch, redis_falso
):
    monkeypatch.setattr(settings, "recomendador_activo", True)
    u = await make_user(Rol.autoridad)
    await reporte_urgente.marcar_recomendador("running")
    async with SessionLocal() as s:
        await reporte_urgente.correr(s, _a(7, 5))
    assert await _alertas_de(u) == 0
    await reporte_urgente.marcar_recomendador("done")
    async with SessionLocal() as s:
        await reporte_urgente.correr(s, _a(7, 10))
    assert await _alertas_de(u) == 1


async def test_the_wait_has_an_upper_bound(
    institucion, make_user, monkeypatch, redis_falso, caplog
):
    monkeypatch.setattr(settings, "recomendador_activo", True)
    monkeypatch.setattr(settings, "reporte_urgente_hora", 7)
    monkeypatch.setattr(settings, "reporte_espera_recomendador_min", 20)
    u = await make_user(Rol.autoridad)
    await reporte_urgente.marcar_recomendador("running")
    async with SessionLocal() as s:
        await reporte_urgente.correr(s, _a(7, 20))
    assert await _alertas_de(u) == 1
    assert any("recomendador" in r.getMessage() for r in caplog.records)


async def test_no_wait_when_the_recommender_is_off(
    institucion, make_user, monkeypatch, redis_falso
):
    monkeypatch.setattr(settings, "recomendador_activo", False)
    u = await make_user(Rol.autoridad)
    await reporte_urgente.marcar_recomendador("running")
    async with SessionLocal() as s:
        await reporte_urgente.correr(s, _a(7, 0))
    assert await _alertas_de(u) == 1


async def test_recommender_daily_run_sets_and_clears_the_marker(monkeypatch, redis_falso):
    from app.agents.recomendador import agent, tasks

    vistos = []

    async def urgentes(session):
        vistos.append(set(redis_falso.d.values()))

    class Motor:
        async def dispose(self):
            pass

    monkeypatch.setattr(agent, "urgentes", urgentes)
    monkeypatch.setattr("app.core.db.engine", Motor())
    await tasks._run(None)
    assert vistos == [{"running"}] and set(redis_falso.d.values()) == {"done"}


# ---- B4-09 -----------------------------------------------------------------------------------


async def _limpiar_grupo():
    from sqlalchemy import delete

    from app.models import Auditoria

    async with SessionLocal() as s:  # earlier tests leave today's markers in the shared DB
        await s.execute(
            delete(Auditoria).where(
                Auditoria.accion.like("reporte_w%")  # every trace of the group post  # fmt: skip
            )
        )
        await s.commit()


def _grupo(monkeypatch, institucion, resultados):
    """A group whose posts answer `resultados(n)`; returns the list of attempts."""
    from app.services import reporte_grupo

    intentos: list[str] = []

    async def enviar_estado(session, texto_, claves=None, whatsapp=None):
        intentos.append(texto_)
        r = resultados(len(intentos))  # True/False, or the state itself
        return r if isinstance(r, str) else ("enviado" if r else "fallo")

    async def una(session):
        return [institucion.id]

    async def hay_grupo(session, clave="autoridades"):
        return True

    monkeypatch.setattr(reporte_grupo, "hay_grupo", hay_grupo)
    monkeypatch.setattr(reporte_grupo, "enviar_estado", enviar_estado)
    monkeypatch.setattr(reporte_urgente, "_instituciones_con_autoridad", una)
    monkeypatch.setattr(reporte_urgente.whatsapp, "configurado", lambda: True)
    return intentos


def test_report_goes_out_every_day_of_the_week_and_a_catch_up_tick_exists():
    from app.workers.celery_app import celery_app

    agenda = celery_app.conf.beat_schedule
    diario = agenda["urgente-reporte-diario"]["schedule"]
    assert diario.day_of_week == set(range(7)) and diario.day_of_month == set(range(1, 32))
    tick = agenda["urgente-reporte-reintento"]
    assert tick["task"] == "urgente.reporte_reintento"
    assert tick["schedule"].hour == set(range(7, 13)) and len(tick["schedule"].minute) == 4
    assert tick["schedule"].day_of_week == set(range(7))


async def test_failed_group_copy_is_retried_and_goes_out_once(
    institucion, make_user, monkeypatch, redis_falso
):
    await _limpiar_grupo()
    await make_user(Rol.autoridad)
    intentos = _grupo(monkeypatch, institucion, lambda n: n >= 2)  # Evolution fails once
    for hora, minuto in ((7, 0), (7, 15), (7, 30), (7, 45)):
        async with SessionLocal() as s:
            await reporte_urgente.reintento(s, _a(hora, minuto))
    assert len(intentos) == 2  # the retry went through, then never again


async def test_group_copy_gives_up_at_noon_with_a_trace(
    institucion, make_user, monkeypatch, redis_falso, caplog
):
    from app.models import Auditoria
    from app.services import salud

    await _limpiar_grupo()
    u = await make_user(Rol.autoridad)
    intentos = _grupo(monkeypatch, institucion, lambda n: False)
    registros = []
    monkeypatch.setattr(salud, "registrar", lambda *a: registros.append(a))
    for _ in range(2):
        async with SessionLocal() as s:
            await reporte_urgente.reintento(s, _a(12, 5))
    assert intentos == [] and await _alertas_de(u) == 0  # nothing is generated or sent after noon
    async with SessionLocal() as s:
        trazas = (
            await s.scalars(select(Auditoria).where(Auditoria.accion == "reporte_wa_omitido"))
        ).all()
    assert len(trazas) == 1  # once, not on every tick
    assert registros and registros[0][:2] == ("reporte_diario", False)
    assert any("mediodía" in r.getMessage() for r in caplog.records)


async def test_catch_up_tick_sends_a_report_a_restart_lost(
    institucion, make_user, monkeypatch, redis_falso
):
    u = await make_user(Rol.autoridad)
    async with SessionLocal() as s:
        await reporte_urgente.reintento(s, _a(6, 30))  # before the report hour: nothing
    assert await _alertas_de(u) == 0
    for minuto in (35, 50):  # beat was down at 07:00; the tick finds the day without report
        async with SessionLocal() as s:
            await reporte_urgente.reintento(s, _a(7, minuto))
    assert await _alertas_de(u) == 1  # and a second tick does not duplicate it


async def test_a_failing_institution_is_visible_and_retried_by_the_tick(
    institucion, make_user, monkeypatch, redis_falso
):
    await _limpiar_grupo()
    from app.services import salud

    async with SessionLocal() as s:  # earlier tests leave reports dropped today (B6-02) behind
        for a in await s.scalars(select(Alerta).where(Alerta.tipo == TipoAlerta.reporte_urgente)):
            if a.destinatarios[0].get("no_enviado"):
                await s.delete(a)
        await s.commit()
    u = await make_user(Rol.autoridad)
    real = reporte_urgente._lista

    async def rota(session, inst):
        raise RuntimeError("boom")

    registros = []
    monkeypatch.setattr(salud, "registrar", lambda *a: registros.append(a))
    monkeypatch.setattr(reporte_urgente, "_lista", rota)
    async with SessionLocal() as s:
        await reporte_urgente.reintento(s, _a(7, 5))
    assert await _alertas_de(u) == 0
    sistema, ok, _, error = registros[-1]
    assert (sistema, ok) == ("reporte_diario", False) and "no salió hoy" in error
    monkeypatch.setattr(reporte_urgente, "_lista", real)
    async with SessionLocal() as s:
        await reporte_urgente.reintento(s, _a(7, 20))
    assert await _alertas_de(u) == 1 and registros[-1][:2] == ("reporte_diario", True)


def test_integrations_screen_lists_the_daily_report():
    from app.services import salud

    clave, etiqueta, configurado = next(x for x in salud.SISTEMAS if x[0] == "reporte_diario")
    assert "Reporte diario" in etiqueta and configurado() is True


# ---- review round (12/11) --------------------------------------------------------------------


async def _trazas(accion: str) -> int:
    from app.models import Auditoria

    async with SessionLocal() as s:
        return len((await s.scalars(select(Auditoria).where(Auditoria.accion == accion))).all())


async def test_uncertain_group_post_is_never_sent_twice(
    institucion, make_user, monkeypatch, redis_falso
):
    """Review 2: Evolution took the message and answered late (timeout, 5xx): it may be in the
    group already, so at most once — no retry, and Integraciones says so."""
    from app.services import salud

    await _limpiar_grupo()
    await make_user(Rol.autoridad)
    intentos = _grupo(monkeypatch, institucion, lambda n: "incierto")
    registros = []
    monkeypatch.setattr(salud, "registrar", lambda *a: registros.append(a))
    for minuto in (0, 15, 30):
        async with SessionLocal() as s:
            await reporte_urgente.reintento(s, _a(7, minuto))
    assert len(intentos) == 1
    assert await _trazas("reporte_wa_incierto") == 1 and await _trazas("reporte_whatsapp") == 0
    assert registros[-1][:2] == ("reporte_diario", False) and "sin confirmar" in registros[-1][3]


async def test_attempt_a_dead_worker_left_open_is_not_retried(
    institucion, make_user, monkeypatch, redis_falso
):
    """Review 2: the attempt is written down before sending; if the worker dies before the
    outcome is, the next tick cannot know whether it went out."""
    await _limpiar_grupo()
    await make_user(Rol.autoridad)

    def muere(n):
        raise RuntimeError("worker killed after the request left")

    intentos = _grupo(monkeypatch, institucion, muere)
    for minuto in (0, 15, 30):
        async with SessionLocal() as s:
            await reporte_urgente.reintento(s, _a(7, minuto))
    assert len(intentos) == 1 and await _trazas("reporte_wa_intento") == 1
    assert await _trazas("reporte_wa_incierto") == 1


async def test_clear_failures_are_retried_and_each_attempt_is_closed(
    institucion, make_user, monkeypatch, redis_falso
):
    await _limpiar_grupo()
    await make_user(Rol.autoridad)
    intentos = _grupo(monkeypatch, institucion, lambda n: n >= 3)  # refused twice, then through
    for minuto in (0, 15, 30, 45):
        async with SessionLocal() as s:
            await reporte_urgente.reintento(s, _a(7, minuto))
    assert len(intentos) == 3
    assert (await _trazas("reporte_wa_intento"), await _trazas("reporte_wa_fallo")) == (3, 2)
    assert await _trazas("reporte_whatsapp") == 1 and await _trazas("reporte_wa_incierto") == 0


async def test_group_send_tells_a_clear_failure_from_an_uncertain_one(jids_de_grupos):
    import httpx

    from app.integrations.whatsapp import WhatsApp
    from app.services import reporte_grupo

    def con(manejador):
        return WhatsApp(transport=httpx.MockTransport(manejador))

    def rechaza(request):
        raise httpx.ConnectError("refused", request=request)

    def tarda(request):
        raise httpx.ReadTimeout("late", request=request)

    casos = [
        (lambda r: httpx.Response(201, json={}), "enviado"),
        (rechaza, "fallo"),  # never left: safe to retry
        (lambda r: httpx.Response(400, json={}), "fallo"),  # refused before queueing
        (tarda, "incierto"),  # left, no answer in time
        (lambda r: httpx.Response(502, json={}), "incierto"),  # may have been queued
    ]
    async with SessionLocal() as s:
        for manejador, esperado in casos:
            assert await reporte_grupo.enviar_estado(s, "hola", whatsapp=con(manejador)) == esperado
        assert await reporte_grupo.enviar(s, "hola", whatsapp=con(casos[3][0])) is False


async def test_lock_belongs_to_the_run_that_took_it(redis_falso):
    """Review 6: a long run lost the lock by expiry and then deleted the next run's lock."""
    ficha = await reporte_urgente._tomar_lock()
    assert ficha and await reporte_urgente._tomar_lock() is None  # busy
    await reporte_urgente._renovar_lock(ficha)
    assert redis_falso.renovadas == 1
    redis_falso.d[reporte_urgente._LOCK] = "otra-corrida"  # ours expired; another run took it
    await reporte_urgente._renovar_lock(ficha)
    await reporte_urgente._soltar_lock(ficha)
    assert redis_falso.d[reporte_urgente._LOCK] == "otra-corrida" and redis_falso.renovadas == 1
    await reporte_urgente._soltar_lock("otra-corrida")
    assert reporte_urgente._LOCK not in redis_falso.d


async def test_report_also_waits_for_a_recommender_that_has_not_started(
    institucion, make_user, monkeypatch, redis_falso
):
    """Review 7: no marker yet meant «finished»; with the recommender on it means «not yet»."""
    monkeypatch.setattr(settings, "recomendador_activo", True)
    monkeypatch.setattr(settings, "reporte_urgente_hora", 7)
    monkeypatch.setattr(settings, "reporte_espera_recomendador_min", 20)
    u = await make_user(Rol.autoridad)
    async with SessionLocal() as s:
        await reporte_urgente.correr(s, _a(7, 0))
    assert await _alertas_de(u) == 0
    async with SessionLocal() as s:
        await reporte_urgente.correr(s, _a(7, 20))  # the bound: out with what there is
    assert await _alertas_de(u) == 1


async def test_after_noon_integraciones_stops_promising_a_retry(
    institucion, make_user, monkeypatch, redis_falso
):
    """Review 10: reports that never got built kept reading «se reintenta» all afternoon."""
    await _limpiar_grupo()
    from app.services import salud

    await make_user(Rol.autoridad)
    registros = []
    monkeypatch.setattr(salud, "registrar", lambda *a: registros.append(a))
    async with SessionLocal() as s:
        await reporte_urgente.reintento(s, _a(12, 5))
    sistema, ok, _, error = registros[-1]
    assert (sistema, ok) == ("reporte_diario", False)
    assert "no salió hoy" in error and "ya no se reintenta" in error


async def test_whatsapp_not_configured_is_written_down_once_a_day(
    institucion, make_user, monkeypatch, redis_falso
):
    """Second review pass (c): a group id without Evolution wrote an attempt and a failure on
    every tick, some forty rows a day."""
    from app.services import reporte_grupo

    await _limpiar_grupo()
    await make_user(Rol.autoridad)

    async def una(session):
        return [institucion.id]

    llamadas = []

    async def enviar_estado(session, texto_, claves=None, whatsapp=None):
        llamadas.append(texto_)
        return "fallo"

    async def hay_grupo(session, clave="autoridades"):
        return True

    monkeypatch.setattr(reporte_grupo, "hay_grupo", hay_grupo)
    monkeypatch.setattr(settings, "evolution_api_url", "")
    monkeypatch.setattr(reporte_urgente, "_instituciones_con_autoridad", una)
    monkeypatch.setattr(reporte_grupo, "enviar_estado", enviar_estado)
    for minuto in (0, 15, 30, 45):
        async with SessionLocal() as s:
            await reporte_urgente.reintento(s, _a(7, minuto))
    assert llamadas == []  # nothing to send with: not even tried
    assert await _trazas("reporte_wa_sinconfig") == 1
    assert (await _trazas("reporte_wa_intento"), await _trazas("reporte_wa_fallo")) == (0, 0)
