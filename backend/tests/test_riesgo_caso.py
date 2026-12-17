import uuid
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import select

from app.agents.riesgo import rubrica
from app.core.db import SessionLocal
from app.models import Alerta, Caso, Entidad, Propuesta
from app.models.base import Alcance, Origen
from app.models.caso import TipoOrigen
from app.models.propuesta import EstadoPropuesta
from app.services import detalle_propuesta, riesgo_caso
from app.services.propuestas import RevisionError, aprobar_lote, revisar
from app.services.riesgo import recalcular_riesgo
from tests.conftest import codigo_caso


async def _caso(institucion) -> Caso:
    async with SessionLocal() as s:
        caso = Caso(
            id=uuid.uuid4(),
            codigo=codigo_caso(),
            tipo_origen=TipoOrigen.pliego,
            titulo="Bloqueo",
            estado="acuerdo",
            alcance=Alcance.departamental,
            institucion_propietaria_id=institucion.id,
            origen=Origen.manual,
            riesgo_calculado=0.2,
        )
        s.add(caso)
        await s.commit()
        return caso


def _contenido(nivel="alto", numero=0.62):
    puntos = {f: None for f in rubrica.FACTORES}
    puntos.update(medida_presion=3, violencia=1, actor=2, alcance=0)
    return {
        "puntos": puntos,
        "razones": {f: f"Razón de {f}." for f in rubrica.FACTORES},
        "evidencias": {f: f"Cita de {f}" for f in rubrica.FACTORES},
        "medida_estatal": False,
        "evidencia_medida_estatal": None,
        "calculo": {"puntaje": 62, "nivel": nivel, "reglas": [], "provisional": False,
                    "modificador": 0},
        "numero": numero,
        "parecidos": [],
    }  # fmt: skip


async def _proponer(caso, nivel="alto", numero=0.62, estado=EstadoPropuesta.pendiente, vacio=False):
    async with SessionLocal() as s:
        p = Propuesta(
            agente="riesgo", objeto_tipo="riesgo_caso", objeto_id=caso.id,
            version_prompt="prompt_v1",
            contenido={} if vacio else _contenido(nivel, numero), estado=estado,
        )  # fmt: skip
        s.add(p)
        await s.flush()
        if not vacio:
            await riesgo_caso.reflejar(s, p)
        await s.commit()
        return p


async def _caso_ahora(caso_id) -> Caso:
    async with SessionLocal() as s:
        return await s.get(Caso, caso_id, populate_existing=True)


async def _alertas(caso_id):
    async with SessionLocal() as s:
        return (await s.scalars(select(Alerta).where(Alerta.objeto_id == caso_id))).all()


async def test_reflejar_shows_pending_level(institucion):
    caso = await _caso(institucion)
    p = await _proponer(caso)
    k = await _caso_ahora(caso.id)
    assert (k.riesgo_estado, k.riesgo_nivel, k.riesgo_calculado) == ("propuesto", "alto", 0.62)
    assert k.riesgo_propuesta_id == p.id and k.riesgo_validado is None


async def test_approve_validates_and_alerts_on_alto(institucion, make_user):
    caso = await _caso(institucion)
    analista = await make_user()
    p = await _proponer(caso)
    async with SessionLocal() as s:
        await revisar(s, p.id, analista, EstadoPropuesta.aprobada)
    k = await _caso_ahora(caso.id)
    assert (k.riesgo_estado, k.riesgo_validado, k.riesgo_nivel_validado) == (
        "validado", 0.62, "alto",
    )  # fmt: skip
    (a,) = await _alertas(caso.id)
    assert (a.tipo.value, a.nivel.value, a.objeto_tipo) == ("riesgo_alto", "advertencia", "caso")
    assert [d["usuario_id"] for d in a.destinatarios] == [str(analista.id)]


async def test_approve_bajo_makes_no_alert(institucion, make_user):
    caso = await _caso(institucion)
    p = await _proponer(caso, "bajo", 0.1)
    async with SessionLocal() as s:
        await revisar(s, p.id, await make_user(), EstadoPropuesta.aprobada)
    assert await _alertas(caso.id) == []


async def test_correct_sets_band_center_and_reason(institucion, make_user):
    caso = await _caso(institucion)
    p = await _proponer(caso, "bajo", 0.1)
    async with SessionLocal() as s:
        p = await revisar(
            s, p.id, await make_user(), EstadoPropuesta.corregida,
            {"nivel": "critico"}, "Hubo muertos en la zona",
        )  # fmt: skip
    k = await _caso_ahora(caso.id)
    assert (k.riesgo_calculado, k.riesgo_nivel, k.riesgo_estado) == (0.87, "critico", "validado")
    assert (k.riesgo_validado, k.riesgo_nivel_validado) == (0.87, "critico")
    assert p.correccion == {"nivel": "critico"} and p.motivo == "Hubo muertos en la zona"
    assert [a.nivel.value for a in await _alertas(caso.id)] == ["critica"]


async def test_correct_rejects_bad_level(institucion, make_user):
    caso = await _caso(institucion)
    p = await _proponer(caso)
    async with SessionLocal() as s:
        with pytest.raises(RevisionError):
            await revisar(
                s, p.id, await make_user(), EstadoPropuesta.corregida, {"nivel": "enorme"}, "x"
            )


async def test_reject_restores_last_validated(institucion, make_user):
    caso = await _caso(institucion)
    user = await make_user()
    p1 = await _proponer(caso, "medio", 0.37)
    async with SessionLocal() as s:
        await revisar(s, p1.id, user, EstadoPropuesta.aprobada)
    p2 = await _proponer(caso, "critico", 0.9)
    assert (await _caso_ahora(caso.id)).riesgo_estado == "propuesto"
    async with SessionLocal() as s:
        await revisar(s, p2.id, user, EstadoPropuesta.rechazada, motivo="No procede")
    k = await _caso_ahora(caso.id)
    assert (k.riesgo_estado, k.riesgo_calculado, k.riesgo_nivel) == ("validado", 0.37, "medio")
    assert k.riesgo_propuesta_id == p1.id  # the file keeps the validated reasons


async def test_reject_without_validated_returns_to_formula(institucion, make_user):
    caso = await _caso(institucion)
    p = await _proponer(caso, "critico", 0.9)
    async with SessionLocal() as s:
        await revisar(s, p.id, await make_user(), EstadoPropuesta.rechazada)
    k = await _caso_ahora(caso.id)
    assert k.riesgo_estado == "formula" and k.riesgo_calculado != 0.9  # formula ran again


async def test_requiere_revision_cannot_be_approved_or_corrected(institucion, make_user):
    caso = await _caso(institucion)
    p = await _proponer(caso, estado=EstadoPropuesta.requiere_revision, vacio=True)
    user = await make_user()
    for accion, corr in (
        (EstadoPropuesta.aprobada, None),
        (EstadoPropuesta.corregida, {"nivel": "alto"}),
    ):
        async with SessionLocal() as s:
            with pytest.raises(RevisionError) as e:
                await revisar(s, p.id, user, accion, corr, "motivo largo")
            assert (e.value.status_code, e.value.detail) == (
                422, "La evaluación no se pudo completar; rechácela."
            )  # fmt: skip
    async with SessionLocal() as s:  # rejecting is fine and changes nothing on the case
        await revisar(s, p.id, user, EstadoPropuesta.rechazada)
    assert (await _caso_ahora(caso.id)).riesgo_estado == "formula"


async def test_daily_formula_does_not_overwrite_agent_value(institucion):
    caso = await _caso(institucion)
    await _proponer(caso, "alto", 0.62)
    async with SessionLocal() as s:
        k = await s.get(Caso, caso.id)
        await recalcular_riesgo(s, k)
        await s.commit()
    assert (await _caso_ahora(caso.id)).riesgo_calculado == 0.62


async def test_other_institution_404(institucion, make_user):
    caso = await _caso(institucion)
    p = await _proponer(caso)
    async with SessionLocal() as s:
        otra = Entidad(nombre="Otra", nivel=Alcance.nacional, origen=Origen.manual)
        s.add(otra)
        await s.commit()
    ajeno = await make_user(institucion_id=otra.id)
    async with SessionLocal() as s:
        with pytest.raises(RevisionError) as e:
            await revisar(s, p.id, ajeno, EstadoPropuesta.aprobada)
    assert e.value.status_code == 404


async def test_not_batch_approvable(institucion, make_user):
    caso = await _caso(institucion)
    p = await _proponer(caso)
    res = await aprobar_lote(SessionLocal, [p.id], await make_user())
    assert res[0]["error"]["status"] == 422  # refused, not applied
    assert (await _caso_ahora(caso.id)).riesgo_estado == "propuesto"


async def test_contexto_top_reasons_and_resumen(institucion):
    caso = await _caso(institucion)
    p = await _proponer(caso)
    async with SessionLocal() as s:
        p = await s.get(Propuesta, p.id)
        ctx = await detalle_propuesta.contexto(s, p, institucion.id)
        res = await detalle_propuesta.resumenes(s, [p], {}, institucion.id)
    r = ctx["riesgo"]
    assert r["nivel"] == "alto" and r["nivel_anterior"] is None and r["provisional"] is False
    assert [x["texto"] for x in r["razones"]] == [  # weight x points, no sin_dato factors
        "Razón de medida_presion.", "Razón de actor.", "Razón de violencia."
    ]  # fmt: skip
    assert r["razones"][0]["cita"] == "Cita de medida_presion"
    assert res[p.id] == "Riesgo: Alto · Razón de medida_presion."


async def _marcar_leida(caso_id):
    async with SessionLocal() as s:
        a = (await s.scalars(select(Alerta).where(Alerta.objeto_id == caso_id))).one()
        a.leida_at = a.enviada_at = datetime.now(UTC)
        a.leida_por = ["x"]
        await s.commit()


async def test_alto_to_critico_alerts_again(institucion, make_user):
    """The alert fires on the way up into Alto/Crítico and again from Alto to Crítico."""
    caso = await _caso(institucion)
    user = await make_user()
    async with SessionLocal() as s:
        await revisar(s, (await _proponer(caso, "alto", 0.62)).id, user, EstadoPropuesta.aprobada)
    await _marcar_leida(caso.id)
    async with SessionLocal() as s:
        await revisar(s, (await _proponer(caso, "critico", 0.9)).id, user, EstadoPropuesta.aprobada)
    (a,) = await _alertas(caso.id)
    assert a.nivel.value == "critica" and a.leida_at is None


async def test_b3_25_alert_says_who_and_skips_manual_priority(institucion, make_user):
    caso = await _caso(institucion)
    analista = await make_user()
    async with SessionLocal() as s:
        await revisar(s, (await _proponer(caso)).id, analista, EstadoPropuesta.aprobada)
    (a,) = await _alertas(caso.id)
    assert {d.get("por") for d in a.destinatarios} == {analista.nombre}
    # Applied by the system (no person): the recipients say so.
    otro = await _caso(institucion)
    p = await _proponer(otro)
    async with SessionLocal() as s:
        await riesgo_caso.aplicar(s, await s.get(Propuesta, p.id), None)
        await s.commit()
    (a,) = await _alertas(otro.id)
    assert {d.get("por") for d in a.destinatarios} <= {None}
    # Manual priority rules the case: an agent Alto sends no notice.
    manual = await _caso(institucion)
    async with SessionLocal() as s:
        k = await s.get(Caso, manual.id)
        k.riesgo_manual, k.motivo_riesgo_manual = 0.2, "prueba"
        await s.commit()
    async with SessionLocal() as s:
        await revisar(s, (await _proponer(manual)).id, analista, EstadoPropuesta.aprobada)
    assert await _alertas(manual.id) == []


async def test_b3_25_at_most_one_notice_a_day(institucion, make_user):
    caso = await _caso(institucion)
    user = await make_user()
    for nivel, numero in (("alto", 0.62), ("medio", 0.37), ("alto", 0.6)):
        async with SessionLocal() as s:
            await revisar(
                s, (await _proponer(caso, nivel, numero)).id, user, EstadoPropuesta.aprobada
            )
        if nivel == "alto" and numero == 0.62:
            await _marcar_leida(caso.id)
    (a,) = await _alertas(caso.id)
    assert a.enviada_at is not None and a.leida_at is not None  # same day: not sent again
    async with SessionLocal() as s:  # the next day it may go again
        fila = await s.get(Alerta, a.id)
        fila.created_at = fila.created_at - timedelta(days=1)
        await s.commit()
    for nivel, numero in (("medio", 0.37), ("alto", 0.6)):
        async with SessionLocal() as s:
            await revisar(
                s, (await _proponer(caso, nivel, numero)).id, user, EstadoPropuesta.aprobada
            )
    (a,) = await _alertas(caso.id)
    assert (a.leida_at, a.enviada_at) == (None, None)
