"""Block 2 review, documents and replies of the ficha (B2-05, B2-15, B2-35)."""

import io
import uuid

import pytest
from PIL import Image
from sqlalchemy import func, select

from app.agents.evaluador import tasks as evaluador_tasks
from app.core.config import settings
from app.core.dates import hoy_la_paz
from app.core.db import SessionLocal
from app.models import (
    Acuerdo,
    Alerta,
    Caso,
    CasoHdr,
    Compromiso,
    Demanda,
    MuestraRevision,
    Propuesta,
    Respuesta,
    Seguimiento,
)
from app.models.base import Origen, Rol
from app.models.demanda import EstadoCompromiso, EstadoDemanda
from app.models.propuesta import EstadoPropuesta
from app.services import aprobacion_automatica as aa
from app.services import cumplimiento as cump
from app.services import respuestas as svc
from app.services.propuestas import RevisionError
from tests.conftest import login
from tests.test_aprobacion_automatica import _hdr_aprobada
from tests.test_avances_hdr_documento import _seguimiento
from tests.test_enlace_responde import _asignada


def _png() -> bytes:
    b = io.BytesIO()
    Image.new("L", (50, 50), 200).save(b, "PNG")
    return b.getvalue() + uuid.uuid4().bytes


@pytest.fixture(autouse=True)
def _almacen(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "documentos_dir", str(tmp_path))


@pytest.fixture
def encolados(monkeypatch):
    cola: list[tuple[str, str]] = []
    for nombre in ("evaluar_respuesta", "evaluar_seguimiento"):
        monkeypatch.setattr(
            getattr(evaluador_tasks, nombre), "delay", lambda i, n=nombre: cola.append((n, i))
        )
    return cola


async def test_b2_05_enlace_reply_with_file_is_registered_once(
    client, make_user, institucion, encolados
):
    # The liaison's screen: upload the file, then POST /api/respuestas with its id.
    _, unidad, caso, _, compromiso = await _asignada(client, make_user, institucion)
    enlace = await make_user(Rol.entidad, entidad_id=unidad.id)
    await login(client, enlace.email)
    r = await client.post(
        "/api/documentos/carga",
        files={"archivo": ("a.png", _png())},
        data={"tipo": "respuesta", "caso_id": str(caso.id), "solo_adjuntar": "true"},
    )
    assert r.status_code == 202, r.text
    r = await client.post(
        "/api/respuestas",
        json={
            "compromiso_id": str(compromiso.id),
            "cite": "MMAyA-7/2026",
            "fecha": hoy_la_paz().isoformat(),
            "documento_id": r.json()["documento_id"],
        },
    )
    assert r.status_code == 201, r.text
    async with SessionLocal() as s:
        n_resp = await s.scalar(
            select(func.count()).where(Respuesta.compromiso_id == compromiso.id)
        )
        n_seg = await s.scalar(select(func.count()).where(Seguimiento.caso_id == caso.id))
    # One reply (the timeline's only entry for it), no extra «Respuesta recibida» seguimiento.
    assert (n_resp, n_seg) == (1, 0)
    assert [n for n, _ in encolados] == ["evaluar_respuesta"]  # one evaluator proposal


async def test_b2_05_a_reply_uploaded_alone_is_still_read(
    client, make_user, institucion, encolados
):
    # Without solo_adjuntar (Documentos block), the file still joins as a follow-up to be read.
    _, unidad, caso, *_ = await _asignada(client, make_user, institucion)
    enlace = await make_user(Rol.entidad, entidad_id=unidad.id)
    await login(client, enlace.email)
    r = await client.post(
        "/api/documentos/carga",
        files={"archivo": ("a.png", _png())},
        data={"tipo": "respuesta", "caso_id": str(caso.id)},
    )
    assert r.status_code == 202, r.text
    assert [n for n, _ in encolados] == ["evaluar_seguimiento"]


async def test_b2_15_removing_an_hdr_takes_its_system_evaluated_replies(
    client, make_user, institucion
):
    _, unidad, caso, demanda, _ = await _asignada(client, make_user, institucion)
    nur = f"N{uuid.uuid4().hex[:8]}"
    async with SessionLocal() as s:
        sistema = str((await aa.usuario_sistema(s)).id)
        d = await s.get(Demanda, demanda.id)
        d.estado, d.fecha_atencion = EstadoDemanda.cumplida, hoy_la_paz()  # the system closed it
        r = Respuesta(
            demanda_id=demanda.id, entidad_id=unidad.id, fecha=hoy_la_paz(),
            origen=Origen.codice, codice_fuente="codice2", codice_nur=nur,
            evaluacion={"resultado": "satisface", "usuario_id": sistema},
        )  # fmt: skip
        s.add(r)
        await s.commit()
    async with SessionLocal() as s:
        await svc.quitar_de_hdr(s, caso.id, "codice2", nur)
        await s.commit()
    async with SessionLocal() as s:
        assert await s.get(Respuesta, r.id) is None
        assert (await s.get(Demanda, demanda.id)).estado == EstadoDemanda.pendiente


async def test_b2_15_removing_an_hdr_retires_the_system_evaluations_of_its_replies(
    client, make_user, institucion
):
    # The document was associated wrongly, not judged wrongly: no label, out of the sample.
    _, unidad, caso, demanda, _ = await _asignada(client, make_user, institucion)
    nur = f"N{uuid.uuid4().hex[:8]}"
    async with SessionLocal() as s:
        sistema = str((await aa.usuario_sistema(s)).id)
        resp = [
            Respuesta(
                demanda_id=demanda.id, entidad_id=unidad.id, fecha=hoy_la_paz(),
                origen=Origen.codice, codice_fuente="codice2", codice_nur=nur,
                evaluacion={"resultado": "parcial", "usuario_id": sistema},
            )
            for _ in range(2)
        ]  # fmt: skip
        s.add_all(resp)
        await s.flush()
        props = [
            Propuesta(
                agente="evaluador", objeto_tipo="evaluacion_respuesta", objeto_id=r.id,
                version_prompt="prompt_v1", contenido={"caso_id": str(caso.id)},
                estado=EstadoPropuesta.aprobada, aprobada_por_sistema=True,
            )
            for r in resp
        ]  # fmt: skip
        s.add_all(props)
        await s.flush()
        pendiente, revisada = props
        s.add_all([
            MuestraRevision(propuesta_id=pendiente.id),
            MuestraRevision(propuesta_id=revisada.id, revisada=True, acierto=True),
        ])  # fmt: skip
        await s.commit()
    async with SessionLocal() as s:
        await svc.quitar_de_hdr(s, caso.id, "codice2", nur)
        await s.commit()
    async with SessionLocal() as s:
        for p in props:
            assert (await s.get(Propuesta, p.id)).estado == EstadoPropuesta.reemplazada
        assert await s.get(MuestraRevision, pendiente.id) is None
        m = await s.get(MuestraRevision, revisada.id)
        assert m.revisada and m.acierto is True


async def test_b2_15_a_point_closed_in_vigilancia_does_not_reopen_by_itself(
    client, make_user, institucion
):
    _, unidad, caso, demanda, _ = await _asignada(client, make_user, institucion)
    nur = f"N{uuid.uuid4().hex[:8]}"
    async with SessionLocal() as s:
        sistema = str((await aa.usuario_sistema(s)).id)
        (await s.get(Caso, caso.id)).estado = "vigilancia"
        d = await s.get(Demanda, demanda.id)
        d.estado, d.fecha_atencion = EstadoDemanda.cumplida, hoy_la_paz()
        s.add(Respuesta(
            demanda_id=demanda.id, entidad_id=unidad.id, fecha=hoy_la_paz(),
            origen=Origen.codice, codice_fuente="codice2", codice_nur=nur,
            evaluacion={"resultado": "satisface", "usuario_id": sistema},
        ))  # fmt: skip
        await s.commit()
    async with SessionLocal() as s:
        with pytest.raises(svc.EvaluacionError) as e:
            await svc.quitar_de_hdr(s, caso.id, "codice2", nur)
        assert e.value.status_code == 409


async def test_b2_15_a_persons_evaluation_stays(client, make_user, institucion):
    analista, unidad, caso, demanda, _ = await _asignada(client, make_user, institucion)
    nur = f"N{uuid.uuid4().hex[:8]}"
    async with SessionLocal() as s:
        r = Respuesta(
            demanda_id=demanda.id, entidad_id=unidad.id, fecha=hoy_la_paz(),
            origen=Origen.codice, codice_fuente="codice2", codice_nur=nur,
            evaluacion={"resultado": "parcial", "usuario_id": str(analista.id)},
        )  # fmt: skip
        s.add(r)
        await s.commit()
    async with SessionLocal() as s:
        await svc.quitar_de_hdr(s, caso.id, "codice2", nur)
        await s.commit()
    async with SessionLocal() as s:
        assert await s.get(Respuesta, r.id) is not None


def _caida(*_):
    raise ConnectionError("redis down")


async def test_b2_35_avance_upload_survives_a_queue_failure_and_retries(
    institucion, client, make_user, monkeypatch, encolados
):
    caso, seg = await _seguimiento(institucion)
    encolados.clear()
    await login(client, (await make_user()).email)
    url = f"/api/casos/{caso.id}/seguimientos/{seg.id}/documento"
    with monkeypatch.context() as m:
        m.setattr(evaluador_tasks.evaluar_seguimiento, "delay", _caida)
        r = await client.post(url, files={"archivo": ("a.png", _png())})
    assert r.status_code == 202, r.text
    assert r.json()["aviso"]
    doc_id = r.json()["documento_id"]
    # The retry is not stuck on «ya tiene un documento»: the stored one is queued again.
    r = await client.post(url, files={"archivo": ("a.png", _png())})
    assert r.status_code == 202, r.text
    assert r.json()["documento_id"] == doc_id
    assert encolados == [("evaluar_seguimiento", str(seg.id))]
    async with SessionLocal() as s:  # once read, another upload is refused as before
        s.add(Propuesta(
            agente="evaluador", objeto_tipo="evaluacion_seguimiento", objeto_id=seg.id,
            version_prompt="prompt_v1", contenido={"seguimiento_id": str(seg.id)},
        ))  # fmt: skip
        await s.commit()
    r = await client.post(url, files={"archivo": ("a.png", _png())})
    assert r.status_code == 409 and r.json()["detail"] == "El seguimiento ya tiene un documento."


async def test_b2_35_ficha_upload_survives_a_queue_failure(
    client, make_user, institucion, monkeypatch
):
    from app.agents.detector import tasks as detector_tasks

    monkeypatch.setattr(settings, "admin_institucion", institucion.nombre)  # the owner (rule 8)
    _, _, caso, *_ = await _asignada(client, make_user, institucion)
    monkeypatch.setattr(detector_tasks.carga_manual, "delay", _caida)
    r = await client.post(
        "/api/documentos/carga",
        files={"archivo": ("a.png", _png())},
        data={"tipo": "acta", "caso_id": str(caso.id)},
    )
    assert r.status_code == 202, r.text
    assert r.json()["aviso"] and r.json()["documento_id"]


# --- fix round 1 -------------------------------------------------------------------------------


async def _quitar(caso_id, nur):
    async with SessionLocal() as s:
        await svc.quitar_de_hdr(s, caso_id, "codice2", nur)
        await s.commit()


async def _cerrada_por_acta(client, make_user, institucion):
    """A demand closed by E12: an acta commitment already done answers it."""
    _, unidad, caso, demanda, _ = await _asignada(client, make_user, institucion)
    async with SessionLocal() as s:
        acta = Acuerdo(caso_id=caso.id, origen=Origen.manual)
        s.add(acta)
        await s.flush()
        k = Compromiso(
            acuerdo_id=acta.id, texto="Entregar tuberías", estado=EstadoCompromiso.cumplido,
            origen=Origen.manual,
        )  # fmt: skip
        s.add(k)
        await s.flush()
        await cump.vincular_acta(
            s, await s.get(Caso, caso.id), await s.get(Demanda, demanda.id), k.id
        )
        await s.commit()
    return unidad, caso, demanda, k


@pytest.mark.parametrize("evaluada", [False, True])
async def test_b2_15_removing_replies_that_never_closed_the_point_keeps_it_closed(
    client, make_user, institucion, evaluada
):
    # Unevaluated, or a system `parcial`: they did not close the demand, the acta (E12) did.
    unidad, caso, demanda, k = await _cerrada_por_acta(client, make_user, institucion)
    nur = f"N{uuid.uuid4().hex[:8]}"
    async with SessionLocal() as s:
        sistema = str((await aa.usuario_sistema(s)).id)
        r = Respuesta(
            demanda_id=demanda.id, entidad_id=unidad.id, fecha=hoy_la_paz(),
            origen=Origen.codice, codice_fuente="codice2", codice_nur=nur,
            **({"evaluacion": {"resultado": "parcial", "usuario_id": sistema}} if evaluada else {}),
        )  # fmt: skip
        s.add(r)
        await s.commit()
    await _quitar(caso.id, nur)
    async with SessionLocal() as s:
        assert await s.get(Respuesta, r.id) is None
        assert (await s.get(Demanda, demanda.id)).estado == EstadoDemanda.cumplida
        assert (await s.get(Compromiso, k.id)).demanda_id == demanda.id


async def _parcial_con_promesa(client, make_user, institucion):
    """A system `parcial` reply whose dated promise became a fulfilment commitment."""
    _, unidad, caso, demanda, _ = await _asignada(client, make_user, institucion)
    await make_user(Rol.entidad, entidad_id=unidad.id)  # the liaison gets the `asignado` alert
    nur = f"N{uuid.uuid4().hex[:8]}"
    async with SessionLocal() as s:
        sistema = str((await aa.usuario_sistema(s)).id)
        k = await cump.crear(
            s, await s.get(Caso, caso.id), await s.get(Demanda, demanda.id), "Pozo", None
        )
        r = Respuesta(
            demanda_id=demanda.id, entidad_id=unidad.id, fecha=hoy_la_paz(),
            origen=Origen.codice, codice_fuente="codice2", codice_nur=nur,
            evaluacion={
                "resultado": "parcial", "usuario_id": sistema, "promesa_compromiso_id": str(k.id),
            },
        )  # fmt: skip
        s.add(r)
        await s.commit()
    return caso, nur, k


async def test_b2_15_an_unstarted_promise_goes_with_its_reply(client, make_user, institucion):
    caso, nur, k = await _parcial_con_promesa(client, make_user, institucion)
    async with SessionLocal() as s:
        assert await s.scalar(select(func.count()).where(Alerta.objeto_id == k.id))
    await _quitar(caso.id, nur)
    async with SessionLocal() as s:
        assert await s.get(Compromiso, k.id) is None
        assert not await s.scalar(select(func.count()).where(Alerta.objeto_id == k.id))


async def test_b2_15_a_started_promise_refuses_the_removal(client, make_user, institucion):
    caso, nur, k = await _parcial_con_promesa(client, make_user, institucion)
    async with SessionLocal() as s:
        (await s.get(Compromiso, k.id)).estado = EstadoCompromiso.en_cumplimiento
        await s.commit()
    async with SessionLocal() as s:
        with pytest.raises(svc.EvaluacionError) as e:
            await svc.quitar_de_hdr(s, caso.id, "codice2", nur)
        assert e.value.status_code == 409


async def test_b2_15_reverting_an_hdr_link_that_cannot_reopen_is_a_clean_409(
    institucion, make_user
):
    # The reopen hits cump.descartar's «en curso» inside revertir's savepoint.
    async with SessionLocal() as s:
        sistema = str((await aa.usuario_sistema(s)).id)
        await s.commit()
    analista = await make_user(Rol.analista)
    caso_id, p_id, nur = await _hdr_aprobada(
        institucion, evaluacion={"resultado": "satisface", "usuario_id": sistema}
    )
    async with SessionLocal() as s:
        d = await s.scalar(select(Demanda).where(Demanda.caso_id == caso_id))
        d.estado = EstadoDemanda.atendida
        k = await cump.crear(s, await s.get(Caso, caso_id), d, "Pozo", None)
        k.estado = EstadoCompromiso.en_cumplimiento  # started: the reply cannot be undone
        await s.commit()
    async with SessionLocal() as s:
        with pytest.raises(RevisionError) as e:
            await aa.reversion.revertir(s, await s.get(Propuesta, p_id), analista, "No era.")
        assert e.value.status_code == 409
        await s.rollback()
    async with SessionLocal() as s:  # nothing changed
        assert await s.scalar(select(func.count()).where(CasoHdr.nur == nur)) == 1
        assert await s.scalar(select(func.count()).where(Respuesta.codice_nur == nur)) == 1


async def test_b2_35_the_ficha_keeps_offering_the_upload_until_the_document_is_read(
    institucion, client, make_user, encolados
):
    caso, seg = await _seguimiento(institucion)
    await login(client, (await make_user()).email)
    url = f"/api/casos/{caso.id}/seguimientos/{seg.id}/documento"
    assert (await client.post(url, files={"archivo": ("a.png", _png())})).status_code == 202

    async def puede_subir():
        ficha = (await client.get(f"/api/casos/{caso.id}")).json()
        return next(x for x in ficha["seguimientos"] if x["id"] == str(seg.id))["puede_subir"]

    assert await puede_subir() is True
    r = await client.post(url, files={"archivo": ("b.png", _png())})  # another file
    assert r.status_code == 202
    assert r.json()["aviso"] == "Se volvió a poner en lectura el documento guardado."
    async with SessionLocal() as s:
        s.add(Propuesta(
            agente="evaluador", objeto_tipo="evaluacion_seguimiento", objeto_id=seg.id,
            version_prompt="prompt_v1", contenido={"seguimiento_id": str(seg.id)},
        ))  # fmt: skip
        await s.commit()
    assert await puede_subir() is False
