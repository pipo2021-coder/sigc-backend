"""`reporte_parte.cargar`: the parte's cases read from stored data (rule 8, no per-case queries)."""

import uuid
from datetime import datetime, timedelta

from app.core.dates import LA_PAZ
from app.core.db import SessionLocal
from app.models import Entidad, Evento, RiesgoHistorial, Seguimiento
from app.models.base import Alcance, Origen
from app.models.caso import TipoOrigen
from app.services import reporte_parte
from tests.test_tablero import _nuevo_caso

AHORA = datetime(2026, 11, 17, 7, 0, tzinfo=LA_PAZ)
HOY = AHORA.date()


async def _add(*rows):
    async with SessionLocal() as s:
        s.add_all(rows)
        await s.commit()


async def _caso(inst, estado="conflicto", fase="confrontacion", **kw):
    c = _nuevo_caso(inst.id, TipoOrigen.conflicto, estado, fase)
    for k, v in kw.items():
        setattr(c, k, v)
    await _add(c)
    return c


def _lista(*items):
    return {"items": list(items), "observacion": [], "ayer": []}


def _item(caso, tipo="demanda_por_vencer", **extra):
    base = {
        "tipo": tipo,
        "caso": {"id": str(caso.id), "titulo": caso.titulo},
        "plazo": None,
        "textos": {"que_piden": "agua potable", "recomienda": "Reunirse hoy"},
        "quien_lo_tiene": {
            "unidad": "Dirección de Agua",
            "cargo": "Director",
            "titular": "Ana Rojas",
            "desde": (AHORA - timedelta(days=4)).isoformat(),
            "respondio": False,
        },
    }
    return base | extra


async def _cargar(inst, lista=None):
    async with SessionLocal() as s:
        return await reporte_parte.cargar(s, inst.id, lista or _lista(), HOY, AHORA)


def _ids(r):
    return {e.caso.id for e in r["acciones"]}


async def test_solo_casos_de_la_institucion(institucion):
    otra = Entidad(
        nombre=f"Otra {uuid.uuid4().hex[:6]}", nivel=Alcance.nacional, origen=Origen.manual
    )
    await _add(otra)
    mio, ajeno = await _caso(institucion, fase="crisis"), await _caso(otra, fase="crisis")
    r = await _cargar(institucion)
    assert str(mio.id) in _ids(r) and str(ajeno.id) not in _ids(r)


async def test_cerrado_y_vigilancia_no_entran(institucion):
    cerrado = await _caso(institucion, "cerrado", "crisis")
    vig = await _caso(institucion, "vigilancia", "crisis")
    r = await _cargar(institucion)
    assert not ({str(cerrado.id), str(vig.id)} & _ids(r))
    assert r["sin_novedad"] == 0


async def test_riesgo_ayer_viene_de_historial(institucion):
    c = await _caso(institucion, fase=None, riesgo_calculado=0.8)
    await _add(RiesgoHistorial(caso_id=c.id, fecha=HOY - timedelta(days=1), riesgo=0.3))
    r = await _cargar(institucion)
    e = next(e for e in r["acciones"] if e.caso.id == str(c.id))
    assert (e.regla, e.caso.riesgo_ayer) == ("subio", 0.3)


async def test_donde_sale_de_quien_lo_tiene(institucion):
    c = await _caso(institucion, fase="crisis", created_at=AHORA - timedelta(days=12))
    r = await _cargar(institucion, _lista(_item(c)))
    p = r["acciones"][0].caso
    assert p.donde.dias_desde_ingreso == 12
    assert (p.donde.unidad, p.donde.dias_ahi) == ("Dirección de Agua", 4)
    assert (p.encargado, p.pide, p.recomienda) == (
        "Ana Rojas, Director",
        "agua potable",
        "Reunirse hoy",
    )


async def test_sin_ubicacion_si_no_hay_item(institucion):
    await _caso(institucion, fase="crisis")
    p = (await _cargar(institucion))["acciones"][0].caso
    assert (p.donde, p.encargado, p.pide, p.recomienda) == (None, None, None, None)


async def test_varios_items_toma_el_mas_antiguo(institucion):
    c = await _caso(institucion, fase="crisis")
    viejo = _item(c, textos={"que_piden": "viejo", "recomienda": None})
    viejo["quien_lo_tiene"]["desde"] = (AHORA - timedelta(days=9)).isoformat()
    r = await _cargar(institucion, _lista(_item(c), viejo))
    assert r["acciones"][0].caso.pide == "viejo"


def _en(h):
    return {"fecha": (AHORA + timedelta(hours=h)).isoformat(), "texto": f"en {h} h"}


async def _anunciado(inst, caso=None, horas=60, **kw):
    ev = Evento(
        id=uuid.uuid4(), tipo_evento_id="bloqueo", estado="anunciado", institucion_id=inst.id,
        inicio=AHORA + timedelta(hours=horas), caso_id=caso.id if caso else None,
        origen=Origen.manual, **kw,
    )  # fmt: skip
    await _add(ev)
    return ev


async def test_viene_lineas_exactas_ventana_y_tope_de_5(institucion):
    otra = Entidad(
        nombre=f"Otra {uuid.uuid4().hex[:6]}", nivel=Alcance.nacional, origen=Origen.manual
    )
    await _add(otra)
    casos = [await _caso(institucion, fase=None) for _ in range(6)]
    # 24 h and 80 h are outside the 48-72 h window; 50..55 h inside (six, cap is five)
    items = [_item(c, plazo=_en(h)) for c, h in zip(casos, (24, 50, 51, 52, 53, 80), strict=True)]
    items.append(_item(casos[0], tipo="medida_anunciada", plazo=_en(60)))  # never a point deadline
    await _anunciado(institucion, horas=49, ruta="Ruta 4")
    await _anunciado(otra, horas=49, ruta="Ruta ajena")  # another institution: never
    await _anunciado(institucion, horas=100, ruta="Ruta lejana")  # outside the window
    r = await _cargar(institucion, _lista(*items))
    assert [v["mail"] for v in r["viene"]] == [
        "medida de presión anunciada, Ruta 4",
        *[f"vence plazo de {c.titulo}" for c in casos[1:5]],
    ]


async def test_caso_en_acciones_no_aparece_en_viene(institucion):
    c = await _caso(institucion, fase=None)
    items = [_item(c, plazo=_en(24)), _item(c, plazo=_en(60))]
    ev = await _anunciado(institucion, c, horas=65)
    r = await _cargar(institucion, _lista(*items))
    assert [e.regla for e in r["acciones"]] == ["vence"]
    assert r["viene"] == [] and ev


async def test_escalado_sin_respuesta_segun_respondio(institucion):
    sin, con = await _caso(institucion, fase=None), await _caso(institucion, fase=None)
    esc = lambda c, ok: _item(  # noqa: E731
        c, tipo="escalado_en_gabinete", cuando=AHORA.isoformat(),
        quien_lo_tiene={"unidad": "U", "cargo": "C", "desde": None, "respondio": ok},
    )  # fmt: skip
    r = await _cargar(institucion, _lista(esc(sin, False), esc(con, True)))
    assert [(e.caso.id, e.regla) for e in r["acciones"]] == [(str(sin.id), "vence")]
    assert r["acciones"][0].motivo == "escalado sin respuesta"


async def test_desde_vacio_da_dias_ahi_none(institucion):
    c = await _caso(institucion, fase="crisis")
    item = _item(c)
    item["quien_lo_tiene"]["desde"] = None
    p = (await _cargar(institucion, _lista(item)))["acciones"][0].caso
    assert (p.donde.unidad, p.donde.dias_ahi) == ("Dirección de Agua", None)


async def test_dias_sin_avance_usa_ultimo_seguimiento_o_updated_at(institucion):
    con = await _caso(institucion, fase="crisis", updated_at=AHORA - timedelta(days=30))
    sin = await _caso(institucion, fase="crisis", updated_at=AHORA - timedelta(days=9))
    fechas = (HOY - timedelta(days=12), HOY - timedelta(days=4))  # max wins
    await _add(*(Seguimiento(caso_id=con.id, fecha=f, origen=Origen.manual) for f in fechas))
    r = await _cargar(institucion)
    dias = {e.caso.id: e.caso.dias_sin_avance for e in r["acciones"]}
    assert dias == {str(con.id): 4, str(sin.id): 9}


async def test_movimiento_cuenta_casos_nuevos_escalados_y_vigilancia(institucion):
    otra = Entidad(
        nombre=f"Otra {uuid.uuid4().hex[:6]}", nivel=Alcance.nacional, origen=Origen.manual
    )
    await _add(otra)
    reciente = AHORA - timedelta(hours=3)
    nuevo = await _caso(institucion, fase=None, created_at=reciente)
    viejo = await _caso(institucion, fase=None, created_at=AHORA - timedelta(days=5))
    await _caso(institucion, "vigilancia", None, updated_at=reciente)
    await _caso(institucion, "vigilancia", None, updated_at=AHORA - timedelta(days=3))  # old
    await _caso(otra, "vigilancia", None, updated_at=reciente)  # another institution
    await _caso(otra, fase=None, created_at=reciente)  # another institution
    hoy_ = (nuevo, reciente.isoformat())
    items = [  # two items of one case count once; an old escalation does not count
        _item(nuevo, tipo="escalado_en_gabinete", cuando=hoy_[1]),
        _item(nuevo, tipo="escalado_en_gabinete", cuando=hoy_[1]),
        _item(viejo, tipo="escalado_en_gabinete", cuando=(AHORA - timedelta(days=4)).isoformat()),
    ]
    r = await _cargar(institucion, _lista(*items))
    assert r["movimiento"] == "1 nuevo · 1 escaló · 1 a vigilancia"
