"""B1-02 / rule 7: an analyst's «Sí, estuvo bien» (or Confirmar) validates what the system's
proposal created; the change is audited under the analyst."""

import uuid

from sqlalchemy import select

from app.core.db import SessionLocal
from app.models import Auditoria, Caso, Demanda, Evento, Propuesta
from app.models.base import Calidad, Rol
from app.services import aprobacion_automatica as aa
from app.services import reversion
from tests.test_aprobacion_automatica import _Siempre
from tests.test_autonomia_detector import (  # noqa: F401 (fixtures)
    _auto,
    destinos,
    duena,
    encendido,
    limpio,
    siempre_muestra,
    tipos_apagados,
)
from tests.test_medios_aprobacion import _propuesta


async def _validado_por(objeto_tipo, objeto_id, analista) -> bool:
    async with SessionLocal() as s:
        filas = await s.scalars(
            select(Auditoria).where(
                Auditoria.objeto_tipo == objeto_tipo,
                Auditoria.objeto_id == str(objeto_id),
                Auditoria.accion == "actualizar",
                Auditoria.usuario_id == analista.id,
            )
        )
        return any((f.despues or {}).get("calidad") == "validado" for f in filas)


async def _calidades(caso_id):
    async with SessionLocal() as s:
        caso = await s.get(Caso, caso_id)
        demandas = list(await s.scalars(select(Demanda).where(Demanda.caso_id == caso_id)))
    return caso.calidad, [d.calidad for d in demandas]


async def test_right_sample_validates_the_case_and_its_demands(encendido, make_user):  # noqa: F811
    analista = await make_user(Rol.analista)
    p, caso = await _auto()
    calidad, demandas = await _calidades(caso.id)
    assert calidad == Calidad.original and demandas and set(demandas) == {Calidad.original}
    async with SessionLocal() as s:
        await aa.revisar_muestra(s, p.id, True, analista)
        await s.commit()
    calidad, demandas = await _calidades(caso.id)
    assert calidad == Calidad.validado and set(demandas) == {Calidad.validado}
    assert await _validado_por("caso", caso.id, analista)


async def test_confirm_case_validates_it(encendido, make_user):  # noqa: F811
    analista = await make_user(Rol.analista)
    p, caso = await _auto()
    async with SessionLocal() as s:
        await aa.confirmar(s, await s.get(Propuesta, p.id), analista)
        await s.commit()
    calidad, demandas = await _calidades(caso.id)
    assert calidad == Calidad.validado and set(demandas) == {Calidad.validado}


async def test_confirm_press_fact_validates_its_event(duena, make_user):  # noqa: F811
    analista = await make_user(Rol.analista)
    p = await _propuesta(duena)
    async with SessionLocal() as s:
        p = await s.get(Propuesta, p.id)
        assert await aa.intentar(s, p, _Siempre())
        await s.commit()
    async with SessionLocal() as s:
        p = await s.get(Propuesta, p.id)
        filas = await reversion.filas_de(s, p)
        (evento_id,) = {uuid.UUID(f.objeto_id) for f in filas if f.objeto_tipo == "evento"}
        assert (await s.get(Evento, evento_id)).calidad == Calidad.original
        await aa.confirmar(s, p, analista)
        await s.commit()
    async with SessionLocal() as s:
        assert (await s.get(Evento, evento_id)).calidad == Calidad.validado
    assert await _validado_por("evento", evento_id, analista)


async def _validaciones(analista) -> int:
    async with SessionLocal() as s:
        filas = await s.scalars(
            select(Auditoria).where(
                Auditoria.accion == "actualizar", Auditoria.usuario_id == analista.id
            )
        )
        return sum((f.despues or {}).get("calidad") == "validado" for f in filas)


async def test_wrong_sample_validates_nothing(encendido, make_user):  # noqa: F811
    analista = await make_user(Rol.analista)
    p, caso = await _auto()
    async with SessionLocal() as s:
        await aa.revisar_muestra(s, p.id, False, analista, motivo="No es un pliego de este caso.")
        await s.commit()
    assert await _validaciones(analista) == 0


async def test_second_confirm_validates_nothing_more(encendido, make_user):  # noqa: F811
    analista = await make_user(Rol.analista)
    p, caso = await _auto()
    async with SessionLocal() as s:
        await aa.confirmar(s, await s.get(Propuesta, p.id), analista)
        await s.commit()
    primera = await _validaciones(analista)
    assert primera > 0
    async with SessionLocal() as s:
        await aa.confirmar(s, await s.get(Propuesta, p.id), analista)
        assert await aa.validar_aplicado(s, await s.get(Propuesta, p.id), analista) == 0
        await s.commit()
    assert await _validaciones(analista) == primera
