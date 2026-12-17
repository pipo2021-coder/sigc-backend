import uuid
from datetime import datetime, time, timedelta

import pytest

from app.agents.normalizer import config as normalizer_config
from app.core.dates import LA_PAZ, hoy_la_paz
from app.core.db import SessionLocal
from app.models import (
    Acuerdo,
    Caso,
    Compromiso,
    Demanda,
    Entidad,
    Escalamiento,
    Evento,
    Propuesta,
    RiesgoHistorial,
)
from app.models.base import Alcance, Origen, Rol
from app.models.caso import TipoOrigen
from app.models.demanda import EstadoCompromiso, EstadoDemanda
from app.models.propuesta import EstadoPropuesta
from tests.conftest import codigo_caso, login
from tests.test_carga_codice import duena  # noqa: F401 (fixture)
from tests.test_escalamiento import _escenario
from tests.test_panorama import _limpiar  # noqa: F401  (autouse: drops its PRISMA test projects)


def _nuevo_caso(institucion_id, tipo, estado, fase=None, municipio=None):
    return Caso(
        id=uuid.uuid4(),
        codigo=codigo_caso(),
        tipo_origen=tipo,
        titulo=f"Caso {tipo.value}",
        estado=estado,
        fase=fase,
        alcance=Alcance.municipal if municipio else Alcance.nacional,
        municipio_ine=municipio,
        institucion_propietaria_id=institucion_id,
        origen=Origen.manual,
    )


async def test_dashboard_counts_only_the_users_institution(client, institucion, make_user):
    hoy = hoy_la_paz()
    async with SessionLocal() as session:
        ent_a = Entidad(nombre="Entidad A tablero", nivel=Alcance.nacional, origen=Origen.manual)
        ent_b = Entidad(nombre="Entidad B tablero", nivel=Alcance.nacional, origen=Origen.manual)
        otra = Entidad(nombre="Otra institución", nivel=Alcance.nacional, origen=Origen.manual)
        session.add_all([ent_a, ent_b, otra])
        await session.flush()
        conflicto = _nuevo_caso(
            institucion.id, TipoOrigen.conflicto, "conflicto", "confrontacion", "031002"
        )
        pliego = _nuevo_caso(institucion.id, TipoOrigen.pliego, "en_atencion")
        cerrado = _nuevo_caso(institucion.id, TipoOrigen.acuerdo, "cerrado", "latente", "010101")
        ajeno = _nuevo_caso(otra.id, TipoOrigen.conflicto, "conflicto", "crisis", "010101")
        acuerdo = Acuerdo(id=uuid.uuid4(), caso_id=conflicto.id, origen=Origen.manual)
        session.add_all([conflicto, pliego, cerrado, ajeno, acuerdo])
        session.add_all(
            [
                Demanda(
                    caso_id=pliego.id,
                    numero=1,
                    texto="Vencida",
                    plazo=hoy - timedelta(days=4),
                    entidad_responsable_id=ent_a.id,
                    origen=Origen.manual,
                ),
                Compromiso(
                    acuerdo_id=acuerdo.id,
                    texto="Cumplido",
                    fecha_limite=hoy - timedelta(days=2),
                    estado=EstadoCompromiso.cumplido,
                    entidad_responsable_id=ent_a.id,
                    origen=Origen.manual,
                ),
                Compromiso(
                    acuerdo_id=acuerdo.id,
                    texto="Vencido",
                    fecha_limite=hoy - timedelta(days=1),
                    entidad_responsable_id=ent_b.id,
                    origen=Origen.manual,
                ),
            ]
        )
        await session.commit()

    analista = await make_user(Rol.analista)
    await login(client, analista.email)
    t = (await client.get("/api/tablero")).json()

    # Neither the closed case nor the other institution's one counts.
    assert t["indicadores"]["casos_activos"] == 2
    assert t["indicadores"]["demandas_vencidas"] == 1
    assert t["indicadores"]["compromisos_vencidos"] == 1
    assert t["casos_por_tipo"] == {"conflicto": 1, "pliego": 1}
    riesgo = {r["departamento"]: r for r in t["riesgo_por_departamento"]}
    assert riesgo["Cochabamba"]["casos"] == 1 and riesgo["Cochabamba"]["riesgo"] == 0.6
    assert "Chuquisaca" not in riesgo  # only the closed case and the other institution's are there
    cumplimiento = {c["entidad"]: c for c in t["cumplimiento_por_entidad"]}
    assert cumplimiento["Entidad A tablero"] == {
        "entidad": "Entidad A tablero",
        "total": 2,
        "cumplidos": 1,
        "en_curso": 0,
        "vencidos": 1,
    }
    assert cumplimiento["Entidad B tablero"]["vencidos"] == 1
    assert "pendientes_validacion" in t["indicadores"]


async def test_dashboard_requires_a_session(client):
    assert (await client.get("/api/tablero")).status_code == 401


async def test_cumplimiento_por_entidad_counts_an_answered_point_by_its_open_commitment(
    client, institucion, make_user
):
    """Review round of block 4: the answered point and its fulfilment commitment are one
    obligation; it is the open commitment that counts (and shows when it is overdue)."""
    async with SessionLocal() as session:
        ent = Entidad(nombre="Entidad cumplimiento", nivel=Alcance.nacional, origen=Origen.manual)
        session.add(ent)
        await session.flush()
        caso = _nuevo_caso(institucion.id, TipoOrigen.pliego, "en_atencion")
        ac = Acuerdo(id=uuid.uuid4(), caso_id=caso.id, es_cumplimiento=True, origen=Origen.manual)
        session.add_all([caso, ac])
        session.add_all(
            [
                Demanda(
                    caso_id=caso.id, numero=1, texto="D", entidad_responsable_id=ent.id,
                    estado=EstadoDemanda.atendida, origen=Origen.manual,
                ),
                Compromiso(
                    acuerdo_id=ac.id, texto="K", entidad_responsable_id=ent.id,
                    origen=Origen.manual,
                ),
            ]
        )  # fmt: skip
        await session.commit()
    await login(client, (await make_user(Rol.analista)).email)
    t = (await client.get("/api/tablero")).json()
    fila = next(c for c in t["cumplimiento_por_entidad"] if c["entidad"] == "Entidad cumplimiento")
    assert (fila["total"], fila["en_curso"]) == (1, 1)


@pytest.mark.usefixtures("duena")  # organizations are the SIMAT owner's (rule 8)
async def test_pendientes_split_into_batch_and_one_by_one(client, make_user):
    def org(estado, tipo="organizacion"):
        return Propuesta(agente="normalizer", version_prompt=normalizer_config.VERSION,
                         objeto_tipo=tipo, contenido={"nombre": "X"}, estado=estado)  # fmt: skip

    analista = await make_user(Rol.analista)
    await login(client, analista.email)
    antes = (await client.get("/api/tablero")).json()["indicadores"]  # other tests leave proposals
    async with SessionLocal() as session:
        session.add_all([
            org(EstadoPropuesta.pendiente),  # batch
            org(EstadoPropuesta.requiere_revision),  # one by one
            org(EstadoPropuesta.pendiente, "actor_posible_persona"),  # type decided one by one
            org(EstadoPropuesta.aprobada),  # resolved: not counted
        ])  # fmt: skip
        await session.commit()
    i = (await client.get("/api/tablero")).json()["indicadores"]
    assert i["pendientes_validacion"] - antes["pendientes_validacion"] == 3
    assert i["pendientes_lote"] - antes["pendientes_lote"] == 1


def _lunes(d):
    return d - timedelta(days=d.weekday())


async def _guardar(*objs):
    async with SessionLocal() as session:
        session.add_all(objs)
        await session.commit()


async def _get(client, make_user, rol=Rol.analista, **params):
    await login(client, (await make_user(rol)).email)
    return await client.get("/api/tablero", params=params)


async def test_hoy_counts_use_la_paz_day(client, institucion, make_user):
    hoy = hoy_la_paz()
    tarde = _nuevo_caso(institucion.id, TipoOrigen.conflicto, "conflicto", "latente")
    tarde.created_at = datetime.combine(hoy, time(23, 30), tzinfo=LA_PAZ)  # next day in UTC
    ayer = _nuevo_caso(institucion.id, TipoOrigen.pliego, "en_atencion")
    ayer.created_at = datetime.combine(hoy - timedelta(days=1), time(23, 30), tzinfo=LA_PAZ)
    await _guardar(tarde, ayer)
    await _guardar(
        Evento(caso_id=tarde.id, tipo_evento_id="bloqueo", estado="activo", origen=Origen.manual)
    )
    t = (await _get(client, make_user)).json()
    assert t["hoy"]["casos_nuevos"] == {"pliego": 0, "acuerdo": 0, "conflicto": 1}
    assert t["indicadores"]["nuevos_hoy"] == 1
    assert t["hoy"]["bloqueos"] == 1 and t["indicadores"]["bloqueos_activos"] == 1
    assert t["indicadores"]["en_conflicto"] == 1


async def test_proximos_7_counts_plazos_and_climbs(client, institucion, make_user):
    hoy = hoy_la_paz()
    caso, d, dire, vice, _ = await _escenario(institucion, plazo=hoy + timedelta(days=3))
    ac = Acuerdo(id=uuid.uuid4(), caso_id=caso.id, origen=Origen.manual)
    await _guardar(ac)
    await _guardar(
        Compromiso(
            acuerdo_id=ac.id, texto="K", fecha_limite=hoy + timedelta(days=5), origen=Origen.manual
        ),
        Compromiso(
            acuerdo_id=ac.id, texto="Lejos", fecha_limite=hoy + timedelta(days=20),
            origen=Origen.manual,
        ),
        Evento(
            caso_id=caso.id, tipo_evento_id="marcha", estado="anunciado", origen=Origen.manual,
            inicio=datetime.now(LA_PAZ) + timedelta(days=2),  # announced for the window (B4-39)
        ),
        Escalamiento(
            caso_id=caso.id, objeto_tipo="demanda", objeto_id=d.id, motivo="plazo_vencido",
            escalon=0, cargo_id=dire.id, iniciado_at=datetime.now(LA_PAZ),
            ultimo_aviso_at=datetime.now(LA_PAZ), avisados=[str(dire.id)],
        ),
    )  # fmt: skip
    t = (await _get(client, make_user)).json()
    p = t["proximos_7"]
    assert p == {
        "demandas": 1, "compromisos": 1, "escalamientos_suben": 1, "al_viceministerio": 1,
        "eventos_anunciados": 1, "eventos_anunciados_pasadas": 0,
    }  # fmt: skip
    assert t["indicadores"]["demandas_vencen_7"] == 1
    assert t["indicadores"]["escalamientos_abiertos"] == 1
    assert t["indicadores"]["escalamientos_suben_7"] == 1
    assert t["escalamientos_por_nivel"] == {"direccion": 1, "viceministerio": 0, "gabinete": 0}
    (s,) = t["suben_7"]
    assert s["caso_id"] == str(caso.id) and s["cargo"] == "Vice" and s["codigo"] == caso.codigo
    assert hoy.isoformat() <= s["dia"] <= (hoy + timedelta(days=7)).isoformat()
    assert sum(v["demandas"] + v["compromisos"] for v in t["vencimientos_semanas"]) == 3
    assert len(t["vencimientos_semanas"]) == 5
    # the first week starts today: what expired since Monday is in «vencidas» (B4-41)
    assert t["vencimientos_semanas"][0]["desde"] == hoy.isoformat()
    assert t["vencimientos_semanas"][1]["desde"] == (_lunes(hoy) + timedelta(weeks=1)).isoformat()


async def test_serie_semanal_has_n_weeks_starting_monday(client, institucion, make_user):
    hoy = hoy_la_paz()
    viejo = _nuevo_caso(institucion.id, TipoOrigen.acuerdo, "acuerdo")
    viejo.fecha_inicio = _lunes(hoy) - timedelta(weeks=2)
    await _guardar(viejo, _nuevo_caso(institucion.id, TipoOrigen.pliego, "en_atencion"))
    await _guardar(RiesgoHistorial(caso_id=viejo.id, fecha=_lunes(hoy), riesgo=0.4))
    for n in (4, 13, 52):
        serie = (await _get(client, make_user, semanas=n)).json()["serie_semanal"]
        assert len(serie) == n
        assert all(datetime.fromisoformat(f["semana"]).weekday() == 0 for f in serie)
    serie = (await _get(client, make_user, semanas=4)).json()["serie_semanal"]
    assert serie[-1]["semana"] == _lunes(hoy).isoformat()
    assert (serie[-1]["pliego"], serie[-1]["riesgo_medio"]) == (1, 0.4)
    assert serie[-3]["acuerdo"] == 1 and serie[-3]["riesgo_medio"] is None


async def test_no_history_means_no_projection_and_null_delta(client, institucion, make_user):
    caso = _nuevo_caso(institucion.id, TipoOrigen.conflicto, "conflicto", "crisis")
    await _guardar(caso)
    t = (await _get(client, make_user)).json()
    assert t["proyeccion"] == []
    assert t["hoy"]["riesgo_delta_7d"] is None and t["hoy"]["riesgo_medio"] == 1.0
    assert all(f["riesgo_medio"] is None for f in t["serie_semanal"])
    assert t["top_riesgo"][0]["delta_7d"] is None


@pytest.mark.parametrize(
    ("puntos", "esperado"), [((0.2, 0.3, 0.4, 0.5), 0.6), ((0.1, 0.4, 0.7, 1.0), 1.0)]
)
async def test_projection_from_four_weeks_is_linear_and_clamped(
    client, institucion, make_user, puntos, esperado
):
    hoy = hoy_la_paz()
    caso = _nuevo_caso(institucion.id, TipoOrigen.conflicto, "conflicto", "latente")
    await _guardar(caso)
    await _guardar(
        *(
            RiesgoHistorial(caso_id=caso.id, fecha=_lunes(hoy) - timedelta(weeks=3 - i), riesgo=r)
            for i, r in enumerate(puntos)
        )
    )
    p = (await _get(client, make_user)).json()["proyeccion"]
    assert len(p) == 4
    assert p[0]["riesgo_medio"] == pytest.approx(esperado)
    assert p[0]["semana"] == (_lunes(hoy) + timedelta(weeks=1)).isoformat()
    assert all(0 <= x["riesgo_medio"] <= 1 for x in p)


async def test_top_riesgo_motivo_prefers_bloqueos(client, institucion, make_user):
    hoy = hoy_la_paz()
    caso = _nuevo_caso(institucion.id, TipoOrigen.conflicto, "conflicto", "violencia")
    otro = _nuevo_caso(institucion.id, TipoOrigen.pliego, "en_atencion", "manifiesta")
    await _guardar(caso, otro)
    await _guardar(
        Evento(caso_id=caso.id, tipo_evento_id="bloqueo", estado="activo", origen=Origen.manual),
        Demanda(
            caso_id=caso.id, numero=1, texto="V", plazo=hoy - timedelta(days=2),
            origen=Origen.manual,
        ),
        Demanda(
            caso_id=otro.id, numero=1, texto="V", plazo=hoy - timedelta(days=2),
            origen=Origen.manual,
        ),
        RiesgoHistorial(caso_id=caso.id, fecha=hoy - timedelta(days=7), riesgo=0.5),
    )  # fmt: skip
    top = (await _get(client, make_user)).json()["top_riesgo"]
    assert [x["id"] for x in top] == [str(caso.id), str(otro.id)]
    assert top[0]["motivo"] == "1 bloqueo activo" and top[0]["riesgo"] == 0.8
    assert top[0]["delta_7d"] == pytest.approx(0.3)
    assert top[1]["motivo"] == "1 punto vencido"


async def test_top_riesgo_carries_agent_level(client, institucion, make_user):
    agente = _nuevo_caso(institucion.id, TipoOrigen.conflicto, "conflicto", "latente")
    agente.riesgo_calculado, agente.riesgo_nivel, agente.riesgo_estado = 0.62, "alto", "validado"
    formula = _nuevo_caso(institucion.id, TipoOrigen.conflicto, "conflicto", "latente")
    await _guardar(agente, formula)
    top = {x["id"]: x for x in (await _get(client, make_user)).json()["top_riesgo"]}
    assert top[str(agente.id)]["riesgo_nivel"] == "alto"
    assert top[str(formula.id)]["riesgo_nivel"] == "bajo"  # B3-17: latente 0.2 on the rubric


async def test_b3_17_every_risk_number_carries_the_rubric_level(client, institucion, make_user):
    # Manual priority 0.6 is Alto on the rubric (25/50/75), whatever the agent said.
    manual = _nuevo_caso(institucion.id, TipoOrigen.conflicto, "conflicto", "latente", "031002")
    manual.riesgo_manual, manual.riesgo_nivel, manual.motivo_riesgo_manual = 0.6, "bajo", "B3"
    await _guardar(manual)
    await _guardar(RiesgoHistorial(caso_id=manual.id, fecha=hoy_la_paz(), riesgo=0.6))
    t = (await _get(client, make_user)).json()
    assert {x["id"]: x["riesgo_nivel"] for x in t["top_riesgo"]}[str(manual.id)] == "alto"
    assert t["hoy"]["riesgo_medio_nivel"] == "alto"
    assert {d["departamento"]: d["riesgo_nivel"] for d in t["riesgo_por_departamento"]} == {
        "Cochabamba": "alto"
    }
    assert t["serie_semanal"][-1]["riesgo_medio_nivel"] == "alto"
    assert all("riesgo_medio_nivel" in f for f in t["serie_semanal"] + t["proyeccion"])


async def test_departamento_filter_and_422(client, institucion, make_user):
    await _guardar(
        _nuevo_caso(institucion.id, TipoOrigen.conflicto, "conflicto", "latente", "010101"),
        _nuevo_caso(institucion.id, TipoOrigen.conflicto, "conflicto", "latente", "030101"),
    )
    await login(client, (await make_user(Rol.analista)).email)
    todo = (await client.get("/api/tablero")).json()
    sucre = (await client.get("/api/tablero", params={"departamento": "Chuquisaca"})).json()
    assert todo["indicadores"]["casos_activos"] == 2 and sucre["indicadores"]["casos_activos"] == 1
    assert sucre["hoy"]["casos_nuevos"]["conflicto"] == 1
    assert [d["departamento"] for d in sucre["riesgo_por_departamento"]] == ["Chuquisaca"]
    assert sucre["top_riesgo"][0]["municipio"]
    assert (await client.get("/api/tablero", params={"departamento": "Narnia"})).status_code == 422
    sin = {"departamento": "Sin departamento"}
    assert (await client.get("/api/tablero", params=sin)).status_code == 422


async def test_semanas_must_be_4_13_or_52(client, make_user):
    await login(client, (await make_user(Rol.analista)).email)
    for n in (4, 13, 52):
        assert (await client.get("/api/tablero", params={"semanas": n})).status_code == 200
    for n in (0, 5, 100):
        assert (await client.get("/api/tablero", params={"semanas": n})).status_code == 422


async def test_entidad_scope_on_new_keys(client, institucion, make_user):
    hoy = hoy_la_paz()
    async with SessionLocal() as s:
        mia = Entidad(nombre="Unidad propia 8b", nivel=Alcance.nacional, origen=Origen.manual)
        ajena = Entidad(nombre="Unidad ajena 8b", nivel=Alcance.nacional, origen=Origen.manual)
        s.add_all([mia, ajena])
        await s.flush()
        visible = _nuevo_caso(institucion.id, TipoOrigen.conflicto, "conflicto", "crisis")
        oculto = _nuevo_caso(institucion.id, TipoOrigen.conflicto, "conflicto", "crisis")
        s.add_all([visible, oculto])
        await s.flush()
        for caso, ent in ((visible, mia), (oculto, ajena)):
            s.add_all(
                [
                    Demanda(
                        caso_id=caso.id, numero=1, texto="D", entidad_responsable_id=ent.id,
                        plazo=hoy + timedelta(days=2), origen=Origen.manual,
                    ),
                    Evento(
                        caso_id=caso.id, tipo_evento_id="bloqueo", estado="activo",
                        origen=Origen.manual,
                    ),
                ]
            )  # fmt: skip
        await s.commit()
    await login(client, (await make_user(Rol.entidad, entidad_id=mia.id)).email)
    t = (await client.get("/api/tablero")).json()
    assert t["indicadores"]["casos_activos"] == 1
    assert t["indicadores"]["bloqueos_activos"] == 1 and t["hoy"]["bloqueos"] == 1
    assert t["proximos_7"]["demandas"] == 1
    assert [x["id"] for x in t["top_riesgo"]] == [str(visible.id)]
    assert t["hoy"]["casos_nuevos"]["conflicto"] == 1


async def test_no_departamento_keeps_alerts_projects_and_palancas(client, institucion, make_user):
    from app.models import Alerta
    from app.models.alerta import NivelAlerta, TipoAlerta
    from app.models.historial import Palanca
    from tests.test_panorama import _proyecto

    caso = _nuevo_caso(institucion.id, TipoOrigen.conflicto, "conflicto", "latente", "010101")
    sin_mun = _nuevo_caso(institucion.id, TipoOrigen.conflicto, "conflicto", "latente")
    cocha = _nuevo_caso(institucion.id, TipoOrigen.conflicto, "conflicto", "latente", "030101")
    chuq = await _proyecto(estado="paralizado", municipio_ine="010101", departamento="Chuquisaca")
    libre = await _proyecto(estado="paralizado")  # no municipio, no departamento
    await _guardar(caso, sin_mun, cocha, chuq, libre)
    await _guardar(
        Palanca(caso_id=caso.id, proyecto_id=chuq.id, distancia_km=1.0, trabas=["paralizado"]),
        Palanca(caso_id=cocha.id, proyecto_id=libre.id, distancia_km=1.0, trabas=["paralizado"]),
    )
    analista = await make_user(Rol.analista)
    await _guardar(
        Alerta(
            tipo=TipoAlerta.vencido, nivel=NivelAlerta.critica, objeto_tipo="demanda",
            objeto_id=uuid.uuid4(), destinatarios=[{"usuario_id": str(analista.id)}],
        )
    )  # fmt: skip
    await login(client, analista.email)
    t = (await client.get("/api/tablero")).json()
    assert [a["objeto_tipo"] for a in t["alertas_recientes"]] == ["demanda"]
    assert t["inversion"]["palancas"] == 2 and t["inversion"]["casos_con_palanca"] == 2
    f = (await client.get("/api/tablero", params={"departamento": "Chuquisaca"})).json()
    assert f["inversion"]["palancas"] == 1 and f["inversion"]["casos_con_palanca"] == 1
    assert t["inversion"]["paralizadas"] - f["inversion"]["paralizadas"] >= 1
    assert f["inversion"]["paralizadas"] >= 1
    assert f["alertas_recientes"] == []  # that alert is not about a case


async def test_future_case_does_not_break_the_series(client, institucion, make_user):
    futuro = _nuevo_caso(institucion.id, TipoOrigen.pliego, "en_atencion")
    futuro.fecha_inicio = hoy_la_paz() + timedelta(weeks=3)
    await _guardar(futuro)
    r = await _get(client, make_user, semanas=4)
    assert r.status_code == 200
    assert sum(f["pliego"] for f in r.json()["serie_semanal"]) == 0


async def test_escalation_level_goes_by_cargo_not_name(client, institucion, make_user):
    from app.models import Cargo

    hoy = hoy_la_paz()
    caso, d, dire, vice, _ = await _escenario(institucion, plazo=hoy + timedelta(days=3))
    async with SessionLocal() as s:
        gemelo = Cargo(  # same name as the next rung but a different level
            nombre="Vice", nivel="gabinete", institucion_id=institucion.id, activo=True
        )
        s.add(gemelo)
        await s.commit()
    now = datetime.now(LA_PAZ)
    await _guardar(
        Escalamiento(
            caso_id=caso.id, objeto_tipo="demanda", objeto_id=d.id, motivo="plazo_vencido",
            escalon=0, cargo_id=dire.id, iniciado_at=now, ultimo_aviso_at=now,
            avisados=[str(dire.id)],
        )
    )  # fmt: skip
    t = (await _get(client, make_user)).json()
    assert t["proximos_7"]["al_viceministerio"] == 1  # by id, whatever other cargo shares the name


async def test_escalation_at_the_top_counts_as_gabinete(client, institucion, make_user):
    from app.models import Alerta
    from app.models.alerta import NivelAlerta, TipoAlerta

    caso, d, dire, _, mini = await _escenario(institucion, plazo=hoy_la_paz() - timedelta(days=3))
    now = datetime.now(LA_PAZ)
    analista = await make_user(Rol.analista)
    await _guardar(
        Escalamiento(
            caso_id=caso.id, objeto_tipo="demanda", objeto_id=d.id, motivo="plazo_vencido",
            escalon=0, cargo_id=dire.id, iniciado_at=now, ultimo_aviso_at=now, tope_desde=now,
            avisados=[str(dire.id), str(mini.id)],
        ),
        Alerta(
            tipo=TipoAlerta.alerta_conflicto, nivel=NivelAlerta.critica, objeto_tipo="caso",
            objeto_id=caso.id, destinatarios=[{"usuario_id": str(analista.id)}],
        ),
    )  # fmt: skip
    await login(client, analista.email)
    t = (await client.get("/api/tablero")).json()
    # Counted once, under gabinete, though `cargo_id` is still the dirección.
    assert t["escalamientos_por_nivel"] == {"direccion": 0, "viceministerio": 0, "gabinete": 1}
    # The conflict line names the cargo reached (the TOPE), not the responsible one.
    (alerta,) = [a for a in t["alertas_recientes"] if a["tipo"] == "alerta_conflicto"]
    assert alerta["cargo"] == "Ministro"


async def test_motivo_singular_plural_and_fallbacks(client, institucion, make_user):
    hoy = hoy_la_paz()
    c1 = _nuevo_caso(institucion.id, TipoOrigen.conflicto, "conflicto", "violencia")
    c2 = _nuevo_caso(institucion.id, TipoOrigen.conflicto, "conflicto", "crisis")
    calc = _nuevo_caso(institucion.id, TipoOrigen.conflicto, "conflicto")
    calc.riesgo_calculado = 0.05
    man = _nuevo_caso(institucion.id, TipoOrigen.conflicto, "conflicto")
    man.riesgo_manual = 0.06
    await _guardar(c1, c2, calc, man)
    plazo = hoy - timedelta(days=1)
    await _guardar(
        Evento(caso_id=c1.id, tipo_evento_id="bloqueo", estado="activo", origen=Origen.manual),
        Evento(caso_id=c2.id, tipo_evento_id="bloqueo", estado="activo", origen=Origen.manual),
        Evento(caso_id=c2.id, tipo_evento_id="bloqueo", estado="intermitente",
              origen=Origen.manual),
        Demanda(caso_id=c1.id, numero=1, texto="a", plazo=plazo, origen=Origen.manual),
    )  # fmt: skip
    top = {x["id"]: x["motivo"] for x in (await _get(client, make_user)).json()["top_riesgo"]}
    assert top[str(c1.id)] == "1 bloqueo activo"
    assert top[str(c2.id)] == "2 bloqueos activos"
    assert top[str(calc.id)] == "Riesgo calculado" and top[str(man.id)] == "Riesgo manual"


async def test_delta_baseline_uses_active_cases_only(client, institucion, make_user):
    hoy = hoy_la_paz()
    activo = _nuevo_caso(institucion.id, TipoOrigen.conflicto, "conflicto", "manifiesta")  # 0.4
    cerrado = _nuevo_caso(institucion.id, TipoOrigen.conflicto, "cerrado", "crisis")
    await _guardar(activo, cerrado)
    hace7 = hoy - timedelta(days=7)
    await _guardar(
        RiesgoHistorial(caso_id=activo.id, fecha=hace7, riesgo=0.2),
        RiesgoHistorial(caso_id=cerrado.id, fecha=hace7, riesgo=1.0),
    )
    t = (await _get(client, make_user)).json()
    assert t["hoy"]["riesgo_delta_7d"] == pytest.approx(0.2)


async def test_alertas_recientes_carry_case_and_cargo(client, institucion, make_user):
    from app.models import Alerta
    from app.models.alerta import NivelAlerta, TipoAlerta

    caso = _nuevo_caso(institucion.id, TipoOrigen.pliego, "en_atencion")
    await _guardar(caso)
    analista = await make_user(Rol.analista)
    dest = [{"usuario_id": str(analista.id)}]
    await _guardar(
        Alerta(
            tipo=TipoAlerta.alerta_conflicto, nivel=NivelAlerta.critica, objeto_tipo="caso",
            objeto_id=caso.id, destinatarios=dest,
        ),
        Alerta(
            tipo=TipoAlerta.integracion_caida, nivel=NivelAlerta.critica,
            objeto_tipo="integracion", objeto_id=uuid.uuid4(), destinatarios=dest,
        ),
    )  # fmt: skip
    await login(client, analista.email)
    items = (await client.get("/api/tablero")).json()["alertas_recientes"]
    por_tipo = {a["tipo"]: a for a in items}
    assert por_tipo["alerta_conflicto"]["caso"] == {"id": str(caso.id), "codigo": caso.codigo}
    assert "cargo" in por_tipo["alerta_conflicto"]
    assert por_tipo["integracion_caida"]["caso"] is None


async def test_hoy_counts_by_arrival_not_case_date(client, institucion, make_user):
    hoy = hoy_la_paz()
    # Ingested now, but dated three days ago (a CÓDICE pliego) and one dated today but ingested
    # last month: only the first arrived today.
    llegado = _nuevo_caso(institucion.id, TipoOrigen.pliego, "en_atencion")
    llegado.origen = Origen.codice
    llegado.fecha_inicio = hoy - timedelta(days=3)
    viejo = _nuevo_caso(institucion.id, TipoOrigen.conflicto, "conflicto")
    viejo.fecha_inicio = hoy
    viejo.created_at = datetime.combine(hoy - timedelta(days=30), time(10, 0), tzinfo=LA_PAZ)
    await _guardar(llegado, viejo)
    t = (await _get(client, make_user)).json()
    assert t["hoy"]["casos_nuevos"] == {"pliego": 1, "acuerdo": 0, "conflicto": 0}
    assert t["hoy"]["pliegos_codice"] == 1
    assert t["indicadores"]["nuevos_hoy"] == 1


async def test_bloqueos_and_conflicto_ignore_inactive_and_count_live_mark(
    client, institucion, make_user
):
    from app.models import Alerta
    from app.models.alerta import NivelAlerta, TipoAlerta

    cerrado = _nuevo_caso(institucion.id, TipoOrigen.conflicto, "cerrado")
    marcado = _nuevo_caso(institucion.id, TipoOrigen.pliego, "en_atencion")
    await _guardar(cerrado, marcado)
    await _guardar(
        Evento(caso_id=cerrado.id, tipo_evento_id="bloqueo", estado="activo", origen=Origen.manual),
        Alerta(
            tipo=TipoAlerta.alerta_conflicto, nivel=NivelAlerta.advertencia,
            objeto_tipo="caso", objeto_id=marcado.id,
        ),
    )  # fmt: skip
    t = (await _get(client, make_user)).json()
    assert t["indicadores"]["bloqueos_activos"] == 0 and t["hoy"]["bloqueos"] == 0
    assert t["indicadores"]["en_conflicto"] == 1  # the live mark counts, as on the map


async def test_escalation_at_the_entity_counts_as_direccion(client, institucion, make_user):
    from tests.test_escalamiento import T0, _punto_de_entidad, _run

    caso, d, ent, _, _ = await _punto_de_entidad(institucion, make_user)
    await _run(T0)
    t = (await _get(client, make_user)).json()
    assert t["escalamientos_por_nivel"]["direccion"] >= 1
    filas = [c for c in t["top_riesgo"] if c["id"] == str(caso.id)]
    assert all(c["motivo"] != "Escalado a None" for c in filas)


async def test_borrador_revisado_alert_never_shows_on_the_tablero(client, institucion, make_user):
    from app.models import Alerta
    from app.models.alerta import NivelAlerta, TipoAlerta

    analista = await make_user(Rol.analista)
    await _guardar(
        Alerta(
            tipo=TipoAlerta.borrador_revisado, nivel=NivelAlerta.info, objeto_tipo="borrador",
            objeto_id=uuid.uuid4(), destinatarios=[{"usuario_id": str(analista.id)}],
        )
    )  # fmt: skip
    await login(client, analista.email)
    items = (await client.get("/api/tablero")).json()["alertas_recientes"]
    assert "borrador_revisado" not in [a["tipo"] for a in items]


async def test_merged_blockades_count_once(client, institucion, make_user):
    caso = _nuevo_caso(institucion.id, TipoOrigen.conflicto, "conflicto", "violencia")
    await _guardar(caso)
    a = Evento(caso_id=caso.id, tipo_evento_id="bloqueo", estado="activo", origen=Origen.manual)
    await _guardar(a)
    await _guardar(
        Evento(caso_id=caso.id, tipo_evento_id="bloqueo", estado="activo", origen=Origen.manual,
               fusionado_en_id=a.id)
    )  # fmt: skip
    top = {x["id"]: x["motivo"] for x in (await _get(client, make_user)).json()["top_riesgo"]}
    assert top[str(caso.id)] == "1 bloqueo activo"
