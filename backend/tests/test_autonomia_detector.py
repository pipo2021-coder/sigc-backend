"""Spec B.5/B.6: the detector's case creation approved by the system, undone safely, and held
back from the SIMAT for one business day."""

import uuid
from datetime import date, datetime, timedelta

import pytest
from sqlalchemy import delete, select, update

from app.agents import llm
from app.agents.detector import enriquecer as mod
from app.core.config import settings
from app.core.dates import LA_PAZ, ahora
from app.core.db import SessionLocal
from app.models import (
    Auditoria,
    BorradorRespuesta,
    Caso,
    CasoDocumento,
    Demanda,
    Documento,
    Entidad,
    MuestraRevision,
    Organizacion,
    Propuesta,
    Respuesta,
    SyncSimat,
    SyncSimatEnvio,
)
from app.models.base import Alcance, Origen, Rol
from app.models.propuesta import EstadoPropuesta
from app.models.sync import EstadoSync
from app.services import aprobacion_automatica as aa
from app.services import propuestas, sync_simat
from app.services.propuestas import RevisionError
from app.services.reversion import MARCA
from app.services.sync_simat import encolar
from tests.conftest import login
from tests.test_aprobacion_automatica import _encendido, _Siempre, tipos_apagados  # noqa: F401
from tests.test_carga_codice import _caso, _propuesta, duena, limpio  # noqa: F401
from tests.test_derivacion import destinos  # noqa: F401 (fixture)

DET = ("detector", "caso_codice")


@pytest.fixture(autouse=True)
def siempre_muestra(monkeypatch):
    monkeypatch.setattr(aa.intentar, "__defaults__", (_Siempre(),))


@pytest.fixture
async def encendido(duena, destinos, monkeypatch):  # noqa: F811
    monkeypatch.setattr(settings, "simat_envio_activo", True)  # off queues nothing (B5-20)
    monkeypatch.setattr(settings, "simat_envio_desde", date(2020, 1, 1))
    async with SessionLocal() as s:
        await _encendido(s, *DET)
        await s.commit()


def _llm(confianza):
    async def completar(sistema, texto, esquema, *, contexto=None):
        datos = {"puntos": [{"texto": "Construir la represa", "plazo": None}]}
        return llm.Resultado(esquema.model_validate(datos | {"confianza": confianza}), 1, 10)

    return completar


async def _enriquecida(confianza=0.9, organizacion=None, truncado=False):
    """A detector proposal whose scan was just read (the tail every path shares)."""
    pid, nur = await _propuesta(organizacion=organizacion or f"Z{uuid.uuid4().hex}", leida=False)
    async with SessionLocal() as s:
        doc = Documento(tipo="pliego", archivo_path="x", sha256=uuid.uuid4().hex * 2)
        s.add(doc)
        await s.commit()
        await mod.procesar_texto(
            s, pid, "Texto del escaneo", [str(doc.id)], "ocr", completar=_llm(confianza),
            destinos=await mod.destinos_del_detector(s), extra={"truncado": truncado},
        )  # fmt: skip
    return pid, nur


async def _get(pid):
    async with SessionLocal() as s:
        return await s.get(Propuesta, pid)


async def _auto():
    pid, nur = await _enriquecida()
    p = await _get(pid)
    assert p.estado == EstadoPropuesta.aprobada and p.aprobada_por_sistema
    return p, await _caso(nur)


async def _revertir(p, make_user):
    analista = await make_user(Rol.analista)
    async with SessionLocal() as s:
        p = await s.get(Propuesta, p.id)
        await aa.revertir_manual(s, p, analista, "No era un pliego.")
        await s.commit()


async def _aprobado_el(p, caso, cuando):
    """Moves the system's approval (and the case it opened) to `cuando`: the sample window of
    what the system applied counts from the approval (B5-19)."""
    async with SessionLocal() as s:
        await s.execute(update(Caso).where(Caso.id == caso.id).values(created_at=cuando))
        await s.execute(
            update(Auditoria)
            .where(Auditoria.accion == MARCA, Auditoria.objeto_id == str(p.id))
            .values(fecha=cuando)
        )
        await s.commit()


async def _en_cola(caso_id):
    async with SessionLocal() as s:
        await encolar(s)
        return await s.scalar(select(SyncSimat.id).where(SyncSimat.objeto_id == caso_id))


async def test_detector_auto_approves_with_its_scan_read(encendido):
    baja, nur_baja = await _enriquecida(confianza=0.7)  # above the agents' 0.6: no priority
    assert (await _get(baja)).aprobada_por_sistema and await _caso(nur_baja) is not None
    sin_escaneo, _ = await _propuesta(organizacion=f"Z{uuid.uuid4().hex}", leida=False)
    async with SessionLocal() as s:
        assert not await aa.intentar(s, await s.get(Propuesta, sin_escaneo))
    p, caso = await _auto()
    assert caso is not None and caso.origen == Origen.codice


async def test_marked_case_applies_and_is_sampled(encendido, monkeypatch):
    monkeypatch.setattr(aa, "MUESTREO", 0.0)  # _Siempre draws 0.0: only its mark samples it
    pid, nur = await _enriquecida(truncado=True)
    p = await _get(pid)
    assert p.contenido["revision"] == ["escaneo_truncado"]
    assert p.aprobada_por_sistema and await _caso(nur) is not None
    async with SessionLocal() as s:
        assert await s.get(MuestraRevision, pid) is not None


async def test_duplicate_org_goes_to_human(encendido):
    org = f"CENTRAL {uuid.uuid4().hex[:8]}"
    async with SessionLocal() as s:  # known organization: its case gets it as an actor
        s.add(Organizacion(nombre_normalizado=org, alias=[], origen=Origen.manual))
        await s.commit()
    primera, _ = await _enriquecida(organizacion=org)
    assert (await _get(primera)).aprobada_por_sistema
    segunda, nur = await _enriquecida(organizacion=org)
    p = await _get(segunda)
    assert p.estado == EstadoPropuesta.requiere_revision
    assert "posible_duplicado" in p.contenido["revision"] and await _caso(nur) is None


async def test_revert_system_case_deletes_it_and_rejects_its_proposals(encendido, make_user):
    p, caso = await _auto()
    async with SessionLocal() as s:
        otra = Propuesta(agente="riesgo", objeto_tipo="riesgo_caso", objeto_id=caso.id,
                         contenido={})  # fmt: skip
        auto = Propuesta(agente="riesgo", objeto_tipo="riesgo_caso", objeto_id=caso.id,
                         contenido={}, estado=EstadoPropuesta.aprobada,
                         aprobada_por_sistema=True)  # fmt: skip
        vista = Propuesta(agente="riesgo", objeto_tipo="riesgo_caso", objeto_id=caso.id,
                          contenido={}, estado=EstadoPropuesta.aprobada,
                          aprobada_por_sistema=True)  # fmt: skip
        s.add_all([otra, auto, vista])
        await s.flush()
        s.add(MuestraRevision(propuesta_id=auto.id))
        s.add(MuestraRevision(propuesta_id=vista.id, revisada=True, acierto=True))
        s.add(SyncSimat(objeto_tipo="caso", objeto_id=caso.id, operacion="crear", payload={}))
        s.add(SyncSimat(objeto_tipo="caso", objeto_id=caso.id, operacion="crear", payload={},
                        estado=EstadoSync.error))  # fmt: skip
        await s.commit()
    await _revertir(p, make_user)
    async with SessionLocal() as s:
        assert await s.get(Caso, caso.id) is None
        assert not await s.scalar(select(SyncSimat.id).where(SyncSimat.objeto_id == caso.id))
        for o in (otra, auto):
            o = await s.get(Propuesta, o.id)
            assert (o.estado, o.motivo) == (EstadoPropuesta.rechazada, "El caso fue anulado")
        assert await s.get(MuestraRevision, auto.id) is None
        assert (await s.get(MuestraRevision, vista.id)).revisada  # a verdict is kept
        anulado = await s.scalar(
            select(Auditoria).where(Auditoria.accion == "anular",
                                    Auditoria.despues["caso_anulado"].astext == str(caso.id))
        )  # fmt: skip
        assert {f["estado"] for f in anulado.despues["sync_simat"]} == {"pendiente", "error"}
    assert (await _get(p.id)).estado == EstadoPropuesta.rechazada


async def test_revert_with_codice_reply_is_409(encendido, make_user):
    p, caso = await _auto()
    async with SessionLocal() as s:
        d = await s.scalar(select(Demanda).where(Demanda.caso_id == caso.id).limit(1))
        s.add(Respuesta(demanda_id=d.id, origen=Origen.codice, codice_fuente="codice2",
                        codice_nur="X1"))  # fmt: skip
        await s.commit()
    with pytest.raises(RevisionError) as e:
        await _revertir(p, make_user)
    assert e.value.status_code == 409
    async with SessionLocal() as s:
        assert await s.get(Caso, caso.id) is not None
        await s.execute(delete(Respuesta).where(Respuesta.demanda_id == d.id))  # case cleanup
        await s.commit()


async def test_revert_after_simat_sent_is_409(encendido, make_user):
    p, caso = await _auto()
    async with SessionLocal() as s:
        s.add(SyncSimat(objeto_tipo="caso", objeto_id=caso.id, operacion="crear", payload={},
                        estado=EstadoSync.enviado))  # fmt: skip
        await s.commit()
    with pytest.raises(RevisionError) as e:
        await _revertir(p, make_user)
    assert (e.value.status_code, e.value.detail) == (
        409, "El caso ya se envió al SIMAT; anúlelo a mano."
    )  # fmt: skip
    async with SessionLocal() as s:
        assert await s.get(Caso, caso.id) is not None
        await s.execute(delete(SyncSimat).where(SyncSimat.objeto_id == caso.id))
        await s.commit()


async def test_auto_case_waits_one_business_day_before_simat(encendido):
    p, caso = await _auto()
    assert not await _en_cola(caso.id)
    # a week back: at least one business day has passed
    await _aprobado_el(p, caso, ahora() - timedelta(days=7))
    assert await _en_cola(caso.id)


async def test_analyst_confirmation_skips_wait(encendido, client, make_user):
    analista = await make_user(Rol.analista)
    p, caso = await _auto()
    await login(client, analista.email)
    r = await client.post(f"/api/propuestas/{p.id}/confirmar")
    assert r.status_code == 200, r.text
    assert await _en_cola(caso.id)
    # A right sample is a confirmation too.
    p, caso = await _auto()
    async with SessionLocal() as s:
        await aa.revisar_muestra(s, p.id, True, analista)
        await s.commit()
    assert await _en_cola(caso.id)
    # Confirming is not activity: the case can still be undone.
    await _revertir(p, make_user)
    async with SessionLocal() as s:
        assert await s.get(Caso, caso.id) is None


async def _409(p, make_user, detalle="El caso ya tuvo actividad; anúlelo a mano."):
    with pytest.raises(RevisionError) as e:
        await _revertir(p, make_user)
    assert (e.value.status_code, e.value.detail) == (409, detalle)


async def test_revert_after_a_human_touched_the_case_is_409(encendido, make_user):
    p, caso = await _auto()
    analista = await make_user(Rol.analista)
    async with SessionLocal() as s:
        s.add(Auditoria(usuario_id=analista.id, accion="actualizar", objeto_tipo="caso",
                        objeto_id=str(caso.id), despues={"titulo": "Otro"}))  # fmt: skip
        await s.commit()
    await _409(p, make_user)


async def test_a_reply_only_the_system_converted_does_not_block_the_revert(encendido, make_user):
    p, caso = await _auto()
    async with SessionLocal() as s:
        sistema = await aa.usuario_sistema(s)
        d = await s.scalar(select(Demanda).where(Demanda.caso_id == caso.id))
        s.add(Respuesta(demanda_id=d.id, origen=Origen.codice, evaluacion={
            "resultado": "parcial", "usuario_id": str(sistema.id), "convertida": True,
            "propuesta_id": str(uuid.uuid4()),
        }))  # fmt: skip
        await s.commit()
    await _revertir(p, make_user)
    async with SessionLocal() as s:
        assert await s.get(Caso, caso.id) is None


async def test_revert_after_a_later_document_is_409(encendido, make_user):
    p, caso = await _auto()
    async with SessionLocal() as s:
        doc = Documento(tipo="pliego", archivo_path="y", sha256=uuid.uuid4().hex * 2)
        s.add(doc)
        await s.flush()
        s.add(CasoDocumento(caso_id=caso.id, documento_id=doc.id, origen=Origen.codice))
        await s.commit()
    await _409(p, make_user)


async def test_revert_after_a_units_draft_reply_is_409(encendido, make_user):
    p, caso = await _auto()
    autor = await make_user(Rol.analista)
    async with SessionLocal() as s:  # cascades with the demand: a person's work (B1-12)
        d = await s.scalar(select(Demanda).where(Demanda.caso_id == caso.id))
        doc = Documento(tipo="respuesta", archivo_path="y", sha256=uuid.uuid4().hex * 2)
        s.add(doc)
        await s.flush()
        s.add(BorradorRespuesta(demanda_id=d.id, entidad_id=caso.institucion_propietaria_id,
                                autor_id=autor.id, documento_id=doc.id))  # fmt: skip
        await s.commit()
    await _409(p, make_user)


@pytest.mark.parametrize("envio", [False, True])
async def test_revert_after_a_simat_try_is_409(encendido, make_user, envio):
    p, caso = await _auto()
    async with SessionLocal() as s:
        fila = SyncSimat(objeto_tipo="caso", objeto_id=caso.id, operacion="crear", payload={},
                         estado=EstadoSync.error, intentos=0 if envio else 1)  # fmt: skip
        s.add(fila)
        await s.flush()
        if envio:
            s.add(SyncSimatEnvio(sync_id=fila.id, operacion="crear", resultado="reintento"))
        await s.commit()
    await _409(p, make_user, "El caso ya se envió al SIMAT; anúlelo a mano.")
    async with SessionLocal() as s:
        await s.execute(delete(SyncSimat).where(SyncSimat.objeto_id == caso.id))
        await s.commit()


async def test_human_approved_case_is_not_delayed(encendido, make_user):
    async with SessionLocal() as s:  # switched off: a human approves it
        await aa.apagar(s, *DET, "prueba")
        await s.commit()
    pid, nur = await _enriquecida()
    analista = await make_user(Rol.analista)
    async with SessionLocal() as s:
        await propuestas.revisar(s, pid, analista, EstadoPropuesta.aprobada)
    assert await _en_cola((await _caso(nur)).id)


async def test_friday_case_waits_until_monday(encendido, monkeypatch):
    monkeypatch.setattr(settings, "feriados", "")
    p, caso = await _auto()
    viernes = datetime(2026, 10, 30, 10, 0, tzinfo=LA_PAZ)
    await _aprobado_el(p, caso, viernes)
    for momento, en_cola in (
        (datetime(2026, 10, 31, 12, 0, tzinfo=LA_PAZ), False),  # Saturday
        (datetime(2026, 11, 2, 9, 59, tzinfo=LA_PAZ), False),  # Monday, before a full day
        (datetime(2026, 11, 2, 10, 1, tzinfo=LA_PAZ), True),
    ):
        monkeypatch.setattr(sync_simat, "ahora", lambda m=momento: m)
        assert bool(await _en_cola(caso.id)) is en_cola


async def test_confirm_endpoint_guards(encendido, client, make_user):
    p, _ = await _auto()
    async with SessionLocal() as s:
        otra = Entidad(nombre=f"Otra {uuid.uuid4().hex[:6]}", nivel=Alcance.nacional,
                       origen=Origen.manual)  # fmt: skip
        s.add(otra)
        await s.commit()
    await login(client, (await make_user(Rol.analista, institucion_id=otra.id)).email)
    assert (await client.post(f"/api/propuestas/{p.id}/confirmar")).status_code == 404
    await login(client, (await make_user(Rol.consulta)).email)
    assert (await client.post(f"/api/propuestas/{p.id}/confirmar")).status_code == 403


async def test_confirm_is_idempotent(encendido, make_user):
    p, caso = await _auto()
    analista = await make_user(Rol.analista)
    async with SessionLocal() as s:
        p = await s.get(Propuesta, p.id)
        await aa.confirmar(s, p, analista)
        await aa.confirmar(s, p, analista)
        await s.commit()
        filas = await s.scalars(
            select(Auditoria.id).where(Auditoria.objeto_id == str(caso.id),
                                       Auditoria.accion == "confirmar")
        )  # fmt: skip
        assert len(list(filas)) == 1


async def test_wrong_sample_of_case_in_simat_closes_without_undo(encendido, make_user):
    p, caso = await _auto()
    analista = await make_user(Rol.analista)
    async with SessionLocal() as s:
        s.add(SyncSimat(objeto_tipo="caso", objeto_id=caso.id, operacion="crear", payload={},
                        estado=EstadoSync.enviado))  # fmt: skip
        await s.commit()
    async with SessionLocal() as s:
        r = await aa.revisar_muestra(s, p.id, False, analista, "No era un caso.")
        await s.commit()
    assert r == {
        "apagado": None,
        "acierto": False,
        "revertida": False,
        "detalle": "El caso ya se envió al SIMAT; anúlelo a mano.",
    }
    async with SessionLocal() as s:
        m = await s.get(MuestraRevision, p.id)
        assert await s.get(Caso, caso.id) is not None  # the case stays
        await s.execute(delete(SyncSimat).where(SyncSimat.objeto_id == caso.id))
        await s.commit()
    assert m.revisada and m.acierto is False


async def test_ficha_lists_the_caso_codice_the_system_really_applied(encendido, client, make_user):
    p, caso = await _auto()
    async with SessionLocal() as s:  # a SIMAT classification elsewhere: its approval also lists
        crear = await s.scalar(  # this case's creation row, but it is not what created the case
            select(Auditoria.id).where(
                Auditoria.objeto_tipo == "caso",
                Auditoria.objeto_id == str(caso.id),
                Auditoria.accion == "crear",
            )
        )
        otra = Propuesta(
            agente="classifier", objeto_tipo="clasificacion_caso", objeto_id=uuid.uuid4(),
            version_prompt="prompt_v3", estado=EstadoPropuesta.aprobada,
            aprobada_por_sistema=True, contenido={},
        )  # fmt: skip
        s.add(otra)
        await s.flush()
        s.add(Auditoria(
            accion="aprobar_sistema", objeto_tipo="propuesta", objeto_id=str(otra.id),
            despues={"auditoria": [str(crear)]},
        ))  # fmt: skip
        await s.commit()
    await login(client, (await make_user(Rol.analista)).email)
    lista = (await client.get(f"/api/casos/{caso.id}")).json()["aplicadas_por_sistema"]
    assert [x["id"] for x in lista] == [str(p.id)]
    assert lista[0]["nombre"] == "Casos nuevos (CÓDICE o carga manual)"


async def test_sample_answer_of_an_applied_caso_codice_names_the_case(encendido, client, make_user):
    p, caso = await _auto()
    await login(client, (await make_user(Rol.analista)).email)
    r = await client.post(f"/api/aprendizaje/muestra/{p.id}", json={"acierto": True})
    assert r.status_code == 200 and r.json()["caso_id"] == str(caso.id)
