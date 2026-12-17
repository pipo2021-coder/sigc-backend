import uuid
from datetime import datetime, time, timedelta

from app.core.dates import LA_PAZ
from app.core.db import SessionLocal
from app.models import (
    Acuerdo,
    Cargo,
    Compromiso,
    Entidad,
    Escalamiento,
    Municipio,
    RecomendacionCaso,
    Respuesta,
)
from app.models.base import Alcance, Origen, Rol
from app.models.escalamiento import MotivoEscalamiento
from app.services import dashboard_hoy
from tests.conftest import login
from tests.test_asignacion import _unidad
from tests.test_recomendaciones_api import CONTENIDO
from tests.test_urgencias import AHORA, HOY, _add, _caso, _dem, _ev


async def _armar(user):
    async with SessionLocal() as s:
        return await dashboard_hoy.armar(s, user, AHORA)


async def test_bloqueos_tiles_active_personas_durations_and_announced(institucion, make_user):
    u = await make_user(Rol.autoridad)
    caso = await _caso(institucion)
    largo = _ev(institucion, caso, inicio=AHORA - timedelta(hours=30),
                personas_estimadas=300, tramo_texto="A – B")  # fmt: skip
    await _add(
        largo,
        _ev(institucion, caso, inicio=AHORA - timedelta(hours=2)),
        _ev(institucion, caso, estado="anunciado", inicio=AHORA + timedelta(days=3)),
        _ev(institucion, caso, estado="anunciado", inicio=AHORA + timedelta(days=12)),
    )
    b = (await _armar(u))["bloqueos"]
    assert b["activos"] == 2 and b["personas"] == 300
    assert b["horas_promedio"] == 16.0
    assert b["mas_largo"] == {"texto": "A – B", "horas": 30.0}
    assert b["anunciados_7"] == 1
    assert [d["id"] for d in b["duraciones"]][0] == str(largo.id)
    assert b["proyectos"] == 0 and b["proyectos_monto"] == 0.0


async def test_bloqueos_empty_has_no_averages(institucion, make_user):
    b = (await _armar(await make_user(Rol.autoridad)))["bloqueos"]
    assert b["activos"] == 0 and b["personas"] is None
    assert b["horas_promedio"] is None and b["mas_largo"] is None
    assert b["levantados_horas_promedio"] is None and b["duraciones"] == []


async def test_activos_ayer_counts_those_active_at_end_of_yesterday(institucion, make_user):
    u = await make_user(Rol.autoridad)
    caso = await _caso(institucion)
    await _add(
        _ev(institucion, caso, inicio=AHORA - timedelta(hours=30)),
        _ev(institucion, caso, inicio=AHORA - timedelta(hours=2)),
        _ev(institucion, caso, estado="levantado", inicio=AHORA - timedelta(days=5),
            fin=AHORA - timedelta(days=3)),
    )  # fmt: skip
    b = (await _armar(u))["bloqueos"]
    assert b["activos"] == 2 and b["activos_ayer"] == 1


async def test_levantados_semana_and_average_hours(institucion, make_user):
    u = await make_user(Rol.autoridad)
    caso = await _caso(institucion)
    lunes = HOY - timedelta(days=HOY.weekday())
    await _add(
        _ev(institucion, caso, estado="levantado",
            inicio=datetime.combine(lunes, time(0, 30), LA_PAZ),
            fin=datetime.combine(lunes, time(14, 30), LA_PAZ)),
        _ev(institucion, caso, estado="levantado", inicio=AHORA - timedelta(days=12),
            fin=AHORA - timedelta(days=10)),
    )  # fmt: skip
    b = (await _armar(u))["bloqueos"]
    assert b["levantados_semana"] == 1 and b["levantados_horas_promedio"] == 14.0


async def test_por_departamento_uses_municipio_catalog(institucion, make_user):
    u = await make_user(Rol.autoridad)
    caso = await _caso(institucion)
    ine = "T" + uuid.uuid4().hex[:5]
    await _add(
        Municipio(codigo_ine=ine, nombre="Prueba", departamento="Potosí"),
    )
    await _add(
        _ev(institucion, caso, inicio=AHORA - timedelta(hours=5), municipio_ine=ine),
        _ev(institucion, caso, estado="levantado", inicio=AHORA - timedelta(days=11),
            fin=AHORA - timedelta(days=10), municipio_ine=ine),
        _ev(institucion, caso, estado="levantado", inicio=AHORA - timedelta(days=40),
            fin=AHORA - timedelta(days=39), municipio_ine=ine),
    )  # fmt: skip
    deps = (await _armar(u))["bloqueos"]["por_departamento"]
    assert [d for d in deps if d["departamento"] == "Potosí"] == [
        {"departamento": "Potosí", "activos": 1, "levantados": 1}
    ]


async def test_other_institution_events_are_invisible(institucion, make_user):
    u = await make_user(Rol.autoridad)
    otra = Entidad(
        nombre=f"Otra {uuid.uuid4().hex[:6]}", nivel=Alcance.nacional, origen=Origen.manual
    )
    await _add(otra)
    caso = await _caso(otra)
    await _add(_ev(otra, caso, inicio=AHORA - timedelta(hours=1)))
    b = (await _armar(u))["bloqueos"]
    assert b["activos"] == 0 and b["por_departamento"] == []


async def test_endpoint_roles(client, institucion, make_user):
    unidad = await _unidad(None)
    for rol, code in ((Rol.autoridad, 200), (Rol.analista, 200), (Rol.admin, 200),
                      (Rol.entidad, 403), (Rol.consulta, 403)):  # fmt: skip
        extra = {"entidad_id": unidad.id} if rol == Rol.entidad else {}
        user = await make_user(rol, **extra)
        await login(client, user.email)
        r = await client.get("/api/urgente/tablero")
        assert r.status_code == code
        if code == 200:
            d = r.json()
            # B4-28: no block that no screen draws (the old resumen, the top-risk rows, the
            # cards the agenda already carries)
            assert set(d) == {"hasta", "frase", "bloqueos", "casos", "plazos", "ayer",
                              "observacion"}  # fmt: skip
            assert not {"activos_items", "anunciados"} & set(d["bloqueos"])
            assert "top_riesgo" not in d["casos"]


async def _tocar(caso, **cols):
    async with SessionLocal() as s:
        row = await s.get(type(caso), caso.id)
        for k, v in cols.items():
            setattr(row, k, v)
        await s.commit()


async def test_casos_tiles(institucion, make_user):
    u = await make_user(Rol.autoridad)
    vieja = await _caso(institucion, estado="en_atencion")
    await _tocar(vieja, fase="latente", created_at=AHORA - timedelta(days=10))
    conflicto = await _caso(institucion)
    # the same weekday of the week before: the span the week in course is compared with (B4-17)
    await _tocar(conflicto, fase="latente", created_at=AHORA - timedelta(days=7))
    alta = await _caso(institucion, estado="en_atencion")
    await _tocar(alta, riesgo_calculado=0.9)
    reciente = await _caso(institucion, estado="cerrado")
    await _tocar(reciente, updated_at=AHORA - timedelta(days=5))
    await _add(Acuerdo(caso_id=reciente.id, origen=Origen.manual))
    antiguo = await _caso(institucion, estado="cerrado")
    await _tocar(antiguo, updated_at=AHORA - timedelta(days=60))
    c = (await _armar(u))["casos"]
    assert c["activos"] == 3 and c["en_conflicto"] >= 1 and c["riesgo_alto"] == 1
    assert c["cerrados_30"] == 1 and c["cerrados_30_con_acta"] == 1
    assert isinstance(c["edad_promedio_dias"], int) and c["edad_promedio_dias"] >= 0
    assert c["nuevos_semana_anterior"] == 1


async def test_casos_empty_has_no_average(institucion, make_user):
    c = (await _armar(await make_user(Rol.autoridad)))["casos"]
    assert c["activos"] == 0 and c["edad_promedio_dias"] is None


async def test_plazos_escalados_gabinete(institucion, make_user, monkeypatch):
    from app.core.config import settings  # noqa: PLC0415

    monkeypatch.setattr(settings, "recomendador_activo", True)  # the cached title shows only on
    u = await make_user(Rol.autoridad)
    caso = await _caso(institucion)
    await _tocar(caso, riesgo_calculado=0.9)
    gab = Cargo(nombre="Jefatura de Gabinete", nivel="gabinete", institucion_id=institucion.id,
                activo=True, unidad="Gabinete", titular_nombre="Ana")  # fmt: skip
    dem = _dem(caso, HOY - timedelta(days=9))
    await _add(
        gab,
        dem,
        RecomendacionCaso(caso_id=caso.id, huella="h", version_prompt="v1",
                          contenido=CONTENIDO, decision_confirmada_at=AHORA),
    )  # fmt: skip
    tope = AHORA - timedelta(days=2)
    await _add(Escalamiento(caso_id=caso.id, objeto_tipo="demanda", objeto_id=dem.id,
                            motivo=MotivoEscalamiento.plazo_vencido, cargo_id=gab.id,
                            iniciado_at=tope - timedelta(days=3), tope_desde=tope))  # fmt: skip
    d = await _armar(u)
    p = d["plazos"]
    assert "decisiones" not in p and "decision_mas_vieja_dias" not in p
    assert p["escalados_gabinete"] == 1 and p["escalado_mas_viejo_dias"] == 2
    assert "resumen" not in d


async def test_two_escalated_points_of_one_case_count_once(institucion, make_user):
    u = await make_user(Rol.autoridad)
    caso = await _caso(institucion, titulo="Botadero de Montero")
    gab = Cargo(nombre="Jefatura de Gabinete", nivel="gabinete", institucion_id=institucion.id,
                activo=True, unidad="Gabinete", titular_nombre="Ana")  # fmt: skip
    d1, d2 = _dem(caso, HOY - timedelta(days=9), 1), _dem(caso, HOY - timedelta(days=9), 2)
    await _add(gab, d1, d2)
    for d, dias in ((d1, 1), (d2, 3)):
        tope = AHORA - timedelta(days=dias)
        await _add(Escalamiento(caso_id=caso.id, objeto_tipo="demanda", objeto_id=d.id,
                                motivo=MotivoEscalamiento.plazo_vencido, cargo_id=gab.id,
                                iniciado_at=tope - timedelta(days=3), tope_desde=tope))  # fmt: skip
    d = await _armar(u)
    assert d["plazos"]["escalados_gabinete"] == 1 and d["plazos"]["escalado_mas_viejo_dias"] == 3
    assert "un caso escalado a Jefatura de Gabinete" in d["frase"]


async def test_plazos_tiles_and_response_time(institucion, make_user):
    u = await make_user(Rol.autoridad)
    caso = await _caso(institucion)
    e1 = await _unidad(None)
    acta = Acuerdo(id=uuid.uuid4(), caso_id=caso.id, origen=Origen.manual)
    await _add(acta)
    tarde = _dem(caso, HOY - timedelta(days=3), 1, asignado_at=AHORA - timedelta(days=12))
    a_tiempo = _dem(caso, HOY + timedelta(days=10), 2, asignado_at=AHORA - timedelta(days=4))
    await _add(
        tarde,
        a_tiempo,
        _dem(caso, HOY - timedelta(days=20), 3, entidad_responsable_id=e1.id),
        _dem(caso, HOY - timedelta(days=9), 4),
        _dem(caso, HOY + timedelta(days=1), 5),
        _dem(caso, HOY + timedelta(days=2), 6),
        Compromiso(acuerdo_id=acta.id, texto="Pagar", fecha_limite=HOY - timedelta(days=2),
                   origen=Origen.manual),
    )  # fmt: skip
    await _add(
        Respuesta(demanda_id=tarde.id, origen=Origen.manual, created_at=AHORA - timedelta(days=2)),
        Respuesta(demanda_id=a_tiempo.id, origen=Origen.manual,
                  created_at=AHORA - timedelta(days=2)),
    )  # fmt: skip
    p = (await _armar(u))["plazos"]
    assert (p["vencidos"], p["vencidos_puntos"], p["vencidos_promesas"]) == (4, 3, 1)
    assert p["vencen_manana"] == 1 and p["vencen_pasado"] == 1 and p["vencen_48h"] == 2
    assert p["dias_respuesta"] == 6.0 and p["en_plazo_pct"] == 50
    assert p["dias_respuesta_mes_anterior"] is None
    assert {"entidad": e1.nombre, "vencidos": 1} in p["por_unidad"]
    assert p["vencidos_lista"][0]["dias"] >= 1
    assert p["vencidos_lista"][0]["plazo"] == (HOY - timedelta(days=20)).isoformat()
    assert p["vencidos_delta_semana"] == 2  # 4 now minus the two already overdue a week ago


async def test_empty_institution_has_zero_tiles(institucion, make_user):
    d = await _armar(await make_user(Rol.autoridad))
    p = d["plazos"]
    for k in ("vencidos", "vencidos_puntos", "vencidos_promesas", "vencidos_delta_semana",
              "vencen_48h", "vencen_manana", "vencen_pasado", "vencen_7", "vencen_7_puntos",
              "vencen_7_promesas"):  # fmt: skip
        assert p[k] == 0, k
    for k in ("escalado_mas_viejo_dias", "dias_respuesta", "dias_respuesta_mes_anterior",
              "en_plazo_pct", "en_plazo_pct_mes_anterior"):  # fmt: skip
        assert p[k] is None, k
    assert p["escalados_gabinete"] == 0
    assert p["por_unidad"] == p["vencidos_lista"] == []
    assert p["hoy"] == p["manana"] == p["pasado"] == []
    assert p["vencen_hoy"] == 0
    assert d["frase"] == (
        "Hoy no hay bloqueos activos. Nada vence ni estalla en las próximas 48 horas."
    )


async def test_every_pressure_measure_counts_not_only_bloqueo(institucion, make_user):
    u = await make_user(Rol.autoridad)
    caso = await _caso(institucion)
    ine = "T" + uuid.uuid4().hex[:5]
    await _add(Municipio(codigo_ine=ine, nombre="Prueba", departamento="Oruro"))
    marcha = _ev(institucion, caso, inicio=AHORA - timedelta(hours=30), municipio_ine=ine)
    marcha.tipo_evento_id = "marcha"
    await _add(marcha)
    d = await _armar(u)
    b = d["bloqueos"]
    assert b["activos"] == 1 and b["activos_ayer"] == 1
    assert {"departamento": "Oruro", "activos": 1, "levantados": 0} in b["por_departamento"]


async def test_b3_26_average_risk_is_a_level_in_words(institucion, make_user):
    u = await make_user(Rol.autoridad)
    caso = await _caso(institucion)
    await _tocar(caso, riesgo_manual=0.9)
    d = await _armar(u)
    assert d["casos"]["riesgo_medio"] == 0.9 and d["casos"]["riesgo_medio_nivel"] == "critico"


async def test_deadline_today_counts_in_48h(institucion, make_user):
    u = await make_user(Rol.autoridad)
    caso = await _caso(institucion)
    dem = _dem(caso, HOY)
    await _add(dem)
    p = (await _armar(u))["plazos"]
    assert p["vencen_hoy"] == 1 and p["vencen_48h"] == 1
    assert [i["tipo"] for i in p["hoy"]] == ["punto_por_vencer"]


async def test_memo_is_per_role(institucion, make_user):
    a = await _armar(await make_user(Rol.autoridad))
    b = await _armar(await make_user(Rol.analista))
    assert a is not b
    assert set(a) == set(b) >= {"bloqueos", "casos", "plazos"}


async def test_announced_figure_counts_the_cards_shown(institucion, make_user):
    """B4-04: figure, cards and phrase are one set: the agenda's plus the rest of the week."""
    u = await make_user(Rol.autoridad)
    caso = await _caso(institucion)
    await _add(
        _ev(institucion, caso, estado="anunciado", inicio=AHORA + timedelta(hours=40)),
        _ev(institucion, caso, estado="anunciado", inicio=AHORA + timedelta(days=5)),
        _ev(institucion, caso, estado="anunciado", inicio=AHORA - timedelta(days=1)),
        _ev(institucion, caso, estado="anunciado", inicio=AHORA - timedelta(days=20)),
    )
    d = await _armar(u)
    assert d["bloqueos"]["anunciados_7"] == 3 and "tres medidas anunciadas" in d["frase"]
    from app.services import consultas  # noqa: PLC0415

    async with SessionLocal() as s:  # the shared count the tablero uses too
        assert await consultas.anunciadas(s, u, AHORA) == {"total": 3, "pasadas": 1}


async def test_every_active_blockade_is_in_the_bars_yesterday_and_durations(institucion, make_user):
    """B4-05: an old one or one without a start hour fell out of «por departamento», «ayer»
    and «cuánto llevan»; the 30-day cut is only for the lifted ones."""
    from app.models import Evento  # noqa: PLC0415

    u = await make_user(Rol.autoridad)
    caso = await _caso(institucion)
    ine = "T" + uuid.uuid4().hex[:5]
    await _add(Municipio(codigo_ine=ine, nombre="Prueba", departamento="Chuquisaca"))
    viejo = _ev(institucion, caso, inicio=AHORA - timedelta(days=50), municipio_ine=ine)
    sin_hora = _ev(institucion, caso, inicio=None, municipio_ine=ine, id=uuid.uuid4())
    levantado = _ev(institucion, caso, estado="levantado", municipio_ine=ine,
                    inicio=AHORA - timedelta(days=40), fin=AHORA - timedelta(days=39))  # fmt: skip
    await _add(viejo, sin_hora, levantado)
    async with SessionLocal() as s:  # registered three days ago
        (await s.get(Evento, sin_hora.id)).created_at = AHORA - timedelta(days=3)
        await s.commit()
    b = (await _armar(u))["bloqueos"]
    assert b["activos"] == 2 and b["activos_ayer"] == 2
    assert b["por_departamento"] == [{"departamento": "Chuquisaca", "activos": 2, "levantados": 0}]
    assert [(d["id"], d["desde"] is None) for d in b["duraciones"]] == [
        (str(viejo.id), False), (str(sin_hora.id), True)
    ]  # fmt: skip


async def test_overdue_by_unit_adds_up_to_the_overdue_figure(institucion, make_user):
    """B4-06: a point without a unit and the promises were missing from the bars."""
    u = await make_user(Rol.autoridad)
    caso = await _caso(institucion)
    unidad = Entidad(id=uuid.uuid4(), nombre="Dirección General de Riego", nivel=Alcance.nacional,
                     origen=Origen.manual, padre_id=institucion.id)  # fmt: skip
    acta = Acuerdo(id=uuid.uuid4(), caso_id=caso.id, origen=Origen.manual, es_cumplimiento=True)
    ayer = HOY - timedelta(days=1)
    await _add(unidad, acta)
    await _add(_dem(caso, ayer, 1), _dem(caso, ayer, 2, entidad_responsable_id=unidad.id))
    await _add(Compromiso(acuerdo_id=acta.id, texto="Pagar", fecha_limite=ayer,
                          origen=Origen.manual, entidad_responsable_id=unidad.id))  # fmt: skip
    p = (await _armar(u))["plazos"]
    assert p["vencidos"] == 3
    assert p["por_unidad"] == [
        {"entidad": "Riego", "vencidos": 2},  # the short name the Resumen tab uses
        {"entidad": "Sin unidad asignada", "vencidos": 1},
    ]


async def test_due_in_7_days_counts_what_due_in_48h_counts(institucion, make_user):
    """B4-07: an unfulfilled point due tomorrow was in «48 h» and not in «7 días»."""
    from app.models.demanda import EstadoDemanda  # noqa: PLC0415

    u = await make_user(Rol.autoridad)
    caso = await _caso(institucion)
    await _add(
        _dem(caso, HOY + timedelta(days=1), 1, estado=EstadoDemanda.incumplida),
        _dem(caso, HOY + timedelta(days=6), 2),
        _dem(caso, HOY + timedelta(days=7), 3),  # seven days are today and the next six
    )
    p = (await _armar(u))["plazos"]
    assert (p["vencen_48h"], p["vencen_7"], p["vencen_7_puntos"], p["vencen_7_promesas"]) == (
        1, 2, 2, 0
    )  # fmt: skip


async def test_new_this_week_uses_the_date_of_the_weekly_chart(institucion, make_user):
    """B4-17: a case typed in today with an old start date was «new this week»; and the week
    in course is compared with the same days of the one before."""
    from datetime import date  # noqa: PLC0415

    from app.models import Caso  # noqa: PLC0415

    u = await make_user(Rol.autoridad)
    lunes = HOY - timedelta(days=HOY.weekday())
    fechas = [
        HOY,  # this week
        date(2026, 6, 1),  # registered today, started in June: not new
        lunes - timedelta(days=7),  # last week, within the same span
        lunes - timedelta(days=1),  # last week, a day this week has not reached yet
    ]
    for f in fechas:
        c = await _caso(institucion)
        async with SessionLocal() as s:
            (await s.get(Caso, c.id)).fecha_inicio = f
            await s.commit()
    c = (await _armar(u))["casos"]
    assert (c["nuevos_semana"], c["nuevos_semana_anterior"]) == (1, 1)
    assert c["serie_semanal"][-1]["conflicto"] == 1  # the chart's last point says the same


async def test_active_blockades_is_the_shared_figure(institucion, make_user):
    """B4-10: Hoy's tile, tab counter, phrase and Resumen count consultas.bloqueos_activos."""
    from app.services import cifras_diarias, consultas  # noqa: PLC0415

    u = await make_user(Rol.autoridad)
    abierto, cerrado = await _caso(institucion), await _caso(institucion, estado="cerrado")
    toma = _ev(institucion, abierto, inicio=AHORA - timedelta(hours=5))
    toma.tipo_evento_id = "toma_instalaciones"
    await _add(
        toma,
        _ev(institucion, abierto, inicio=AHORA - timedelta(hours=2)),
        _ev(institucion, inicio=AHORA - timedelta(hours=1)),  # without a case
        _ev(institucion, cerrado, inicio=AHORA - timedelta(days=50)),
        _ev(institucion, abierto, estado="anunciado", inicio=AHORA + timedelta(hours=5)),
    )
    async with SessionLocal() as s:
        compartida = await consultas.bloqueos_activos(s, u)
        d = await dashboard_hoy.armar(s, u, AHORA)
        lista = await dashboard_hoy.urgencias.armar(s, u, AHORA)
        resumen = await cifras_diarias.tablero(s, u, lista, HOY)
    assert compartida == 3 == d["bloqueos"]["activos"]
    assert resumen["cifras"]["totales"]["bloqueos"] == 3 and "tres bloqueos" in d["frase"]


async def test_gabinete_of_a_case_under_watch_is_the_same_everywhere_in_hoy(institucion, make_user):
    """Tablero review (12/11): figure, card, phrase and the Resumen agree, also for vigilancia."""
    from app.services import cifras_diarias, consultas  # noqa: PLC0415

    u = await make_user(Rol.autoridad)
    caso = await _caso(institucion, estado="vigilancia")
    gab = Cargo(nombre="Jefatura de Gabinete", nivel="gabinete", institucion_id=institucion.id,
                activo=True, unidad="Gabinete", titular_nombre="Ana")  # fmt: skip
    dem = _dem(caso, HOY - timedelta(days=9))
    await _add(gab, dem)
    await _add(Escalamiento(caso_id=caso.id, objeto_tipo="demanda", objeto_id=dem.id,
                            motivo=MotivoEscalamiento.plazo_vencido, cargo_id=gab.id,
                            iniciado_at=AHORA - timedelta(days=3)))  # fmt: skip
    async with SessionLocal() as s:
        d = await dashboard_hoy.armar(s, u, AHORA)
        lista = await dashboard_hoy.urgencias.armar(s, u, AHORA)
        resumen = await cifras_diarias.tablero(s, u, lista, HOY)
        compartida = await consultas.escalados_gabinete(s, u)
    assert compartida == 1 == d["plazos"]["escalados_gabinete"]
    assert [i["tipo"] for i in lista["items"]].count("escalado_en_gabinete") == 1
    assert "un caso escalado a Jefatura de Gabinete" in d["frase"]
    totales = resumen["cifras"]["totales"]
    assert totales["gabinete"] == 1 and totales["escalamientos"] == 1  # the bars count it too
