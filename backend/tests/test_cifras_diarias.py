import uuid
from datetime import timedelta

from sqlalchemy import func, select

from app.agents.recomendador.agent import lector
from app.core.db import SessionLocal
from app.models import Cargo, CifraDiaria, Entidad, Escalamiento
from app.models.base import Alcance, Origen
from app.models.demanda import EstadoDemanda
from app.models.escalamiento import MotivoEscalamiento
from app.services import cifras_diarias, reporte_partes, urgencias
from tests.test_urgencias import AHORA, HOY, _add, _caso, _dem, _ev

AGRO = "VICEMINISTERIO DE DESARROLLO AGROPECUARIO Y AGROFORESTAL"


async def _estructura(inst):
    """gabinete <- vice agro <- dirección; an entity under tuición of the vice; one own unit."""
    gab = Cargo(
        nombre="Jefe de Gabinete",
        nivel="gabinete",
        unidad="JEFATURA DE GABINETE",
        institucion_id=inst.id,
        activo=True,
        por_defecto=True,
    )
    await _add(gab)
    vice = Cargo(
        nombre="Viceministro",
        nivel="viceministerio",
        unidad=AGRO,
        institucion_id=inst.id,
        superior_id=gab.id,
        activo=True,
    )
    await _add(vice)
    dire = Cargo(
        nombre="Director",
        nivel="direccion",
        unidad="DIRECCIÓN GENERAL DE PRODUCCIÓN",
        institucion_id=inst.id,
        superior_id=vice.id,
        activo=True,
    )
    propia = Entidad(
        nombre="DIRECCIÓN GENERAL DE PRODUCCIÓN AGRÍCOLA",
        nivel=Alcance.nacional,
        origen=Origen.manual,
    )
    tutelada = Entidad(
        nombre=f"Soberanía Alimentaria {uuid.uuid4().hex[:4]}",
        sigla="IPDSA",
        nivel=Alcance.nacional,
        origen=Origen.manual,
        bajo_tuicion=True,
        cargo_tutor_id=vice.id,
    )
    await _add(dire, propia, tutelada)
    return gab, vice, dire, propia, tutelada


async def _datos(inst):
    gab, vice, dire, propia, tutelada = await _estructura(inst)
    caso = await _caso(inst)
    ayer, manana, lejos = HOY - timedelta(days=1), HOY + timedelta(days=1), HOY + timedelta(days=10)
    d_venc = _dem(caso, ayer, 1, cargo_competente_id=dire.id, entidad_responsable_id=propia.id)
    d_tui = _dem(caso, ayer, 2, entidad_responsable_id=tutelada.id)
    d_48 = _dem(caso, manana, 3, cargo_competente_id=dire.id, entidad_responsable_id=propia.id)
    d_lejos = _dem(caso, lejos, 4, cargo_competente_id=dire.id)
    d_desp = _dem(caso, lejos, 5, cargo_competente_id=gab.id)
    d_cerrada = _dem(caso, ayer, 6, cargo_competente_id=dire.id, estado=EstadoDemanda.cumplida)
    await _add(d_venc, d_tui, d_48, d_lejos, d_desp, d_cerrada)
    return {"caso": caso, "gab": gab, "vice": vice, "dire": dire, "d_venc": d_venc}


async def _calcular(inst):
    user = lector(inst.id)
    async with SessionLocal() as s:
        lista = await urgencias.armar(s, user, AHORA)
        return lista, await cifras_diarias.calcular(s, user, lista, HOY)


async def test_pending_by_viceministerio_with_tuicion_breakdown(institucion):
    await _datos(institucion)
    _, c = await _calcular(institucion)
    vm = {v["corto"]: v for v in c["viceministerios"]}
    agro = vm["Desarrollo Agropecuario"]
    assert agro["nombre"] == AGRO
    assert (agro["pendientes"], agro["vencidos"], agro["vencen_48h"]) == (4, 2, 1)
    # plazos vencidos desde ayer: 1 día de retraso; sin vencidos el retraso es None
    assert agro["tuicion"] == [
        {"entidad": "IPDSA", "pendientes": 1, "vencidos": 1, "retraso_max": 1, "retraso_prom": 1}
    ]
    assert agro["propios"] == {
        "pendientes": 3, "vencidos": 1, "retraso_max": 1, "retraso_prom": 1
    }  # fmt: skip
    assert (agro["retraso_max"], agro["retraso_prom"]) == (1, 1)
    assert vm["Despacho y Gabinete"]["retraso_max"] is None
    assert vm["Despacho y Gabinete"]["pendientes"] == 1
    assert c["viceministerios"][-1]["corto"] == "Despacho y Gabinete"  # own row, last


async def test_overdue_by_unit_names_entities_by_sigla(institucion):
    await _datos(institucion)
    _, c = await _calcular(institucion)
    assert c["vencidos_por_unidad"] == [
        {"unidad": "IPDSA", "vencidos": 1, "viceministerio": "Desarrollo Agropecuario"},
        {
            "unidad": "Producción agrícola",
            "vencidos": 1,
            "viceministerio": "Desarrollo Agropecuario",
        },
    ]


async def test_figures_add_up_like_the_report_summary(institucion):
    d = await _datos(institucion)
    await _add(
        _ev(institucion, d["caso"], inicio=AHORA - timedelta(hours=3)),
        _ev(institucion, None, inicio=AHORA - timedelta(hours=5)),
    )
    lista, c = await _calcular(institucion)
    p = reporte_partes.armar(lista)
    t = c["totales"]
    assert (t["vencidos"], t["vencen_48h"], t["bloqueos"]) == (
        p["vencidos"],
        p["por_vencer"],
        p["activos"],
    )
    assert sum(v["vencidos"] for v in c["viceministerios"]) == t["vencidos"]
    assert sum(v["vencen_48h"] for v in c["viceministerios"]) == t["vencen_48h"]
    assert sum(b["con_caso"] + b["sin_caso"] for b in c["bloqueos"]) == t["bloqueos"] == 2
    assert sum(u["vencidos"] for u in c["vencidos_por_unidad"]) == t["vencidos"]


async def test_escalations_by_rung_press_apart_and_resolved_left_out(institucion):
    d = await _datos(institucion)
    caso = d["caso"]
    ev = _ev(institucion, caso, inicio=AHORA - timedelta(hours=1))
    await _add(ev)
    m = MotivoEscalamiento
    await _add(
        Escalamiento(
            caso_id=caso.id,
            objeto_tipo="demanda",
            objeto_id=d["d_venc"].id,
            motivo=m.plazo_vencido,
            cargo_id=d["vice"].id,
            iniciado_at=AHORA,
        ),
        Escalamiento(
            caso_id=caso.id,
            objeto_tipo="demanda",
            objeto_id=d["d_venc"].id,
            motivo=m.respuesta_incompleta,
            cargo_id=d["dire"].id,
            iniciado_at=AHORA,
            resuelto_at=AHORA,
        ),
        Escalamiento(
            caso_id=caso.id,
            objeto_tipo="evento",
            objeto_id=ev.id,
            motivo=m.evento_medios,
            cargo_id=d["gab"].id,
            iniciado_at=AHORA,
        ),
    )
    _, c = await _calcular(institucion)
    assert c["escalamientos"] == [
        {"corto": "Desarrollo Agropecuario", "direccion": 0, "viceministerio": 1, "gabinete": 0}
    ]
    assert c["escalamientos_prensa"] == 1 and c["totales"]["escalamientos"] == 2
    assert c["totales"]["gabinete"] == 1  # the press one, at the top rung


def test_blockades_by_department_like_the_report_list():
    con = {"tipo": "bloqueo_activo", "caso": {"id": "a"}, "donde": {"departamento": "Oruro"}}
    abc = {
        "tipo": "bloqueo_activo",
        "caso": None,
        "donde": {"texto": "Ruta 4 · tramo LIMTE ORURO – CONFITAL (COCHABAMBA) · km 6.6 del tramo"},
    }
    nada = {"tipo": "bloqueo_activo", "caso": None, "donde": None}
    otro = {"tipo": "medida_anunciada", "caso": None, "donde": {"departamento": "Beni"}}
    filas = cifras_diarias.bloqueos_por_departamento([con, abc, nada, otro])
    deptos = {f["departamento"]: f for f in filas}
    assert deptos["Oruro"] == {"departamento": "Oruro", "con_caso": 1, "sin_caso": 0}
    assert deptos["Cochabamba"] == {"departamento": "Cochabamba", "con_caso": 0, "sin_caso": 1}
    assert filas[-1] == {"departamento": "Lugar sin registrar", "con_caso": 0, "sin_caso": 1}
    assert "Beni" not in deptos


async def test_daily_snapshot_is_idempotent_and_read_back(institucion):
    await _datos(institucion)
    async with SessionLocal() as s:
        await cifras_diarias.guardar(s, HOY, AHORA)
        await cifras_diarias.guardar(s, HOY, AHORA)
        n = await s.scalar(
            select(func.count())
            .select_from(CifraDiaria)
            .where(CifraDiaria.institucion_id == institucion.id, CifraDiaria.fecha == HOY)
        )
        foto = await cifras_diarias.foto(s, institucion.id, HOY)
    assert n == 1
    assert foto["totales"]["vencidos"] == 2


def test_change_since_yesterday_per_viceministerio():
    hoy = {
        "viceministerios": [
            {"corto": "Agro", "pendientes": 5, "vencidos": 3},
            {"corto": "Nuevo", "pendientes": 1, "vencidos": 0},
        ],
        "totales": {"vencidos": 3, "pendientes": 6},
    }
    ayer = {
        "viceministerios": [{"corto": "Agro", "pendientes": 4, "vencidos": 3}],
        "totales": {"vencidos": 3, "pendientes": 4},
    }
    v = cifras_diarias.variacion(hoy, ayer)
    assert v["viceministerios"]["Agro"] == {"pendientes": 1, "vencidos": 0}
    assert v["viceministerios"]["Nuevo"] == {"pendientes": 1, "vencidos": 0}
    assert v["totales"]["pendientes"] == 2
    assert cifras_diarias.variacion(hoy, None) is None


def _c(**kw):
    base = {"viceministerios": [], "vencidos_por_unidad": [], "escalamientos": [],
            "escalamientos_prensa": 0, "bloqueos": [],
            "totales": {"pendientes": 0, "vencidos": 0, "bloqueos": 0}}  # fmt: skip
    return {**base, **kw}


def _fila(corto, direccion=0, viceministerio=0, gabinete=0):
    return {"corto": corto, "direccion": direccion, "viceministerio": viceministerio,
            "gabinete": gabinete}  # fmt: skip


def test_escalations_title_looks_at_gabinete_first():
    """B4-08: with the only escalation at Gabinete it read «tiene 0 escalamientos en dirección»."""
    t = cifras_diarias.titulo_escal
    assert t(_c(escalamientos=[_fila("Riego", gabinete=1)])) == (
        "Riego tiene 1 escalamiento en Jefatura de Gabinete"
    )
    filas = [_fila("Riego", direccion=5), _fila("Turismo", viceministerio=1, gabinete=2)]
    assert t(_c(escalamientos=filas)) == "Turismo tiene 2 escalamientos en Jefatura de Gabinete"
    assert t(_c(escalamientos=[_fila("Riego", viceministerio=1)])) == (
        "Riego ya tiene 1 escalamiento en el Viceministerio"
    )
    assert t(_c(escalamientos=[_fila("Riego", direccion=3)])) == (
        "Riego tiene 3 escalamientos en dirección"
    )
    assert t(_c(escalamientos_prensa=1)) == "El escalamiento vigente viene de una nota de prensa"
    assert t(_c(escalamientos_prensa=2)) == "Los 2 escalamientos vienen de notas de prensa"


def test_titles_agree_in_number_with_one():
    """B4-22: «acumula 1 de los 1 vencidos», «tiene 1 de los 1 bloqueos», «sumó 1 vencidos»."""
    v = {"corto": "Riego", "pendientes": 1, "vencidos": 1}
    uno = _c(viceministerios=[v], vencidos_por_unidad=[{"unidad": "Riego", "vencidos": 1}],
             bloqueos=[{"departamento": "Potosí", "con_caso": 1, "sin_caso": 0}],
             totales={"pendientes": 1, "vencidos": 1, "bloqueos": 1})  # fmt: skip
    assert cifras_diarias.titulo_pendientes(uno) == "El único vencido es de Riego"
    assert cifras_diarias.titulo_unidades(uno) == "El único vencido es de Riego"
    assert cifras_diarias.titulo_bloqueos(uno) == "El único bloqueo está en Potosí"
    sin_vencer = _c(
        viceministerios=[{**v, "vencidos": 0}], totales={"pendientes": 1, "vencidos": 0}
    )
    assert cifras_diarias.titulo_pendientes(sin_vencer) == "El único pendiente es de Riego"
    sin_lugar = _c(bloqueos=[{"departamento": cifras_diarias.SIN_LUGAR, "con_caso": 1,
                              "sin_caso": 0}], totales={"bloqueos": 1})  # fmt: skip
    assert cifras_diarias.titulo_bloqueos(sin_lugar) == "El bloqueo no tiene lugar registrado"
    var = {"viceministerios": {"Riego": {"vencidos": 1, "pendientes": 0}}}
    assert cifras_diarias.titulo_cambio(var) == "Riego sumó 1 vencido desde ayer"
    var = {"viceministerios": {"Riego": {"vencidos": -2, "pendientes": 0}}}
    assert cifras_diarias.titulo_cambio(var) == "Riego bajó 2 vencidos desde ayer"
    # several: the wording that was already right stays
    tres = _c(vencidos_por_unidad=[{"unidad": "Riego", "vencidos": 2}],
              bloqueos=[{"departamento": "Potosí", "con_caso": 2, "sin_caso": 0},
                        {"departamento": "Oruro", "con_caso": 1, "sin_caso": 0}],
              totales={"pendientes": 5, "vencidos": 3, "bloqueos": 3})  # fmt: skip
    assert cifras_diarias.titulo_unidades(tres) == "Riego acumula 2 de los 3 vencidos"
    assert cifras_diarias.titulo_bloqueos(tres) == "Potosí tiene 2 de los 3 bloqueos"
    todos = _c(vencidos_por_unidad=[{"unidad": "Riego", "vencidos": 3}],
               bloqueos=[{"departamento": "Potosí", "con_caso": 3, "sin_caso": 0}],
               totales={"pendientes": 5, "vencidos": 3, "bloqueos": 3})  # fmt: skip
    assert cifras_diarias.titulo_unidades(todos) == "Todos los vencidos (3) son de Riego"
    assert cifras_diarias.titulo_bloqueos(todos) == "Los 3 bloqueos están en Potosí"


def test_footnote_says_what_since_yesterday_compares_with():
    """B4-21: «desde ayer» is against the photo taken at 06:40, not against midnight."""
    nota = "«Desde ayer» compara con la foto de ayer a las 06:40."
    assert nota in cifras_diarias.pie([], desde_ayer=True)
    assert nota not in cifras_diarias.pie([])  # nothing to compare with: nothing to explain
    con = cifras_diarias.textos(_c(), {"viceministerios": {}, "totales": {}}, None)
    assert nota in con["pie"] and nota not in cifras_diarias.textos(_c(), None, None)["pie"]


async def test_overdue_by_unit_groups_by_unit_not_by_name(institucion):
    """Review 11: two units with the same short name were one bar in the Resumen and two in
    Plazos."""
    caso = await _caso(institucion)
    gemelas = [
        Entidad(id=uuid.uuid4(), nombre=nombre, nivel=Alcance.nacional, origen=Origen.manual,
                padre_id=institucion.id)
        for nombre in ("Dirección de Riego", "Unidad de Riego")  # both read «Riego»
    ]  # fmt: skip
    await _add(*gemelas)
    await _add(*(_dem(caso, HOY - timedelta(days=2), n, entidad_responsable_id=e.id)
                 for n, e in enumerate(gemelas, 1)))  # fmt: skip
    user = lector(institucion.id)
    async with SessionLocal() as s:
        lista = await urgencias.armar(s, user, AHORA)
        c = await cifras_diarias.calcular(s, user, lista, HOY)
    assert [(x["unidad"], x["vencidos"]) for x in c["vencidos_por_unidad"]] == [
        ("Riego", 1), ("Riego", 1)
    ]  # fmt: skip
