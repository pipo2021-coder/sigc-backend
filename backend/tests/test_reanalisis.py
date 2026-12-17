import itertools
import uuid
from datetime import date

from app.core.db import SessionLocal
from app.models import Propuesta, Respuesta, Seguimiento
from app.models.base import Origen
from app.models.demanda import EstadoDemanda
from app.models.propuesta import EstadoPropuesta
from app.services.reanalisis import casos_viejos, pendientes
from tests.test_escalamiento import (
    _compromiso,
    _escenario,
    _otra_demanda,
    _otra_institucion,
    _set,
)

HOY = date(2026, 10, 29)
_DOC = itertools.count(int(uuid.uuid4().int % 10**9))


async def _pendientes():
    async with SessionLocal() as s:
        return await pendientes(s)


async def _viejos():
    async with SessionLocal() as s:
        return await casos_viejos(s, HOY)


async def _propuesta(agente, objeto_id, estado=EstadoPropuesta.rechazada):
    async with SessionLocal() as s:
        s.add(
            Propuesta(agente=agente, objeto_tipo="x", objeto_id=objeto_id, contenido={},
                      version_prompt="prompt_v1", estado=estado)
        )  # fmt: skip
        await s.commit()


async def _respuesta(demanda_id, fecha=date(2026, 10, 25), evaluacion=None, codice=True):
    async with SessionLocal() as s:
        # Unset rather than None: None would be stored as a JSON null, not SQL NULL.
        extra = {"evaluacion": evaluacion} if evaluacion else {}
        r = Respuesta(
            demanda_id=demanda_id, fecha=fecha, origen=Origen.manual,
            codice_fuente="codice2" if codice else None,
            codice_documento_id=next(_DOC) if codice else None, **extra,
        )  # fmt: skip
        s.add(r)
        await s.commit()
        return r


async def test_competencia_pendiente_solo_sin_decidir(institucion):
    caso, d, dire, *_ = await _escenario(institucion, competente=False)
    decidida = await _otra_demanda(caso.id, numero=2, cargo_id=dire.id)
    respondida_por_humano = await _otra_demanda(caso.id, numero=3)
    await _propuesta("competencia", respondida_por_humano.id)
    cerrada = await _otra_demanda(caso.id, numero=4)
    await _set(type(cerrada), cerrada.id, estado=EstadoDemanda.cumplida)

    ids = set((await _pendientes())["competencia"])
    assert d.id in ids
    assert not ids & {decidida.id, respondida_por_humano.id, cerrada.id}


async def test_evaluador_pendiente_solo_sin_evaluar(institucion):
    caso, d, *_ = await _escenario(institucion)
    nueva = await _respuesta(d.id)
    evaluada = await _respuesta(d.id, evaluacion={"resultado": "satisface"})
    con_propuesta = await _respuesta(d.id)
    await _propuesta("evaluador", con_propuesta.id, EstadoPropuesta.pendiente)

    sin_documento = await _respuesta(d.id, codice=None)  # nothing the agent could read
    otro, d2, *_ = await _escenario(await _otra_institucion())
    de_caso_cerrado = await _respuesta(d2.id)
    await _set(type(otro), otro.id, estado="cerrado")

    ids = set((await _pendientes())["evaluador"])
    assert nueva.id in ids
    assert not ids & {evaluada.id, con_propuesta.id, sin_documento.id, de_caso_cerrado.id}


async def test_casos_viejos_marca_respuesta_y_vencimiento(institucion):
    caso, sin_resp, *_ = await _escenario(institucion, plazo=date(2026, 9, 1))
    con_resp = await _otra_demanda(caso.id, numero=2, plazo=date(2026, 9, 10))
    await _respuesta(con_resp.id, fecha=date(2026, 9, 5))
    sin_plazo = await _otra_demanda(caso.id, numero=3, plazo=None)
    k = await _compromiso(caso.id, date(2026, 10, 1))
    async with SessionLocal() as s:
        s.add(Seguimiento(caso_id=caso.id, fecha=date(2026, 10, 2), origen=Origen.manual))
        await s.commit()

    filas = {f["objeto_id"]: f for f in await _viejos() if f["caso"] == caso.codigo}
    assert filas[str(sin_resp.id)]["tiene_respuesta"] is False
    assert filas[str(sin_resp.id)]["dias_vencido"] == 58
    assert filas[str(con_resp.id)]["tiene_respuesta"] is True
    assert filas[str(con_resp.id)]["ultima_respuesta"] == "2026-09-05"
    assert (
        filas[str(sin_plazo.id)]["plazo"] is None
        and filas[str(sin_plazo.id)]["dias_vencido"] is None
    )
    assert filas[str(k.id)]["tipo"] == "compromiso" and filas[str(k.id)]["dias_vencido"] == 28
    assert {f["ultimo_seguimiento"] for f in filas.values()} == {"2026-10-02"}
    futura = await _otra_demanda(caso.id, numero=5, plazo=date(2026, 11, 3))
    fila = next(f for f in await _viejos() if f["objeto_id"] == str(futura.id))
    assert fila["dias_vencido"] == -5  # negative: days left
    # Unanswered first, oldest deadline first.
    orden = [f["objeto_id"] for f in await _viejos() if f["caso"] == caso.codigo]
    assert orden.index(str(sin_resp.id)) < orden.index(str(con_resp.id))


async def test_historical_proposal_does_not_hide_a_pending_demand(institucion):
    caso, d, *_ = await _escenario(institucion, competente=False)
    async with SessionLocal() as s:
        s.add(Propuesta(agente="competencia", objeto_tipo="competencia_demanda",
                        objeto_id=d.id, contenido={}, historica=True))  # fmt: skip
        await s.commit()
    assert d.id in set((await _pendientes())["competencia"])
