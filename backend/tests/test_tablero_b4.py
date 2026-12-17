"""Block 4 review fixes on the Tablero (B4-33..B4-47)."""

import uuid
from datetime import datetime, time, timedelta

from app.core.dates import LA_PAZ, hoy_la_paz
from app.core.db import SessionLocal
from app.models import (
    Acuerdo,
    Alerta,
    Cargo,
    Compromiso,
    Demanda,
    Entidad,
    Escalamiento,
    Evento,
    RiesgoHistorial,
)
from app.models.alerta import NivelAlerta, TipoAlerta
from app.models.base import Alcance, Origen, Rol
from app.models.caso import TipoOrigen
from app.models.demanda import EstadoDemanda
from app.services import consultas
from tests.conftest import login
from tests.test_carga_codice import duena  # noqa: F401 (fixture)
from tests.test_panorama import _limpiar  # noqa: F401  (autouse: drops its PRISMA test projects)
from tests.test_tablero import _get, _guardar, _nuevo_caso


async def _caso_compartido(institucion):
    """One case shared by two units: `mia` has 1 overdue demand, 1 overdue commitment and 1
    demand due in 3 days; `ajena` has 2 overdue demands, 1 overdue commitment and 1 due in 3."""
    hoy = hoy_la_paz()
    async with SessionLocal() as s:
        mia = Entidad(nombre="Unidad propia B4", nivel=Alcance.nacional, origen=Origen.manual)
        ajena = Entidad(nombre="Unidad ajena B4", nivel=Alcance.nacional, origen=Origen.manual)
        s.add_all([mia, ajena])
        await s.flush()
        caso = _nuevo_caso(institucion.id, TipoOrigen.conflicto, "conflicto", "crisis")
        acuerdo = Acuerdo(id=uuid.uuid4(), caso_id=caso.id, origen=Origen.manual)
        s.add_all([caso, acuerdo])
        await s.flush()
        vencido, pronto = hoy - timedelta(days=3), hoy + timedelta(days=3)
        puntos = []
        for n, (ent, plazo) in enumerate(
            ((mia, vencido), (mia, pronto), (ajena, vencido), (ajena, vencido), (ajena, pronto)), 1
        ):
            puntos.append(
                Demanda(
                    caso_id=caso.id, numero=n, texto=f"D{n}", entidad_responsable_id=ent.id,
                    plazo=plazo, origen=Origen.manual,
                )
            )  # fmt: skip
        s.add_all(puntos)
        s.add_all(
            Compromiso(
                acuerdo_id=acuerdo.id, texto="C", fecha_limite=vencido,
                entidad_responsable_id=ent.id, origen=Origen.manual,
            )
            for ent in (mia, ajena)
        )  # fmt: skip
        await s.commit()
        return caso, mia, ajena, puntos


async def test_enlace_counts_only_his_units_points_in_a_shared_case(client, institucion, make_user):
    """B4-33: the Tablero of an enlace equals his own Compromisos list."""
    caso, mia, _, _ = await _caso_compartido(institucion)
    await login(client, (await make_user(Rol.entidad, entidad_id=mia.id)).email)
    t = (await client.get("/api/tablero")).json()
    lista = (await client.get("/api/compromisos", params={"situacion": "vencido"})).json()

    assert t["indicadores"]["demandas_vencidas"] == 1
    assert t["indicadores"]["compromisos_vencidos"] == 1
    assert len(lista["items"]) == 2  # the same two the list shows
    assert t["indicadores"]["compromisos_seguimiento"] == 1
    assert t["proximos_7"]["demandas"] == 1 and t["proximos_7"]["compromisos"] == 0
    assert t["indicadores"]["demandas_vencen_7"] == 1
    assert sum(v["demandas"] + v["compromisos"] for v in t["vencimientos_semanas"]) == 1
    (top,) = [c for c in t["top_riesgo"] if c["id"] == str(caso.id)]
    assert top["motivo"] == "2 puntos vencidos"


async def test_analista_still_counts_every_unit(client, institucion, make_user):
    await _caso_compartido(institucion)
    await login(client, (await make_user(Rol.analista)).email)
    t = (await client.get("/api/tablero")).json()
    assert t["indicadores"]["demandas_vencidas"] == 3
    assert t["indicadores"]["compromisos_vencidos"] == 2


async def test_enlace_sees_only_his_units_escalations(client, institucion, make_user):
    """B4-46: neither the count, the bars, the «suben» list nor the feed show another unit's."""
    caso, mia, _, puntos = await _caso_compartido(institucion)
    now = datetime.now(LA_PAZ)
    async with SessionLocal() as s:
        vice = Cargo(
            nombre="Vice B4", nivel="viceministerio", institucion_id=institucion.id, activo=True
        )
        s.add(vice)
        await s.flush()
        dire = Cargo(
            nombre="Dir B4", nivel="direccion", institucion_id=institucion.id, activo=True,
            superior_id=vice.id,
        )  # fmt: skip
        s.add(dire)
        await s.flush()
        for d in (puntos[0], puntos[2], puntos[3]):  # one of mia, two of ajena
            s.add(
                Escalamiento(
                    caso_id=caso.id, objeto_tipo="demanda", objeto_id=d.id,
                    motivo="plazo_vencido", escalon=1, cargo_id=dire.id, iniciado_at=now,
                    ultimo_aviso_at=now, avisados=[str(dire.id)],
                )
            )  # fmt: skip
        await s.commit()
    await login(client, (await make_user(Rol.entidad, entidad_id=mia.id)).email)
    t = (await client.get("/api/tablero")).json()
    assert t["indicadores"]["escalamientos_abiertos"] == 1
    assert sum(t["escalamientos_por_nivel"].values()) == 1
    assert t["indicadores"]["escalamientos_suben_7"] == len(t["suben_7"]) <= 1
    feed = (await client.get("/api/tablero/actividad", params={"limit": 30})).json()["items"]
    assert len([a for a in feed if a["tipo"] == "escalamiento"]) == 1

    await login(client, (await make_user(Rol.analista)).email)
    t = (await client.get("/api/tablero")).json()
    assert t["indicadores"]["escalamientos_abiertos"] == 3


async def test_this_week_starts_today_and_uses_the_overdue_sets(client, institucion, make_user):
    """B4-41: what already expired is in «Vencidas» only; a point marked «incumplida» that gets
    a new deadline is coming due, as a commitment «incumplido» already was."""
    hoy = hoy_la_paz()
    caso = _nuevo_caso(institucion.id, TipoOrigen.pliego, "en_atencion")
    await _guardar(caso)

    def punto(n, plazo, **kw):
        return Demanda(
            caso_id=caso.id, numero=n, texto=f"D{n}", plazo=plazo, origen=Origen.manual, **kw
        )

    await _guardar(
        punto(1, hoy - timedelta(days=1)),
        punto(2, hoy),
        punto(3, hoy + timedelta(days=2), estado=EstadoDemanda.incumplida),
    )
    t = (await _get(client, make_user)).json()
    semanas = t["vencimientos_semanas"]
    assert semanas[0]["desde"] == hoy.isoformat()
    assert sum(v["demandas"] for v in semanas) == 2  # yesterday's is out
    assert t["proximos_7"]["demandas"] == 2 and t["indicadores"]["demandas_vencidas"] == 1


async def test_weekly_risk_change_compares_the_same_cases(client, institucion, make_user):
    """B4-42: a new high-risk case is not read as «the risk went up»."""
    hoy = hoy_la_paz()
    viejo = _nuevo_caso(institucion.id, TipoOrigen.conflicto, "conflicto", "manifiesta")  # 0.4
    nuevo = _nuevo_caso(institucion.id, TipoOrigen.conflicto, "conflicto", "crisis")  # 1.0
    await _guardar(viejo, nuevo)
    await _guardar(RiesgoHistorial(caso_id=viejo.id, fecha=hoy - timedelta(days=7), riesgo=0.4))
    t = (await _get(client, make_user)).json()
    assert t["hoy"]["riesgo_medio"] > 0.4  # the average of today still counts both
    assert t["hoy"]["riesgo_delta_7d"] == 0


async def test_announced_measures_are_the_shared_figure(client, institucion, make_user):
    """B4-39, review round: one count for Hoy and the Tablero (`consultas.anunciada_sql`): the
    announced ones with their date within a week ahead or up to a week behind; the Tablero also
    says how many have the date behind («¿empezó?»)."""
    ahora = datetime.now(LA_PAZ)
    caso = _nuevo_caso(institucion.id, TipoOrigen.conflicto, "conflicto")
    await _guardar(caso)

    def anunciado(inicio):
        return Evento(
            caso_id=caso.id, tipo_evento_id="marcha", estado="anunciado", inicio=inicio,
            origen=Origen.manual,
        )  # fmt: skip

    await _guardar(
        anunciado(ahora + timedelta(hours=40)),
        anunciado(ahora + timedelta(days=5)),
        anunciado(ahora - timedelta(days=1)),  # its date passed: still asked about
        anunciado(ahora - timedelta(days=20)),
        anunciado(ahora + timedelta(days=30)),
    )
    analista = await make_user(Rol.analista)
    await login(client, analista.email)
    t = (await client.get("/api/tablero")).json()
    de_hoy = (await client.get("/api/urgente/tablero")).json()
    async with SessionLocal() as s:
        compartida = await consultas.anunciadas(s, analista, ahora)
    assert compartida == {"total": 3, "pasadas": 1}
    assert t["proximos_7"]["eventos_anunciados"] == de_hoy["bloqueos"]["anunciados_7"] == 3
    assert t["proximos_7"]["eventos_anunciados_pasadas"] == 1


async def test_feed_names_the_place_not_the_route_number(client, institucion, make_user):
    """B4-44: «Bloqueo de vías registrado en 4» used the route number as the place."""
    caso = _nuevo_caso(institucion.id, TipoOrigen.conflicto, "conflicto", municipio="031002")
    await _guardar(caso)
    await _guardar(
        Evento(
            caso_id=caso.id, tipo_evento_id="bloqueo", estado="activo", ruta="4",
            municipio_ine="031002", origen=Origen.manual,
        ),
    )  # fmt: skip
    await login(client, (await make_user(Rol.analista)).email)
    feed = (await client.get("/api/tablero/actividad", params={"limit": 30})).json()["items"]
    (texto,) = [a["texto"] for a in feed if a["tipo"] == "evento"]
    assert texto.endswith("registrado en Colomi (Ruta 4)")


def test_place_of_an_event_reads_well_however_the_road_was_typed():
    from app.services.tablero import _lugar

    assert _lugar("Colomi", "4") == " en Colomi (Ruta 4)"
    assert _lugar("Colomi", "Ruta 4") == " en Colomi (Ruta 4)"  # stored with the word already
    assert _lugar(None, "4") == " en Ruta 4"
    assert _lugar(None, "ruta 9") == " en ruta 9"
    assert _lugar("Colomi", None) == " en Colomi"
    assert _lugar(None, None) == ""


async def test_departamento_keeps_the_deadline_alerts_of_its_cases(client, institucion, make_user):
    """B4-37: a deadline alert is about a demand or a commitment, not about the case."""
    hoy = hoy_la_paz()
    potosi = _nuevo_caso(institucion.id, TipoOrigen.pliego, "en_atencion", municipio="050101")
    sucre = _nuevo_caso(institucion.id, TipoOrigen.pliego, "en_atencion", municipio="010101")
    acuerdo = Acuerdo(id=uuid.uuid4(), caso_id=potosi.id, origen=Origen.manual)
    await _guardar(potosi, sucre)
    d_potosi = Demanda(
        id=uuid.uuid4(), caso_id=potosi.id, numero=1, texto="P", plazo=hoy, origen=Origen.manual
    )
    d_sucre = Demanda(
        id=uuid.uuid4(), caso_id=sucre.id, numero=1, texto="S", plazo=hoy, origen=Origen.manual
    )
    await _guardar(acuerdo, d_potosi, d_sucre)
    c_potosi = Compromiso(
        id=uuid.uuid4(), acuerdo_id=acuerdo.id, texto="C", fecha_limite=hoy, origen=Origen.manual
    )
    await _guardar(c_potosi)
    analista = await make_user(Rol.analista)

    def alerta(tipo, objeto_tipo, objeto_id):
        return Alerta(
            tipo=tipo, nivel=NivelAlerta.critica, objeto_tipo=objeto_tipo, objeto_id=objeto_id,
            destinatarios=[{"usuario_id": str(analista.id)}],
        )  # fmt: skip

    await _guardar(
        alerta(TipoAlerta.vencido, "demanda", d_potosi.id),
        alerta(TipoAlerta.por_vencer, "compromiso", c_potosi.id),
        alerta(TipoAlerta.vencido, "demanda", d_sucre.id),
        alerta(TipoAlerta.integracion_caida, "integracion", uuid.uuid4()),
    )
    await login(client, analista.email)
    t = (await client.get("/api/tablero", params={"departamento": "Potosí"})).json()
    assert sorted((a["tipo"], a["objeto_tipo"]) for a in t["alertas_recientes"]) == [
        ("por_vencer", "compromiso"),
        ("vencido", "demanda"),
    ]
    assert {a["caso"]["codigo"] for a in t["alertas_recientes"]} == {potosi.codigo}


def _evento(caso, tipo="bloqueo", estado="activo", **kw):
    return Evento(
        caso_id=caso and caso.id, tipo_evento_id=tipo, estado=estado, origen=Origen.manual, **kw
    )


async def test_bloqueos_activos_is_the_shared_figure(client, institucion, make_user):
    """B4-10 (ruling 2): every measure in course, with or without a case; never one of a closed
    case nor an announced one. The same number as Hoy and the TVs."""
    activo = _nuevo_caso(institucion.id, TipoOrigen.conflicto, "conflicto", "crisis", "010101")
    vigilado = _nuevo_caso(institucion.id, TipoOrigen.conflicto, "vigilancia")
    cerrado = _nuevo_caso(institucion.id, TipoOrigen.conflicto, "cerrado")
    await _guardar(activo, vigilado, cerrado)
    await _guardar(
        _evento(activo),
        _evento(activo, estado="intermitente"),
        _evento(activo, tipo="toma_instalaciones"),
        _evento(vigilado),
        _evento(None, institucion_id=institucion.id, municipio_ine="050101"),  # no case, Potosí
        _evento(cerrado),
        _evento(activo, estado="anunciado"),
    )
    analista = await make_user(Rol.analista)
    await login(client, analista.email)
    t = (await client.get("/api/tablero")).json()
    async with SessionLocal() as s:
        compartida = await consultas.bloqueos_activos(s, analista)
    assert t["indicadores"]["bloqueos_activos"] == compartida == 5
    assert t["hoy"]["bloqueos"] == 5  # registered today: the same measures
    (top,) = [c for c in t["top_riesgo"] if c["id"] == str(activo.id)]
    assert top["motivo"] == "3 bloqueos activos"
    # by departamento: where the measure is, else where its case is
    potosi = (await client.get("/api/tablero", params={"departamento": "Potosí"})).json()
    sucre = (await client.get("/api/tablero", params={"departamento": "Chuquisaca"})).json()
    assert potosi["indicadores"]["bloqueos_activos"] == 1
    assert sucre["indicadores"]["bloqueos_activos"] == 3


async def test_points_of_a_closed_case_leave_every_overdue_figure(client, institucion, make_user):
    """B4-01 (ruling 1): those of a case under watch stay."""
    hoy = hoy_la_paz()
    async with SessionLocal() as s:
        ent = Entidad(nombre="Unidad cierre B4", nivel=Alcance.nacional, origen=Origen.manual)
        s.add(ent)
        await s.flush()
        cerrado = _nuevo_caso(institucion.id, TipoOrigen.acuerdo, "cerrado")
        vigilado = _nuevo_caso(institucion.id, TipoOrigen.acuerdo, "vigilancia")
        s.add_all([cerrado, vigilado])
        await s.flush()
        for caso in (cerrado, vigilado):
            acuerdo = Acuerdo(id=uuid.uuid4(), caso_id=caso.id, origen=Origen.manual)
            s.add(acuerdo)
            await s.flush()
            s.add_all(
                [
                    Demanda(
                        caso_id=caso.id, numero=1, texto="Vencida", entidad_responsable_id=ent.id,
                        plazo=hoy - timedelta(days=2), origen=Origen.manual,
                    ),
                    Demanda(
                        caso_id=caso.id, numero=2, texto="Pronto", entidad_responsable_id=ent.id,
                        plazo=hoy + timedelta(days=2), origen=Origen.manual,
                    ),
                    Compromiso(
                        acuerdo_id=acuerdo.id, texto="Vencido", entidad_responsable_id=ent.id,
                        fecha_limite=hoy - timedelta(days=2), origen=Origen.manual,
                    ),
                ]
            )  # fmt: skip
        await s.commit()
    t = (await _get(client, make_user)).json()
    i = t["indicadores"]
    assert (i["demandas_vencidas"], i["compromisos_vencidos"]) == (1, 1)
    # «Ver cuáles» opens the same two: the list also leaves the closed case's out
    lista = (await client.get("/api/compromisos", params={"situacion": "vencido"})).json()
    assert len(lista["items"]) == 2
    assert t["proximos_7"]["demandas"] == 1 and i["compromisos_seguimiento"] == 1
    assert sum(v["demandas"] + v["compromisos"] for v in t["vencimientos_semanas"]) == 1
    (fila,) = [c for c in t["cumplimiento_por_entidad"] if c["entidad"] == "Unidad cierre B4"]
    # the closed case's three are in no column: the row is the case under watch alone
    assert fila == {
        "entidad": "Unidad cierre B4", "total": 3, "cumplidos": 0, "en_curso": 1, "vencidos": 2,
    }  # fmt: skip


async def test_escalation_bars_add_up_to_the_figure(client, institucion, make_user):
    """B4-38: a ministro-level cargo is the top of the ladder (Gabinete's bar), a closed case's
    escalation is in no figure, and each level says in how many cases its points are."""
    hoy = hoy_la_paz()
    now = datetime.now(LA_PAZ)
    abierto = _nuevo_caso(institucion.id, TipoOrigen.acuerdo, "acuerdo")
    cerrado = _nuevo_caso(institucion.id, TipoOrigen.acuerdo, "cerrado")
    await _guardar(abierto, cerrado)
    async with SessionLocal() as s:
        mini = Cargo(nombre="Min B4", nivel="ministro", institucion_id=institucion.id, activo=True)
        dire = Cargo(nombre="Dir B4", nivel="direccion", institucion_id=institucion.id, activo=True)
        s.add_all([mini, dire])
        await s.flush()
        puntos = [
            Demanda(
                id=uuid.uuid4(), caso_id=caso.id, numero=n, texto=f"D{n}",
                plazo=hoy - timedelta(days=30), origen=Origen.manual,
            )
            for caso, n in ((abierto, 1), (abierto, 2), (abierto, 3), (cerrado, 1))
        ]  # fmt: skip
        s.add_all(puntos)
        await s.flush()
        for d, cargo in zip(puntos, (mini, mini, dire, dire), strict=True):
            s.add(
                Escalamiento(
                    caso_id=d.caso_id, objeto_tipo="demanda", objeto_id=d.id,
                    motivo="plazo_vencido", escalon=0, cargo_id=cargo.id, iniciado_at=now,
                    ultimo_aviso_at=now, avisados=[str(cargo.id)],
                )
            )  # fmt: skip
        await s.commit()
    analista = await make_user(Rol.analista)
    await login(client, analista.email)
    t = (await client.get("/api/tablero")).json()
    assert t["escalamientos_por_nivel"] == {"direccion": 1, "viceministerio": 0, "gabinete": 2}
    assert t["indicadores"]["escalamientos_abiertos"] == 3
    assert t["escalamientos_casos_por_nivel"] == {
        "direccion": 1,
        "viceministerio": 0,
        "gabinete": 1,
    }
    async with SessionLocal() as s:
        assert await consultas.escalados_gabinete(s, analista) == 1  # Hoy's «Escalados a Gabinete»


async def test_gabinete_row_counts_a_case_under_watch_as_hoy_does(client, institucion, make_user):
    """Review round: what a case under watch has escalated stays (ruling 1); the cases of the
    Gabinete row are Hoy's «Escalados a Gabinete» with it too."""
    now = datetime.now(LA_PAZ)
    vigilado = _nuevo_caso(institucion.id, TipoOrigen.acuerdo, "vigilancia")
    cerrado = _nuevo_caso(institucion.id, TipoOrigen.acuerdo, "cerrado")
    await _guardar(vigilado, cerrado)
    async with SessionLocal() as s:
        mini = Cargo(nombre="Min vig", nivel="ministro", institucion_id=institucion.id, activo=True)
        s.add(mini)
        await s.flush()
        for caso in (vigilado, cerrado):
            d = Demanda(
                id=uuid.uuid4(), caso_id=caso.id, numero=1, texto="D",
                plazo=hoy_la_paz() - timedelta(days=30), origen=Origen.manual,
            )  # fmt: skip
            s.add(d)
            await s.flush()
            s.add(
                Escalamiento(
                    caso_id=caso.id, objeto_tipo="demanda", objeto_id=d.id,
                    motivo="plazo_vencido", escalon=0, cargo_id=mini.id, iniciado_at=now,
                    ultimo_aviso_at=now, avisados=[str(mini.id)],
                )
            )  # fmt: skip
        await s.commit()
    analista = await make_user(Rol.analista)
    await login(client, analista.email)
    t = (await client.get("/api/tablero")).json()
    async with SessionLocal() as s:
        de_hoy = await consultas.escalados_gabinete(s, analista)
    assert t["escalamientos_casos_por_nivel"]["gabinete"] == de_hoy == 1
    assert t["indicadores"]["escalamientos_abiertos"] == 1


async def test_compromisos_list_takes_the_departamento_of_the_tablero(
    client, institucion, make_user
):
    """B4-34: «Ver cuáles» with a departamento chosen opens that departamento's items."""
    hoy = hoy_la_paz()
    potosi = _nuevo_caso(institucion.id, TipoOrigen.pliego, "en_atencion", municipio="050101")
    sucre = _nuevo_caso(institucion.id, TipoOrigen.pliego, "en_atencion", municipio="010101")
    await _guardar(potosi, sucre)
    await _guardar(
        *(
            Demanda(
                caso_id=c.id, numero=1, texto=t, plazo=hoy - timedelta(days=1), origen=Origen.manual
            )
            for c, t in ((potosi, "De Potosí"), (sucre, "De Sucre"))
        )
    )
    await login(client, (await make_user(Rol.analista)).email)
    vencidas = {"situacion": "vencido", "tipo": "demanda"}
    todas = (await client.get("/api/compromisos", params=vencidas)).json()
    assert {i["texto"] for i in todas["items"]} == {"De Potosí", "De Sucre"}
    r = await client.get("/api/compromisos", params={**vencidas, "departamento": "Potosí"})
    assert [i["texto"] for i in r.json()["items"]] == ["De Potosí"]
    assert r.json()["resumen"]["vencido"] == 1
    t = (await client.get("/api/tablero", params={"departamento": "Potosí"})).json()
    assert t["indicadores"]["demandas_vencidas"] == 1  # the figure the link comes from
    r = await client.get("/api/compromisos", params={"departamento": "Narnia"})
    assert r.status_code == 422


async def test_cases_of_the_week_use_the_date_of_the_weekly_chart(
    client, institucion, make_user, monkeypatch
):
    """B4-17: «+N esta semana» is the last bar of «Entradas y riesgo por semana» (the case's
    start date, else the day it was registered), as Hoy counts it."""
    hoy = hoy_la_paz()
    # one day for the whole test, and arrivals at noon: no midnight of La Paz in between
    monkeypatch.setattr("app.services.tablero.hoy_la_paz", lambda: hoy)
    mediodia = datetime.combine(hoy, time(12), tzinfo=LA_PAZ)
    lunes = hoy - timedelta(days=hoy.weekday())
    antiguos = [_nuevo_caso(institucion.id, TipoOrigen.pliego, "en_atencion") for _ in "ab"]
    for c in antiguos:  # registered today, started before this week
        c.fecha_inicio, c.created_at = lunes - timedelta(days=10), mediodia
    de_hoy = _nuevo_caso(institucion.id, TipoOrigen.conflicto, "conflicto")  # registered long ago
    de_hoy.fecha_inicio = hoy
    de_hoy.created_at = mediodia - timedelta(days=30)
    sin_fecha = _nuevo_caso(institucion.id, TipoOrigen.acuerdo, "acuerdo")
    sin_fecha.created_at = mediodia
    await _guardar(*antiguos, de_hoy, sin_fecha)
    t = (await _get(client, make_user)).json()
    ultima = t["serie_semanal"][-1]
    assert t["indicadores"]["casos_semana"] == 2
    assert ultima["pliego"] + ultima["acuerdo"] + ultima["conflicto"] == 2
    assert t["indicadores"]["nuevos_hoy"] == 3  # arrival: the three registered today


async def test_seven_days_and_new_this_week_are_hoys_numbers(client, institucion, make_user):
    """B4-06, B4-07, B4-17: «Lo que viene en 7 días» is today and the six days after, with what
    is «incumplido» and nothing of a closed case: the number Hoy gives; so is «esta semana»."""
    hoy = hoy_la_paz()
    abierto = _nuevo_caso(institucion.id, TipoOrigen.acuerdo, "acuerdo")
    cerrado = _nuevo_caso(institucion.id, TipoOrigen.acuerdo, "cerrado")
    acuerdo = Acuerdo(id=uuid.uuid4(), caso_id=abierto.id, origen=Origen.manual)
    await _guardar(abierto, cerrado)

    def punto(caso, n, dias, **kw):
        return Demanda(
            caso_id=caso.id, numero=n, texto=f"D{n}", plazo=hoy + timedelta(days=dias),
            origen=Origen.manual, **kw,
        )  # fmt: skip

    await _guardar(
        acuerdo,
        punto(abierto, 1, 0),
        punto(abierto, 2, 6, estado=EstadoDemanda.incumplida),
        punto(abierto, 3, 7),  # the eighth day: out
        punto(cerrado, 1, 1),  # closed case: out
    )
    await _guardar(
        Compromiso(
            acuerdo_id=acuerdo.id, texto="C", fecha_limite=hoy + timedelta(days=6),
            origen=Origen.manual,
        )
    )  # fmt: skip
    await login(client, (await make_user(Rol.analista)).email)
    t = (await client.get("/api/tablero")).json()
    de_hoy = (await client.get("/api/urgente/tablero")).json()
    assert (t["proximos_7"]["demandas"], t["proximos_7"]["compromisos"]) == (2, 1)
    assert t["indicadores"]["demandas_vencen_7"] == 2
    assert de_hoy["plazos"]["vencen_7"] == 3
    assert de_hoy["casos"]["nuevos_semana"] == t["indicadores"]["casos_semana"] == 2


async def test_departamento_filter_of_compromisos_keeps_rule_8(client, institucion, make_user):
    """B4-34: the filter narrows what the user already sees; it opens nothing of another
    institution, nor of another unit for an enlace."""
    hoy = hoy_la_paz()
    async with SessionLocal() as s:
        otra = Entidad(nombre="Otra institución B4", nivel=Alcance.nacional, origen=Origen.manual)
        mia = Entidad(nombre="Unidad propia dep B4", nivel=Alcance.nacional, origen=Origen.manual)
        ajena = Entidad(nombre="Unidad ajena dep B4", nivel=Alcance.nacional, origen=Origen.manual)
        s.add_all([otra, mia, ajena])
        await s.flush()
        propio = _nuevo_caso(institucion.id, TipoOrigen.pliego, "en_atencion", municipio="050101")
        de_otra = _nuevo_caso(otra.id, TipoOrigen.pliego, "en_atencion", municipio="050101")
        s.add_all([propio, de_otra])
        await s.flush()
        for caso, texto, ent in (
            (propio, "Mío de Potosí", mia),
            (propio, "De otra unidad", ajena),
            (de_otra, "De otra institución", mia),
        ):
            s.add(
                Demanda(
                    caso_id=caso.id, numero=1 if ent is mia else 2, texto=texto,
                    plazo=hoy - timedelta(days=1), entidad_responsable_id=ent.id,
                    origen=Origen.manual,
                )
            )  # fmt: skip
        await s.commit()
    potosi = {"departamento": "Potosí"}
    await login(client, (await make_user(Rol.analista)).email)
    textos = {
        i["texto"] for i in (await client.get("/api/compromisos", params=potosi)).json()["items"]
    }
    assert textos == {"Mío de Potosí", "De otra unidad"}
    await login(client, (await make_user(Rol.entidad, entidad_id=mia.id)).email)
    textos = {
        i["texto"] for i in (await client.get("/api/compromisos", params=potosi)).json()["items"]
    }
    assert textos == {"Mío de Potosí"}
