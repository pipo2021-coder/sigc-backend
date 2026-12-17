# ruff: noqa: S311  (seeded sampling in tests, not security)
import random
import uuid
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import delete, func, select, update

from app.core.context import user_id_var
from app.core.db import SessionLocal, engine
from app.models import (
    Alerta,
    AprobacionAutomatica,
    Auditoria,
    Caso,
    CasoHdr,
    Demanda,
    Etiqueta,
    Fase,
    MuestraRevision,
    Propuesta,
    Respuesta,
    Sector,
    Usuario,
)
from app.models.aprendizaje import FuenteEtiqueta
from app.models.base import Alcance, Calidad, Origen, Rol
from app.models.caso import TipoOrigen
from app.models.propuesta import EstadoPropuesta
from app.services import aprobacion_automatica as aa
from app.services import riesgo_caso
from app.services.propuestas import RevisionError, revisar
from tests.conftest import codigo_caso
from tests.test_riesgo_caso import _contenido


class _Siempre(random.Random):
    """Always draws the proposal into the sample."""

    def random(self):
        return 0.0


@pytest.fixture(autouse=True)
async def tipos_apagados():
    await engine.dispose()  # migration tests recreate enum types: drop stale pooled OIDs
    yield
    async with SessionLocal() as s:  # global switches must not leak into other tests
        await s.execute(delete(AprobacionAutomatica))
        await s.commit()


class _NoMuestra(random.Random):
    """Never drawn by chance: only a priority puts the proposal in the sample."""

    def random(self):
        return 0.99


INTENTAR = aa.intentar  # the real one, even where `sin_aplicacion_automatica` switches it off


async def espera_salida_invalida(pid: uuid.UUID) -> None:
    """Spec decision 2: an agent output that did not validate waits for a person."""
    async with SessionLocal() as s:
        p = await s.get(Propuesta, pid)
        assert await aa.motivo_espera(s, p) == "salida_invalida"
        assert await INTENTAR(s, p, _Siempre()) is False
        assert p.estado == EstadoPropuesta.requiere_revision and not p.aprobada_por_sistema
        assert "fallo_aplicar" not in p.contenido.get("revision", [])


async def _encendido(s, agente, tipo):
    s.add(
        AprobacionAutomatica(
            agente=agente, objeto_tipo=tipo, activa=True, encendida_at=datetime.now(UTC)
        )
    )
    await s.flush()


async def _caso(s, institucion, **extra) -> Caso:
    caso = Caso(
        id=uuid.uuid4(), codigo=codigo_caso(), tipo_origen=TipoOrigen.pliego, titulo="Bloqueo",
        estado="acuerdo", alcance=Alcance.departamental, institucion_propietaria_id=institucion.id,
        origen=Origen.manual, riesgo_calculado=0.2, **extra,
    )  # fmt: skip
    s.add(caso)
    await s.flush()
    return caso


async def _riesgo(s, caso, nivel="bajo", numero=0.2, **extra) -> Propuesta:
    p = Propuesta(
        agente="riesgo", objeto_tipo="riesgo_caso", objeto_id=caso.id, version_prompt="prompt_v1",
        contenido=_contenido(nivel, numero), **extra,
    )  # fmt: skip
    s.add(p)
    await s.flush()
    await riesgo_caso.reflejar(s, p)
    return p


async def _muestrear(s, p) -> None:
    assert await aa.intentar(s, p, _Siempre())
    assert await s.get(MuestraRevision, p.id) is not None


async def _clasificacion(s, caso) -> Propuesta:
    sector = await s.scalar(select(Sector.codigo).limit(1))
    fase = await s.scalar(select(Fase.codigo).limit(1))
    p = Propuesta(
        agente="classifier", objeto_tipo="clasificacion_caso_existente", objeto_id=caso.id,
        contenido={"clasificacion": {"sector": sector, "fase": fase, "organizaciones": [],
                                     "demandas": []}, "municipio_ine": None},
    )  # fmt: skip
    s.add(p)
    await s.flush()
    return p


async def test_type_without_switch_row_is_on(institucion):
    async with SessionLocal() as s:
        assert not await aa.apagado(s, f"t{uuid.uuid4().hex[:8]}", "x")


async def test_switched_off_type_is_apagado(institucion):
    ag = f"t{uuid.uuid4().hex[:8]}"
    async with SessionLocal() as s:
        await aa.apagar(s, ag, "x", aa.MOTIVO_APAGADO)
        assert await aa.apagado(s, ag, "x")
        await s.rollback()


async def test_historical_never_auto_approved(institucion):
    async with SessionLocal() as s:
        await _encendido(s, "riesgo", "riesgo_caso")
        p = await _riesgo(s, await _caso(s, institucion), historica=True)
        assert not await aa.intentar(s, p, _Siempre())
        assert p.estado == EstadoPropuesta.pendiente
        await s.rollback()


async def test_anterior_mark_waits_for_a_person(institucion):
    """Spec decision 6: a case-creation proposal from before automatic mode stays pending."""
    async with SessionLocal() as s:
        p = await _riesgo(s, await _caso(s, institucion))
        p.contenido = {**p.contenido, "anterior": True}
        assert not await aa.intentar(s, p, _Siempre())
        assert p.estado == EstadoPropuesta.pendiente and not p.aprobada_por_sistema
        assert await s.get(MuestraRevision, p.id) is None
        await s.rollback()


async def test_auto_approved_marked_and_audited(institucion):
    async with SessionLocal() as s:
        await _encendido(s, "riesgo", "riesgo_caso")
        caso = await _caso(s, institucion)
        p = await _riesgo(s, caso)
        assert await aa.intentar(s, p, random.Random(1))
        await s.commit()
    async with SessionLocal() as s:
        p = await s.get(Propuesta, p.id)
        sistema = await s.get(Usuario, p.revisor_id)
        caso = await s.get(Caso, caso.id)
        marca = await s.scalar(
            select(Auditoria).where(
                Auditoria.objeto_tipo == "propuesta",
                Auditoria.objeto_id == str(p.id),
                Auditoria.accion == "aprobar_sistema",
            )
        )
        cambio = await s.scalar(
            select(Auditoria).where(
                Auditoria.objeto_tipo == "propuesta",
                Auditoria.objeto_id == str(p.id),
                Auditoria.accion == "actualizar",
                Auditoria.despues["estado"].astext == "aprobada",
            )
        )
    assert p.estado == EstadoPropuesta.aprobada and p.aprobada_por_sistema
    assert (sistema.email, sistema.activo, sistema.password_hash) == (aa.SISTEMA_EMAIL, False, None)
    assert caso.riesgo_estado == "validado"
    assert marca.usuario_id == sistema.id and marca.despues["auditoria"]
    assert cambio.usuario_id == sistema.id and cambio.despues["aprobada_por_sistema"] is True


async def test_one_in_ten_sampled(institucion):
    n, semilla = 40, 7
    ref = random.Random(semilla)
    esperadas = sum(ref.random() < 0.1 for _ in range(n))
    assert 0 < esperadas < n
    async with SessionLocal() as s:
        await _encendido(s, "classifier", "clasificacion_caso_existente")
        caso = await _caso(s, institucion)
        rng, ids = random.Random(semilla), []
        for _ in range(n):
            p = await _clasificacion(s, caso)
            assert await aa.intentar(s, p, rng)
            ids.append(p.id)
        muestras = await s.scalar(select(func.count()).where(MuestraRevision.propuesta_id.in_(ids)))
        await s.rollback()
    assert muestras == esperadas


async def test_wrong_sample_reverts_and_counts(institucion, make_user):
    analista = await make_user(Rol.analista)
    async with SessionLocal() as s:
        sector = await s.scalar(select(Sector.codigo).limit(1))
        fase = await s.scalar(select(Fase.codigo).limit(1))
        await _encendido(s, "classifier", "clasificacion_caso_existente")
        caso = await _caso(s, institucion, calidad=Calidad.original)
        p = Propuesta(
            agente="classifier", objeto_tipo="clasificacion_caso_existente", objeto_id=caso.id,
            contenido={"clasificacion": {"sector": sector, "fase": fase, "organizaciones": [],
                                         "demandas": ["Agua potable"]}, "municipio_ine": None},
        )  # fmt: skip
        s.add(p)
        await s.flush()
        assert await aa.intentar(s, p, _Siempre())
        await s.commit()
    async with SessionLocal() as s:
        aplicado = await s.get(Caso, caso.id)
        assert (aplicado.sector_id, aplicado.fase) == (sector, fase)
        assert await s.scalar(select(func.count()).where(Demanda.caso_id == caso.id)) == 1
        await aa.revisar_muestra(s, p.id, False, analista, motivo="El sector no corresponde.")
        await s.commit()
    async with SessionLocal() as s:
        caso = await s.get(Caso, caso.id)
        p = await s.get(Propuesta, p.id)
        m = await s.get(MuestraRevision, p.id)
        e = await s.scalar(select(Etiqueta).where(Etiqueta.propuesta_id == p.id))
        demandas = await s.scalar(select(func.count()).where(Demanda.caso_id == caso.id))
        reverso = await s.scalar(
            select(func.count()).where(
                Auditoria.objeto_tipo == "caso",
                Auditoria.objeto_id == str(caso.id),
                Auditoria.usuario_id == analista.id,
            )
        )
    assert (caso.sector_id, caso.fase, caso.calidad) == (None, None, Calidad.original)
    assert demandas == 0
    assert (p.estado, p.motivo, p.revisor_id) == (
        EstadoPropuesta.rechazada, "El sector no corresponde.", analista.id,
    )  # fmt: skip
    assert (m.revisada, m.acierto, m.revisor_id) == (True, False, analista.id)
    assert (e.fuente, e.correcta) == (FuenteEtiqueta.analista, False)
    assert reverso >= 1  # the revert is audited under the analyst


async def test_wrong_risk_sample_restores_previous_level(institucion, make_user):
    analista = await make_user(Rol.analista)
    async with SessionLocal() as s:
        await _encendido(s, "riesgo", "riesgo_caso")
        caso = await _caso(s, institucion)
        p = await _riesgo(s, caso, "bajo", 0.2)
        assert await aa.intentar(s, p, random.Random(1))
        nueva = await _riesgo(s, caso, "medio", 0.45)
        await _muestrear(s, nueva)
        await s.commit()
    async with SessionLocal() as s:
        await aa.revisar_muestra(s, nueva.id, False, analista, motivo="Sigue siendo bajo.")
        await s.commit()
    async with SessionLocal() as s:
        caso = await s.get(Caso, caso.id)
    assert (caso.riesgo_nivel_validado, caso.riesgo_validado, caso.riesgo_estado) == (
        "bajo", 0.2, "validado",
    )  # fmt: skip
    assert caso.riesgo_propuesta_id == p.id


async def _revisada(s, acierto: bool, agente="riesgo", objeto_tipo="riesgo_caso") -> None:
    p = Propuesta(
        agente=agente, objeto_tipo=objeto_tipo, objeto_id=uuid.uuid4(), contenido={},
        estado=EstadoPropuesta.aprobada, aprobada_por_sistema=True, revisado_at=datetime.now(UTC),
    )  # fmt: skip
    s.add(p)
    await s.flush()
    s.add(MuestraRevision(propuesta_id=p.id, revisada=True, acierto=acierto,
                          revisada_at=datetime.now(UTC)))  # fmt: skip


async def test_switch_off_after_sample_drops(institucion, make_user):
    analista = await make_user(Rol.analista)
    admin = await make_user(Rol.admin)
    async with SessionLocal() as s:
        await _encendido(s, "riesgo", "riesgo_caso")
        for i in range(18):
            await _revisada(s, acierto=i >= 2)  # 16 right, 2 wrong
        caso = await _caso(s, institucion)
        a = await _riesgo(s, caso)
        await _muestrear(s, a)
        b = await _riesgo(s, caso)
        await _muestrear(s, b)
        await s.commit()
    async with SessionLocal() as s:
        ra = await aa.revisar_muestra(s, a.id, True, analista)  # 19 reviewed: below the minimum
        await s.commit()
        assert (await s.get(AprobacionAutomatica, ("riesgo", "riesgo_caso"))).activa
        rb = await aa.revisar_muestra(s, b.id, True, analista)  # 20 reviewed, 18 right: 90%
        await s.commit()
    assert ra["apagado"] is None  # B1-13: the answer that switches it off says so
    assert rb["apagado"] == "Se apagó la aprobación automática de «Riesgo»"
    async with SessionLocal() as s:
        fila = await s.get(AprobacionAutomatica, ("riesgo", "riesgo_caso"))
        alerta = await s.scalar(
            select(Alerta).where(
                Alerta.tipo == "aprobacion_apagada", Alerta.objeto_tipo == "aprobacion_automatica"
            )
        )
        await s.delete(alerta)
        await s.commit()
    assert not fila.activa and fila.apagada_motivo == "La muestra bajó del 95%"
    assert str(admin.id) in {d["usuario_id"] for d in alerta.destinatarios}


async def test_encender_needs_no_eligibility(make_user):
    admin = await make_user(Rol.admin)
    analista = await make_user(Rol.analista)
    async with SessionLocal() as s:
        with pytest.raises(RevisionError) as e:
            await aa.encender(s, "competencia", "competencia_demanda", analista)
        assert e.value.status_code == 403
        await aa.encender(s, "competencia", "competencia_demanda", admin)  # no labels at all
        fila = await s.get(AprobacionAutomatica, ("competencia", "competencia_demanda"))
        assert fila.activa and fila.encendida_por == admin.id and fila.apagada_motivo is None
        await aa.apagar(s, "competencia", "competencia_demanda", "Pausa manual", admin)
        assert not fila.activa and fila.apagada_motivo == "Pausa manual"
        await s.rollback()


async def test_switch_off_without_row_after_sample_drops(institucion, make_user):
    admin = await make_user(Rol.admin)
    async with SessionLocal() as s:
        ag = f"t{uuid.uuid4().hex[:8]}"  # own pair: the shared DB keeps other tests' samples
        for i in range(20):
            await _revisada(s, acierto=i >= 2, agente=ag, objeto_tipo="x")  # 18 right, 2 wrong
        assert await aa.evaluar_apagado(s, ag, "x")
        fila = await s.get(AprobacionAutomatica, (ag, "x"))
        assert fila.activa is False and fila.apagada_motivo == aa.MOTIVO_APAGADO
        assert str(admin.id) in {
            d["usuario_id"]
            for a in await s.scalars(select(Alerta).where(Alerta.tipo == "aprobacion_apagada"))
            for d in a.destinatarios
        }
        await s.rollback()


async def test_agent_hook_applies_and_wrong_sample_reverts(institucion, make_user, monkeypatch):
    from app.agents import llm
    from app.agents.competencia import agent
    from tests.test_competencia import _salida
    from tests.test_escalamiento import _escenario

    _, d, dire, *_ = await _escenario(institucion, competente=False)

    async def fake(sistema, usuario, esquema, *, contexto=None):
        return llm.Resultado(esquema.model_validate(_salida(dire.id), context=contexto), 1, 10)

    monkeypatch.setattr(llm, "completar_json", fake)
    monkeypatch.setattr(aa.intentar, "__defaults__", (_Siempre(),))
    analista = await make_user(Rol.analista)
    async with SessionLocal() as s:
        await _encendido(s, "competencia", "competencia_demanda")
        await s.commit()
    async with SessionLocal() as s:
        p = await agent.proponer_competencia(s, d.id)
    async with SessionLocal() as s:
        assert (await s.get(Demanda, d.id)).cargo_competente_id == dire.id
        assert (await s.get(Propuesta, p.id)).aprobada_por_sistema
        await aa.revisar_muestra(s, p.id, False, analista, motivo="Es de otra dirección.")
        await s.commit()
    async with SessionLocal() as s:
        assert (await s.get(Demanda, d.id)).cargo_competente_id is None


# --- Fix round 1 -------------------------------------------------------------------------------


async def _clasificacion_aprobada(institucion):
    """A case classified by the system (sector, fase and one new demanda), drawn into the sample."""
    async with SessionLocal() as s:
        sector = await s.scalar(select(Sector.codigo).limit(1))
        fase = await s.scalar(select(Fase.codigo).order_by(Fase.codigo).limit(1))
        await _encendido(s, "classifier", "clasificacion_caso_existente")
        caso = await _caso(s, institucion)
        p = Propuesta(
            agente="classifier", objeto_tipo="clasificacion_caso_existente", objeto_id=caso.id,
            contenido={"clasificacion": {"sector": sector, "fase": fase, "organizaciones": [],
                                         "demandas": ["Agua potable"]}, "municipio_ine": None},
        )  # fmt: skip
        s.add(p)
        await s.flush()
        assert await aa.intentar(s, p, _Siempre())
        await s.commit()
        return caso, p, sector, fase


async def test_human_edit_wins_on_updated_field(institucion, make_user):
    analista = await make_user(Rol.analista)
    caso, p, sector, fase = await _clasificacion_aprobada(institucion)
    async with SessionLocal() as s:
        otra = await s.scalar(select(Fase.codigo).where(Fase.codigo != fase).limit(1))
        (await s.get(Caso, caso.id)).fase = otra  # an analyst's later edit
        await s.commit()
    async with SessionLocal() as s:
        await aa.revisar_muestra(s, p.id, False, analista, motivo="No era ese sector.")
        await s.commit()
    async with SessionLocal() as s:
        caso = await s.get(Caso, caso.id)
    assert (caso.sector_id, caso.fase) == (None, otra)


async def test_edited_created_row_blocks_revert_and_sample_closes_as_wrong(institucion, make_user):
    analista = await make_user(Rol.analista)
    caso, p, *_ = await _clasificacion_aprobada(institucion)
    token = user_id_var.set(analista.id)  # audited as a person's edit, not a worker's
    try:
        async with SessionLocal() as s:
            d = await s.scalar(select(Demanda).where(Demanda.caso_id == caso.id))
            d.texto = "Agua potable para el distrito 4"  # an analyst's later edit
            await s.commit()
    finally:
        user_id_var.reset(token)
    async with SessionLocal() as s:
        r = await aa.revisar_muestra(s, p.id, False, analista, motivo="No era ese sector.")
        assert r["revertida"] is False and r["detalle"]
        await s.commit()
    async with SessionLocal() as s:
        m = await s.get(MuestraRevision, p.id)
        p = await s.get(Propuesta, p.id)
        e = await s.scalar(select(Etiqueta).where(Etiqueta.propuesta_id == p.id))
        quedan = await s.scalar(select(func.count()).where(Demanda.caso_id == caso.id))
    assert (m.revisada, m.acierto) == (True, False) and quedan == 1
    assert p.estado == EstadoPropuesta.aprobada  # still applied: only the verdict is recorded
    assert e.correcta is False and e.detalle["muestra"] and e.detalle["no_revertida"]


async def _evaluacion_en_muestra(institucion) -> Propuesta:
    async with SessionLocal() as s:
        caso = await _caso(s, institucion)
        p = Propuesta(
            agente="evaluador", objeto_tipo="evaluacion_respuesta", objeto_id=uuid.uuid4(),
            estado=EstadoPropuesta.aprobada, aprobada_por_sistema=True,
            contenido={"caso_id": str(caso.id), "puntos": []},
        )  # fmt: skip
        s.add(p)
        await s.flush()
        s.add(MuestraRevision(propuesta_id=p.id))
        await s.commit()
        return p


async def test_wrong_sample_of_evaluation_closes_counts_and_points_to_ficha(institucion, make_user):
    analista = await make_user(Rol.analista)
    p = await _evaluacion_en_muestra(institucion)
    async with SessionLocal() as s:
        r = await aa.revisar_muestra(s, p.id, False, analista, "Mal evaluada.")
        await s.commit()
    assert r["revertida"] is False and "ficha" in r["detalle"]
    async with SessionLocal() as s:
        m = await s.get(MuestraRevision, p.id)
        e = await s.scalar(select(Etiqueta).where(Etiqueta.propuesta_id == p.id))
    assert m.revisada and m.acierto is False and e.correcta is False


async def _fallida_en_muestra(institucion) -> Propuesta:
    p = await _de_otro_caso(institucion)
    async with SessionLocal() as s:
        p = await s.get(Propuesta, p.id)
        assert not await aa.intentar(s, p, _NoMuestra())
        await s.commit()
    return p


async def test_failed_proposal_sample_is_decided_in_validacion(institucion, make_user):
    analista = await make_user(Rol.analista)
    p = await _fallida_en_muestra(institucion)
    async with SessionLocal() as s:
        with pytest.raises(RevisionError) as e:
            await aa.revisar_muestra(s, p.id, False, analista, "Mal.")
        assert (e.value.status_code, e.value.detail) == (
            409, "No se pudo aplicar: decídala en Validación.",
        )  # fmt: skip
        await s.rollback()
    async with SessionLocal() as s:
        assert not (await s.get(MuestraRevision, p.id)).revisada


async def test_review_of_failed_proposal_closes_its_sample(institucion, make_user):
    analista = await make_user(Rol.analista)
    p = await _fallida_en_muestra(institucion)
    async with SessionLocal() as s:
        await revisar(s, p.id, analista, EstadoPropuesta.rechazada, None, "No corresponde.")
    async with SessionLocal() as s:
        m = await s.get(MuestraRevision, p.id)
    assert m.revisada and m.acierto is False and m.revisor_id == analista.id


async def test_confirm_press_fact_labels_it_right(institucion, make_user):
    analista = await make_user(Rol.analista)
    async with SessionLocal() as s:
        p = Propuesta(
            agente="medios", objeto_tipo="evento_medios", objeto_id=uuid.uuid4(),
            estado=EstadoPropuesta.aprobada, aprobada_por_sistema=True,
            contenido={"institucion_id": str(institucion.id), "evento": {"tipo": "bloqueo"}},
        )  # fmt: skip
        s.add(p)
        await s.flush()
        s.add(MuestraRevision(propuesta_id=p.id))
        await aa.confirmar(s, p, analista)
        await s.commit()
    async with SessionLocal() as s:
        m = await s.get(MuestraRevision, p.id)
        e = await s.scalar(select(Etiqueta).where(Etiqueta.propuesta_id == p.id))
        # not confirmable: only a case, press fact or ABC blockade the system created
        other = Propuesta(
            agente="clasificador", objeto_tipo="clasificacion_caso", objeto_id=uuid.uuid4()
        )
        with pytest.raises(RevisionError) as err:
            await aa.confirmar(s, other, analista)
    assert m.revisada and m.acierto is True and e.correcta and e.detalle == {"confirmada": True}
    assert err.value.status_code == 409


async def test_sample_of_already_reverted_proposal_closes_as_wrong(institucion, make_user):
    analista = await make_user(Rol.analista)
    _, p, *_ = await _clasificacion_aprobada(institucion)
    async with SessionLocal() as s:
        await aa.reversion.revertir(s, p, analista, "Revertida desde la propuesta.")
        await s.commit()
    async with SessionLocal() as s:
        await aa.revisar_muestra(s, p.id, True, analista)
        await s.commit()
    async with SessionLocal() as s:
        m = await s.get(MuestraRevision, p.id)
    assert (m.revisada, m.acierto) == (True, False)


async def test_reenabled_window_starts_clean(institucion):
    async with SessionLocal() as s:
        await _encendido(s, "riesgo", "riesgo_caso")
        fila = await s.get(AprobacionAutomatica, ("riesgo", "riesgo_caso"))
        antes = fila.encendida_at - timedelta(hours=1)
        for i in range(20):  # reviewed in the earlier period; a later revert reset revisado_at
            await _revisada(s, acierto=i >= 2)
        await s.flush()
        await s.execute(
            update(MuestraRevision)
            .where(MuestraRevision.revisada_at > antes)
            .values(revisada_at=antes)
        )
        assert not await aa.evaluar_apagado(s, "riesgo", "riesgo_caso")
        await s.rollback()


async def test_switch_off_audited_as_system(institucion, make_user):
    analista = await make_user(Rol.analista)
    async with SessionLocal() as s:
        await _encendido(s, "classifier", "clasificacion_caso_existente")
        for i in range(19):
            await _revisada(s, acierto=i >= 2, agente="classifier",
                            objeto_tipo="clasificacion_caso_existente")  # fmt: skip
        a = await _clasificacion(s, await _caso(s, institucion))
        assert await aa.intentar(s, a, _Siempre())
        await s.commit()
    async with SessionLocal() as s:
        await aa.revisar_muestra(s, a.id, True, analista)
        await s.commit()
    async with SessionLocal() as s:
        sistema = await aa.usuario_sistema(s)
        apagado = await s.scalar(
            select(Auditoria.usuario_id).where(
                Auditoria.objeto_tipo == "aprobacion_automatica",
                Auditoria.despues["activa"].as_boolean().is_(False),
            ).order_by(Auditoria.fecha.desc()).limit(1)
        )  # fmt: skip
        muestra = await s.scalar(
            select(Auditoria.usuario_id).where(
                Auditoria.objeto_tipo == "muestra_revision",
                Auditoria.objeto_id == str(a.id),
                Auditoria.accion == "crear",
            )
        )
        await s.execute(delete(Alerta).where(Alerta.objeto_tipo == "aprobacion_automatica"))
        await s.commit()
    assert apagado == sistema.id and muestra == sistema.id


def test_daily_labelling_no_longer_switches_off():
    assert not hasattr(aa, "revisar_elegibilidad")


async def test_competencia_demanda_must_belong_to_the_case(institucion, make_user):
    from tests.test_escalamiento import _escenario

    _, d, dire, *_ = await _escenario(institucion, competente=False)
    analista = await make_user(Rol.analista)
    async with SessionLocal() as s:
        otro = await _caso(s, institucion)
        p = Propuesta(
            agente="competencia", objeto_tipo="competencia_demanda", objeto_id=d.id,
            contenido={"caso_id": str(otro.id), "cargo_id": str(dire.id),
                       "fuera_de_competencia": False},
        )  # fmt: skip
        s.add(p)
        await s.commit()
    async with SessionLocal() as s:
        with pytest.raises(RevisionError) as e:
            await revisar(s, p.id, analista, EstadoPropuesta.aprobada)
    assert e.value.status_code == 422


# --- Final review fixes ------------------------------------------------------------------------


async def test_switch_off_alert_is_readable_in_the_bell_and_mailed(client, make_user, monkeypatch):
    from app.core.config import settings
    from app.services.notificaciones import enviar_pendientes
    from tests.conftest import SmtpFalso, login

    admin = await make_user(Rol.admin)
    async with SessionLocal() as s:
        await s.execute(delete(Alerta).where(Alerta.objeto_tipo == "aprobacion_automatica"))
        await _encendido(s, "riesgo", "riesgo_caso")
        await aa._apagado_por_sistema(s, "riesgo", "riesgo_caso", aa.MOTIVO_APAGADO)
        await s.commit()
    await login(client, admin.email)
    (item,) = [
        a for a in (await client.get("/api/alertas")).json()["items"]
        if a["tipo"] == "aprobacion_apagada"
    ]  # fmt: skip
    assert item["texto"] == "Se apagó la aprobación automática de «Riesgo»"
    assert item["motivo"] == "La muestra bajó del 95%"
    monkeypatch.setattr(settings, "smtp_host", "smtp.sigc.test")
    SmtpFalso.enviados = []
    async with SessionLocal() as s:
        await enviar_pendientes(s, smtp=SmtpFalso)
        await s.execute(delete(Alerta).where(Alerta.objeto_tipo == "aprobacion_automatica"))
        await s.commit()
    (msg,) = [m for m in SmtpFalso.enviados if m["To"] == admin.email]
    assert "«Riesgo»" in msg["Subject"]
    assert "La muestra bajó del 95%" in msg.get_content()


async def test_manual_revert_after_a_right_sample_flips_it_to_wrong(institucion, make_user):
    analista = await make_user(Rol.analista)
    async with SessionLocal() as s:
        await _encendido(s, "riesgo", "riesgo_caso")
        p = await _riesgo(s, await _caso(s, institucion))
        await _muestrear(s, p)
        await s.commit()
    async with SessionLocal() as s:
        await aa.revisar_muestra(s, p.id, True, analista)
        await s.commit()
    async with SessionLocal() as s:
        p = await s.get(Propuesta, p.id)
        await aa.revertir_manual(s, p, analista, "Era medio, no bajo.")
        await s.commit()
    async with SessionLocal() as s:
        m = await s.get(MuestraRevision, p.id)
    assert (m.revisada, m.acierto) == (True, False)


# --- HDR link revert -----------------------------------------------------------------------------


async def _hdr_aprobada(institucion, expediente=None, evaluacion=None):
    """A case with an HDR linked by the system and one CÓDICE reply of that HDR."""
    nur = f"N{uuid.uuid4().hex[:8]}"
    async with SessionLocal() as s:
        await _encendido(s, "asociador", "asociacion_hdr")
        caso = await _caso(s, institucion, codice_expediente=expediente)
        d = Demanda(
            caso_id=caso.id, numero=1, texto="Agua", origen=Origen.manual,
        )  # fmt: skip
        s.add(d)
        p = Propuesta(
            agente="asociador", objeto_tipo="asociacion_hdr", objeto_id=caso.id,
            version_prompt="prompt_v1", contenido={"fuente": "codice2", "nur": nur},
        )  # fmt: skip
        s.add(p)
        await s.flush()
        assert await aa.intentar(s, p, _Siempre())
        s.add(Respuesta(
            demanda_id=d.id, origen=Origen.codice, codice_fuente="codice2", codice_nur=nur,
            **({"evaluacion": evaluacion} if evaluacion else {}),  # None would store JSON null
        ))  # fmt: skip
        await s.commit()
        return caso.id, p.id, nur


async def _hdr_estado(caso_id, p_id, nur):
    async with SessionLocal() as s:
        return (
            await s.scalar(select(func.count()).where(CasoHdr.nur == nur)),
            (await s.get(Caso, caso_id)).codice_expediente,
            await s.scalar(select(func.count()).where(Respuesta.codice_nur == nur)),
            (await s.get(Propuesta, p_id)).estado,
        )


async def test_revert_hdr_link_removes_link_and_unevaluated_replies(institucion, make_user):
    analista = await make_user(Rol.analista)
    caso_id, p_id, nur = await _hdr_aprobada(institucion)
    async with SessionLocal() as s:
        await aa.reversion.revertir(s, await s.get(Propuesta, p_id), analista, "No era.")
        await s.commit()
    assert await _hdr_estado(caso_id, p_id, nur) == (0, None, 0, EstadoPropuesta.rechazada)


async def test_revert_hdr_link_keeps_previous_expediente(institucion, make_user):
    analista = await make_user(Rol.analista)
    caso_id, p_id, nur = await _hdr_aprobada(institucion, expediente="codice2:OTRO")
    async with SessionLocal() as s:
        await aa.reversion.revertir(s, await s.get(Propuesta, p_id), analista, "No era.")
        await s.commit()
    assert await _hdr_estado(caso_id, p_id, nur) == (
        0, "codice2:OTRO", 0, EstadoPropuesta.rechazada,
    )  # fmt: skip


async def test_revert_hdr_link_with_a_system_evaluated_reply(institucion, make_user):
    async with SessionLocal() as s:
        sistema = str((await aa.usuario_sistema(s)).id)
        await s.commit()
    analista = await make_user(Rol.analista)
    caso_id, p_id, nur = await _hdr_aprobada(
        institucion, evaluacion={"resultado": "parcial", "usuario_id": sistema}
    )
    async with SessionLocal() as s:
        await aa.reversion.revertir(s, await s.get(Propuesta, p_id), analista, "No era.")
        await s.commit()
    assert (await _hdr_estado(caso_id, p_id, nur))[3] == EstadoPropuesta.rechazada


async def test_revert_hdr_link_with_evaluated_reply_is_409(institucion, make_user):
    analista = await make_user(Rol.analista)
    caso_id, p_id, nur = await _hdr_aprobada(institucion, evaluacion={"resultado": "cumple"})
    async with SessionLocal() as s:
        with pytest.raises(RevisionError) as e:
            await aa.reversion.revertir(s, await s.get(Propuesta, p_id), analista, "No era.")
        assert e.value.status_code == 409
        assert e.value.detail == "Esta hoja de ruta ya tiene respuestas evaluadas; quítela a mano."
        await s.rollback()
    assert await _hdr_estado(caso_id, p_id, nur) == (
        1, f"codice2:{nur}", 1, EstadoPropuesta.aprobada,
    )  # fmt: skip


async def test_other_ministry_blockade_never_auto_approved_even_when_forced_on(institucion):
    async with SessionLocal() as s:
        await _encendido(s, "medios", "evento_medios")
        p = Propuesta(
            agente="medios", objeto_tipo="evento_medios", objeto_id=uuid.uuid4(),
            contenido={"institucion_id": str(institucion.id), "fuera_competencia": True,
                       "evento": {"tipo": "bloqueo"}},
        )  # fmt: skip
        s.add(p)
        await s.flush()
        assert await aa.motivo_espera(s, p) is None  # only fuera_competencia holds it
        assert not await aa.intentar(s, p, _Siempre())
        assert p.estado == EstadoPropuesta.pendiente and not p.aprobada_por_sistema
        await s.rollback()


# --- Automático con muestreo (spec 2026-11-10) -------------------------------------------------


def _codice(organizacion=None, **contenido) -> Propuesta:
    """A detector case proposal whose scan was read (each test removes what it needs)."""
    return Propuesta(
        agente="detector", objeto_tipo="caso_codice", objeto_id=uuid.uuid4(), confianza=0.9,
        contenido={"fuente": "codice2", "nur": f"N{uuid.uuid4().hex[:8]}",
                   "escaneo": {"documento_ids": [str(uuid.uuid4())]},
                   "deteccion": {"organizacion": organizacion or f"Z{uuid.uuid4().hex}"},
                   **contenido},
    )  # fmt: skip


async def test_any_type_applies_without_switch(institucion):
    async with SessionLocal() as s:
        p = await _clasificacion(s, await _caso(s, institucion))
        assert await s.get(AprobacionAutomatica, (p.agente, p.objeto_tipo)) is None
        assert await aa.intentar(s, p, _NoMuestra()) and p.aprobada_por_sistema
        assert await s.get(MuestraRevision, p.id) is None  # no priority, not drawn
        await s.rollback()


async def test_switched_off_type_waits(institucion):
    async with SessionLocal() as s:
        await aa.apagar(s, "classifier", "clasificacion_caso_existente", aa.MOTIVO_APAGADO)
        p = await _clasificacion(s, await _caso(s, institucion))
        assert not await aa.intentar(s, p, _Siempre()) and p.estado == EstadoPropuesta.pendiente
        await s.rollback()


async def test_low_confidence_applies_and_is_always_sampled(institucion):
    async with SessionLocal() as s:
        p = await _clasificacion(s, await _caso(s, institucion))
        p.confianza = 0.4
        assert aa.prioridad(p) == "confianza_baja"
        assert await aa.intentar(s, p, _NoMuestra()) and p.aprobada_por_sistema
        assert await s.get(MuestraRevision, p.id) is not None
        await s.rollback()


async def test_marked_proposal_in_requiere_revision_applies_and_is_sampled(institucion):
    async with SessionLocal() as s:
        p = await _clasificacion(s, await _caso(s, institucion))
        p.estado = EstadoPropuesta.requiere_revision
        p.contenido = {**p.contenido, "revision": ["municipio_dudoso"]}
        assert aa.prioridad(p) == "revision"
        assert await aa.intentar(s, p, _NoMuestra())
        assert p.estado == EstadoPropuesta.aprobada and p.aprobada_por_sistema
        assert await s.get(MuestraRevision, p.id) is not None
        await s.rollback()


async def test_codice_case_waiting_for_scan_stays_pending(institucion):
    async with SessionLocal() as s:
        p = _codice()
        del p.contenido["escaneo"]
        s.add(p)
        await s.flush()
        assert await aa.motivo_espera(s, p) == "sin_escaneo"
        assert not await aa.intentar(s, p, _Siempre()) and p.estado == EstadoPropuesta.pendiente
        p.contenido = {**_codice().contenido, "escaneo": {"error": "ilegible"}}
        assert await aa.motivo_espera(s, p) == "sin_escaneo"
        p.contenido = {**_codice().contenido, "revision": ["escaneo_vacio"]}
        assert await aa.motivo_espera(s, p) == "sin_escaneo"
        await s.rollback()


async def test_codice_case_without_document_waits(institucion):
    async with SessionLocal() as s:
        p = _codice(falta_documento=True)
        s.add(p)
        await s.flush()
        assert await aa.motivo_espera(s, p) == "falta_documento"
        assert not await aa.intentar(s, p, _Siempre()) and p.estado == EstadoPropuesta.pendiente
        await s.rollback()


async def test_invalid_output_waits(institucion):
    async with SessionLocal() as s:
        p = await _clasificacion(s, await _caso(s, institucion))
        p.estado = EstadoPropuesta.requiere_revision
        p.contenido = {**p.contenido, "revision": ["salida_invalida"]}
        assert await aa.motivo_espera(s, p) == "salida_invalida"
        assert not await aa.intentar(s, p, _Siempre())
        assert p.estado == EstadoPropuesta.requiere_revision and not p.aprobada_por_sistema
        medios = Propuesta(
            agente="medios", objeto_tipo="evento_medios", objeto_id=uuid.uuid4(),
            contenido={"institucion_id": str(institucion.id), "evento": None},
        )  # fmt: skip
        assert await aa.motivo_espera(s, medios) == "salida_invalida"
        await s.rollback()


async def test_duplicate_of_same_organization_waits_in_revision(institucion):
    org = f"CENTRAL {uuid.uuid4().hex[:8]}"
    async with SessionLocal() as s:
        primera, segunda = _codice(org), _codice(org)
        s.add_all([primera, segunda])
        await s.flush()
        assert await aa.motivo_espera(s, segunda) == "posible_duplicado"
        assert not await aa.intentar(s, segunda, _Siempre())
        assert segunda.estado == EstadoPropuesta.requiere_revision
        assert segunda.contenido["revision"] == ["posible_duplicado"]
        assert not await aa.intentar(s, segunda, _Siempre())  # a retry adds no second mark
        assert segunda.contenido["revision"] == ["posible_duplicado"]
        otra = _codice(revision=["hdr_con_caso"])
        assert await aa.motivo_espera(s, otra) == "posible_duplicado"
        await s.rollback()


async def test_record_level_normalizer_proposal_never_applied_alone(institucion):
    async with SessionLocal() as s:
        p = Propuesta(
            agente="normalizer", objeto_tipo="staging_simat_caso", objeto_id=uuid.uuid4(),
            contenido={},
        )  # fmt: skip
        s.add(p)
        await s.flush()
        assert not await aa.intentar(s, p, _Siempre()) and p.estado == EstadoPropuesta.pendiente
        await s.rollback()


async def _de_otro_caso(institucion) -> Propuesta:
    """A competencia_demanda whose demand belongs to another case: applying it fails (422)."""
    from tests.test_escalamiento import _escenario

    _, d, dire, *_ = await _escenario(institucion, competente=False)
    async with SessionLocal() as s:
        otro = await _caso(s, institucion)
        p = Propuesta(
            agente="competencia", objeto_tipo="competencia_demanda", objeto_id=d.id,
            contenido={"caso_id": str(otro.id), "cargo_id": str(dire.id),
                       "fuera_de_competencia": False},
        )  # fmt: skip
        s.add(p)
        await s.commit()
        return p


async def test_failure_goes_to_revision_and_sample(institucion):
    p = await _de_otro_caso(institucion)
    async with SessionLocal() as s:
        p = await s.get(Propuesta, p.id)
        assert not await aa.intentar(s, p, _NoMuestra())
        await s.commit()
    async with SessionLocal() as s:
        p = await s.get(Propuesta, p.id)
        assert p.estado == EstadoPropuesta.requiere_revision and not p.aprobada_por_sistema
        assert "fallo_aplicar" in p.contenido["revision"] and p.contenido["fallo_aplicar_motivo"]
        assert await s.get(MuestraRevision, p.id) is not None


async def test_retry_after_failure_keeps_one_sample_row(institucion):
    p = await _de_otro_caso(institucion)
    async with SessionLocal() as s:
        p = await s.get(Propuesta, p.id)
        assert not await aa.intentar(s, p, _NoMuestra())
        assert not await aa.intentar(s, p, _NoMuestra())
        n = await s.scalar(select(func.count()).where(MuestraRevision.propuesta_id == p.id))
        assert n == 1 and p.contenido["revision"] == ["fallo_aplicar"]
        await s.rollback()


async def test_always_apply_types_are_sampled_too(institucion):
    async with SessionLocal() as s:
        p = await _riesgo(s, await _caso(s, institucion))
        assert await aa.intentar(s, p, _Siempre())
        assert await s.get(MuestraRevision, p.id) is not None
        await s.rollback()


async def test_system_applied_records_stay_original(institucion):
    async with SessionLocal() as s:
        caso = await _caso(s, institucion, calidad=Calidad.original)
        p = await _clasificacion(s, caso)
        p.contenido = {**p.contenido, "clasificacion": {**p.contenido["clasificacion"],
                                                        "demandas": ["Agua potable"]}}  # fmt: skip
        assert await aa.intentar(s, p, _NoMuestra())
        await s.commit()
    async with SessionLocal() as s:
        caso = await s.get(Caso, caso.id)
        d = await s.scalar(select(Demanda).where(Demanda.caso_id == caso.id))
    assert caso.sector_id is not None  # applied
    assert caso.calidad == Calidad.original and caso.origen == Origen.manual
    assert d.calidad == Calidad.original and d.origen == Origen.ia


async def test_human_set_risk_lower_level_applies_with_priority(institucion, make_user):
    analista = await make_user(Rol.analista)
    async with SessionLocal() as s:
        caso = await _caso(s, institucion)
        humana = await _riesgo(s, caso, "medio", 0.45)
        await s.commit()
    async with SessionLocal() as s:
        await revisar(s, humana.id, analista, EstadoPropuesta.aprobada)  # a person's level
    async with SessionLocal() as s:
        q = await _riesgo(s, caso, "bajo", 0.2)
        assert await aa.intentar(s, q, _NoMuestra()) and q.aprobada_por_sistema
        assert "no_sube" in q.contenido["revision"]
        assert await s.get(MuestraRevision, q.id) is not None
        assert (await s.get(Caso, caso.id)).riesgo_nivel_validado == "bajo"
        await s.rollback()


async def test_out_of_competence_applies_and_wrong_sample_reopens_escalations(
    institucion, make_user
):
    from tests.test_escalamiento import _al_ministro, _alerta_conflicto, _esc_caso

    caso = await _al_ministro(institucion)
    analista = await make_user(Rol.analista)
    async with SessionLocal() as s:
        d = await s.scalar(select(Demanda).where(Demanda.caso_id == caso.id))
        assert any(e.resuelto_at is None for e in await _esc_caso(caso.id))
        assert await _alerta_conflicto(caso.id)
        await _encendido(s, "competencia", "competencia_demanda")
        p = Propuesta(
            agente="competencia", objeto_tipo="competencia_demanda", objeto_id=d.id,
            contenido={"caso_id": str(caso.id), "cargo_id": None, "fuera_de_competencia": True},
        )  # fmt: skip
        s.add(p)
        await s.flush()
        assert await aa.intentar(s, p, _Siempre())
        await s.commit()
    async with SessionLocal() as s:
        assert (await s.get(Demanda, d.id)).fuera_de_competencia
    assert all(e.resuelto_at is not None for e in await _esc_caso(caso.id))
    assert not await _alerta_conflicto(caso.id)
    async with SessionLocal() as s:
        await aa.revisar_muestra(s, p.id, False, analista, "Era del ministerio.")
        await s.commit()
    async with SessionLocal() as s:
        assert not (await s.get(Demanda, d.id)).fuera_de_competencia
    assert any(e.resuelto_at is None for e in await _esc_caso(caso.id))
    assert await _alerta_conflicto(caso.id)


async def test_validacion_decision_on_sampled_proposal_can_switch_the_type_off(
    institucion, make_user
):
    analista = await make_user(Rol.analista)
    ag = f"t{uuid.uuid4().hex[:8]}"
    async with SessionLocal() as s:
        for i in range(19):  # 19 reviewed, 18 right: 94.7% is not yet below with the next right
            await _revisada(s, acierto=i >= 1, agente=ag, objeto_tipo="evento_medios")
        p = Propuesta(
            agente=ag, objeto_tipo="evento_medios", objeto_id=uuid.uuid4(),
            contenido={"institucion_id": str(institucion.id)},  # the analyst's own (rule 8)
        )  # fmt: skip
        s.add(p)
        await s.flush()
        s.add(MuestraRevision(propuesta_id=p.id))
        await s.commit()
    async with SessionLocal() as s:
        await revisar(s, p.id, analista, EstadoPropuesta.rechazada, None, "No corresponde.")
    async with SessionLocal() as s:
        fila = await s.get(AprobacionAutomatica, (ag, "evento_medios"))
        await s.execute(delete(Alerta).where(Alerta.objeto_tipo == "aprobacion_automatica"))
        await s.commit()
    assert fila is not None and fila.activa is False


async def _clasif_y_caso_codice(institucion):
    """Own rows only (shared DB): a classification to apply, a case creation to leave."""
    async with SessionLocal() as s:
        clasif = await _clasificacion(s, await _caso(s, institucion))
        creacion = Propuesta(
            agente="detector", objeto_tipo="caso_codice", objeto_id=uuid.uuid4(),
            contenido={"x": 1},
        )  # fmt: skip
        s.add(creacion)
        await s.commit()
        return clasif.id, creacion.id


async def test_backlog_applies_old_pending_except_case_creation(institucion):
    clasif_id, creacion_id = await _clasif_y_caso_codice(institucion)
    async with SessionLocal() as s:
        res = await aa.aplicar_pendientes(s)
    assert res["anteriores"] >= 1
    async with SessionLocal() as s:
        assert (await s.get(Propuesta, clasif_id)).estado == EstadoPropuesta.aprobada
        creacion = await s.get(Propuesta, creacion_id)
        assert creacion.estado == EstadoPropuesta.pendiente
        assert creacion.contenido["anterior"] is True


async def test_backlog_count_only_writes_nothing(institucion, capsys):
    clasif_id, creacion_id = await _clasif_y_caso_codice(institucion)
    async with SessionLocal() as s:
        res = await aa.aplicar_pendientes(s, contar=True)
    assert set(res) == {"candidatas", "anteriores"}
    assert res["anteriores"] >= 1 and res["candidatas"] >= res["anteriores"] + 1
    assert "caso_codice" in capsys.readouterr().out
    async with SessionLocal() as s:
        assert (await s.get(Propuesta, clasif_id)).estado == EstadoPropuesta.pendiente
        creacion = await s.get(Propuesta, creacion_id)
        assert "anterior" not in creacion.contenido


async def test_backlog_one_failure_does_not_stop_the_rest(institucion, monkeypatch):
    async with SessionLocal() as s:
        malo = await _clasificacion(s, await _caso(s, institucion))
        bueno = await _clasificacion(s, await _caso(s, institucion))
        malo.created_at = bueno.created_at - timedelta(days=1)  # the failing one runs first
        malo_id, bueno_id = malo.id, bueno.id
        await s.commit()
    real = aa.intentar

    async def intentar(session, p, rng=aa._RNG):
        if p.id == malo_id:
            raise RuntimeError("boom")
        return await real(session, p, rng)

    monkeypatch.setattr(aa, "intentar", intentar)
    async with SessionLocal() as s:
        res = await aa.aplicar_pendientes(s)
    assert res["fallidas"] >= 1
    async with SessionLocal() as s:
        assert (await s.get(Propuesta, bueno_id)).estado == EstadoPropuesta.aprobada
        assert (await s.get(Propuesta, malo_id)).estado == EstadoPropuesta.pendiente


def test_every_type_has_a_plain_name():
    from app.api.propuestas import BANDEJA
    from app.services.aprobacion_automatica import texto_apagada

    assert all(tipo in aa.NOMBRES for tipo in BANDEJA)
    assert all("/" not in texto_apagada("x", tipo) for tipo in BANDEJA)
    assert "«Otra propuesta»" in texto_apagada("x", "tipo_desconocido")
    # B1-08/B1-13: the frontend's words (sigc-frontend core/nombres.ts), so both sides agree.
    assert "«Evento de medios»" in texto_apagada("medios", "evento_medios")
    assert aa.NOMBRES["clasificacion_caso"] == "Clasificación de casos"
    assert aa.NOMBRES["caso_codice"] == "Casos nuevos (CÓDICE o carga manual)"
    assert len(aa.NOMBRES) == 20
