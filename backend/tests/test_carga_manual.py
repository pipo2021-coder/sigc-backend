import io
import uuid
from datetime import timedelta

import pytest
from PIL import Image
from sqlalchemy import delete, select

from app.agents import llm
from app.agents.detector import manual as mod
from app.agents.detector import tasks
from app.agents.detector.agent import VERSIONES_VIGENTES
from app.agents.detector.manual import carga_manual
from app.agents.detector.schema import DeteccionV3
from app.core.config import settings
from app.core.dates import hoy_la_paz
from app.core.db import SessionLocal
from app.models import (
    Alerta,
    Caso,
    CasoDocumento,
    CasoHdr,
    Demanda,
    Documento,
    Evento,
    Propuesta,
)
from app.models.base import Rol
from app.models.propuesta import EstadoPropuesta
from app.services import aprobacion_automatica
from app.services.texto_documento import ExtraccionFallida, TextoExtraido
from tests.conftest import codigo_caso, login

pytestmark = pytest.mark.usefixtures("sin_aplicacion_automatica")  # analyst-review tests
INTENTAR = aprobacion_automatica.intentar  # the real one, before the marker switches it off

AYER = hoy_la_paz() - timedelta(days=1)
DET = {
    "tipo": "pliego", "confianza": 0.9, "justificacion": "Pliego de regantes.", "fase": "latente",
    "titulo": "Pliego manual", "organizacion": "CENTRAL X", "departamento": "COCHABAMBA",
    "municipio": "TIRAQUE", "puntos": [{"texto": "Construir represa", "plazo": None}],
}  # fmt: skip


def _png() -> bytes:
    b = io.BytesIO()
    Image.new("L", (50, 50), 200).save(b, "PNG")
    return b.getvalue() + uuid.uuid4().bytes


def _llm(det=DET, textos=None):
    async def completar(sistema, texto, esquema, *, contexto=None):
        if textos is not None:
            textos.append(texto)
        if det is None:
            return llm.Resultado(None, 2, 10, "no valida")
        return llm.Resultado(DeteccionV3.model_validate(det), 1, 100)

    return completar


@pytest.fixture(autouse=True)
async def limpio(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "documentos_dir", str(tmp_path))
    llamadas = []
    monkeypatch.setattr(tasks.carga_manual, "delay", lambda *a: llamadas.append(a))

    async def texto(session, doc):
        return TextoExtraido("Pliego. Llamar al 71234567", "ocr", 1, False)

    monkeypatch.setattr(mod, "texto_de", texto)

    async def borrar():
        async with SessionLocal() as s:
            await s.execute(delete(Propuesta).where(Propuesta.objeto_tipo == "caso_codice"))
            casos = select(Caso.id).where(
                Caso.codice_expediente.like("codice2:M%") | (Caso.titulo == "Pliego manual")
            )
            eventos = select(Evento.id).where(Evento.caso_id.in_(casos))
            await s.execute(delete(Alerta).where(Alerta.objeto_id.in_(eventos)))
            await s.execute(delete(Evento).where(Evento.caso_id.in_(casos)))
            await s.execute(delete(Caso).where(Caso.codice_expediente.like("codice2:M%")))
            await s.execute(delete(Caso).where(Caso.titulo == "Pliego manual"))
            await s.commit()

    await borrar()
    yield llamadas
    await borrar()


@pytest.fixture
def duena(institucion, monkeypatch):
    monkeypatch.setattr(settings, "admin_institucion", institucion.nombre)
    return institucion


async def _subir(client, contenido, tipo="pliego", nombre="a.png", **extra):
    return await client.post(
        "/api/documentos/carga",
        files={"archivo": (nombre, contenido)},
        data={"tipo": tipo, **extra},
    )


async def test_upload_queues_task_and_task_creates_proposal(client, make_user, limpio, duena):
    user = await make_user(Rol.analista)
    await login(client, user.email)
    r = await _subir(client, _png(), nur="M123/2026")
    assert r.status_code == 202, r.text
    doc_id = r.json()["documento_id"]
    assert limpio == [(doc_id, str(user.id), "pliego", "M123/2026")]
    textos = []
    async with SessionLocal() as s:
        p = await carga_manual(
            s, uuid.UUID(doc_id), user.id, "pliego", "M123/2026", completar=_llm(textos=textos)
        )
    c = p.contenido
    assert c["fuente"] == "manual" and c["nur"] == "M123/2026" and c["documento_id"] == doc_id
    assert c["cargado_por"] == str(user.id) and c["municipio_ine"] == "031601"
    assert c["escaneo"]["documento_ids"] == [doc_id] and p.estado == EstadoPropuesta.pendiente
    assert "71234567" in textos[0] and "Carga manual" in textos[0]  # full text (2026-10-30)
    async with SessionLocal() as s:  # re-run returns the same proposal
        otra = await carga_manual(s, uuid.UUID(doc_id), user.id, "pliego", "M123/2026")
    assert otra.id == p.id
    inbox = (await client.get("/api/propuestas", params={"tipo": "caso_codice"})).json()
    assert str(p.id) in [i["id"] for i in inbox["items"]]


async def test_upload_normalises_a_v2_hdr_code(client, make_user, limpio, duena):
    await login(client, (await make_user(Rol.analista)).email)
    r = await _subir(client, _png(), nur=" e-mdpmaya/261109-0001 ")
    assert r.status_code == 202, r.text
    assert limpio[0][3] == "E-MDPMAyA/261109-0001"  # what the task stores in nur and CasoHdr


async def test_rejects_bad_format_size_nur_and_role(client, make_user, duena):
    await login(client, (await make_user(Rol.analista)).email)
    zip_ = b"PK\x03\x04" + b"0" * 100
    r = await _subir(client, zip_, nombre="a.exe")
    assert r.status_code == 415 and "Formato no admitido" in r.json()["detail"]
    grande = _png() + b"0" * settings.documento_max_bytes
    r = await _subir(client, grande)
    assert r.status_code == 413 and r.json()["detail"] == "El archivo supera 25 MB."
    assert (await _subir(client, _png(), nur="a b;")).status_code == 422
    assert (await _subir(client, _png(), nur="x" * 41)).status_code == 422
    assert (await _subir(client, _png(), tipo="otro")).status_code == 422
    await login(client, (await make_user(Rol.consulta)).email)
    assert (await _subir(client, _png())).status_code == 403


async def test_invalid_output_and_otro_override(make_user):
    user = await make_user(Rol.analista)
    async with SessionLocal() as s:
        doc = await _doc(s)
        p = await carga_manual(s, doc, user.id, "pliego", None, completar=_llm(det=None))
    assert p.estado == EstadoPropuesta.requiere_revision
    assert "salida_invalida" in p.contenido["revision"]


async def test_a_document_that_is_not_a_case_is_discarded_with_its_reason(make_user):
    # Álvaro 05/11/2026 (simulacro Achocalla): the uploader's type no longer overrides the
    # Detector's "otro"; the system discards it and says why, nothing to approve.
    user = await make_user(Rol.analista)
    motivo = "Es una gestión de un gobierno municipal; no hay organización ni medida de presión."
    async with SessionLocal() as s:
        doc = await _doc(s)
        det = DET | {"tipo": "otro", "justificacion": motivo}
        p = await carga_manual(s, doc, user.id, "pliego", None, completar=_llm(det=det))
    assert p.estado == EstadoPropuesta.rechazada and p.motivo == motivo
    assert p.contenido["revision"] == ["no_es_caso"] and p.revisado_at is not None
    assert p.contenido["deteccion"]["tipo"] == "otro"


async def test_an_illegible_scan_is_never_discarded_on_its_own(make_user, monkeypatch):
    # Álvaro 05/11/2026: a handwritten pliego the OCR and the model could not read must reach a
    # person, even if the Detector, reading noise, calls it "otro".
    async def ilegible(session, doc):
        return TextoExtraido("co“unilad Aisa ev Pr mt.", "ocr", 1, confianza_ocr=39.2)

    monkeypatch.setattr(mod, "texto_de", ilegible)
    user = await make_user(Rol.analista)
    async with SessionLocal() as s:
        doc = await _doc(s)
        det = DET | {"tipo": "otro", "justificacion": "Texto sin sentido."}
        p = await carga_manual(s, doc, user.id, "pliego", None, completar=_llm(det=det))
    assert p.estado == EstadoPropuesta.requiere_revision
    assert "manuscrito_ilegible" in p.contenido["revision"]


async def test_existing_nur_case_needs_review(make_user, duena):
    user = await make_user(Rol.analista)
    async with SessionLocal() as s:
        doc = await _doc(s)
        caso = Caso(
            id=uuid.uuid4(), codigo=codigo_caso(),
            tipo_origen="pliego", titulo="Previo", estado="recibido", alcance="nacional",
            institucion_propietaria_id=duena.id, origen="manual",
            codice_expediente="codice2:M7",
        )  # fmt: skip
        s.add(caso)
        await s.flush()
        s.add(CasoHdr(caso_id=caso.id, fuente="codice2", nur="M7", origen="manual"))
        await s.commit()
        p = await carga_manual(s, doc, user.id, "pliego", "M7", completar=_llm())
    assert p.estado == EstadoPropuesta.requiere_revision
    assert "hdr_con_caso" in p.contenido["revision"]


async def _doc(s):
    from app.services.almacen import guardar_documento

    d = await guardar_documento(s, _png(), "pliego")
    await s.commit()
    return d.id


async def test_approving_manual_without_nur_links_document(client, make_user, duena):
    user = await make_user(Rol.analista)
    async with SessionLocal() as s:
        doc = await _doc(s)
        p = await carga_manual(s, doc, user.id, "pliego", None, completar=_llm())
    await login(client, user.email)
    r = await client.post(f"/api/propuestas/{p.id}/aprobar")
    assert r.status_code == 200, r.text
    async with SessionLocal() as s:
        caso = await s.scalar(select(Caso).where(Caso.titulo == "Pliego manual"))
        assert caso.codice_expediente is None
        link = await s.scalar(select(CasoDocumento).where(CasoDocumento.caso_id == caso.id))
        assert link.documento_id == doc and link.origen.value == "manual"


async def test_approving_enriched_codice_proposal_links_scans(client, make_user, duena):
    user = await make_user(Rol.analista)
    async with SessionLocal() as s:
        doc = await _doc(s)
        s.add(
            Propuesta(
                agente="detector", version_prompt=VERSIONES_VIGENTES[0], objeto_tipo="caso_codice",
                justificacion="x", estado=EstadoPropuesta.pendiente,
                contenido={
                    "fuente": "codice2", "nur": "M99", "fecha": "2026-03-01", "referencia": "P",
                    "revision": [], "escaneo": {"documento_ids": [str(doc)]},
                    "deteccion": {"tipo": "pliego", "titulo": "Pliego manual", "puntos": []},
                },
            )
        )  # fmt: skip
        await s.commit()
        pid = await s.scalar(select(Propuesta.id).where(Propuesta.contenido["nur"].astext == "M99"))
    await login(client, user.email)
    assert (await client.post(f"/api/propuestas/{pid}/aprobar")).status_code == 200
    async with SessionLocal() as s:
        caso = await s.scalar(select(Caso).where(Caso.codice_expediente == "codice2:M99"))
        link = await s.scalar(select(CasoDocumento).where(CasoDocumento.caso_id == caso.id))
        assert link.documento_id == doc and link.origen.value == "codice"
        await s.execute(delete(CasoDocumento).where(CasoDocumento.caso_id == caso.id))
        await s.execute(delete(Documento).where(Documento.id == doc))
        await s.commit()


async def test_upload_is_audited(client, make_user, duena):
    from app.models import Auditoria

    user = await make_user(Rol.analista)
    await login(client, user.email)
    doc_id = (await _subir(client, _png(), nur="M5")).json()["documento_id"]
    async with SessionLocal() as s:
        fila = await s.scalar(
            select(Auditoria).where(
                Auditoria.objeto_tipo == "documento",
                Auditoria.despues["documento_id"].astext == doc_id,
            )
        )
    assert fila.usuario_id == user.id and fila.despues["accion"] == "carga_manual"


async def test_reupload_after_rejection_makes_new_proposal(client, make_user, duena):
    user = await make_user(Rol.analista)
    await login(client, user.email)
    contenido = _png()
    doc_id = uuid.UUID((await _subir(client, contenido)).json()["documento_id"])
    async with SessionLocal() as s:
        p = await carga_manual(s, doc_id, user.id, "pliego", None, completar=_llm(det=None))
    assert p.estado == EstadoPropuesta.requiere_revision
    r = await client.post(f"/api/propuestas/{p.id}/rechazar", json={"motivo": "ilegible"})
    assert r.status_code == 200, r.text
    assert (await _subir(client, contenido)).json()["documento_id"] == str(doc_id)
    async with SessionLocal() as s:
        nueva = await carga_manual(s, doc_id, user.id, "pliego", None, completar=_llm())
    assert nueva.id != p.id and nueva.estado == EstadoPropuesta.pendiente


async def test_the_same_file_uploaded_again_while_in_analysis_is_refused(
    client, make_user, limpio, duena
):
    """Simulacro 05/11/2026: the same pliego uploaded twice made two proposals (two tasks ran
    at once). While the first is being read or waits in Validación, the second is a 409."""
    user = await make_user(Rol.analista)
    await login(client, user.email)
    contenido = _png()
    doc_id = (await _subir(client, contenido)).json()["documento_id"]
    r = await _subir(client, contenido)  # still being read: no proposal yet
    assert r.status_code == 409 and "ya se está analizando" in r.json()["detail"]
    async with SessionLocal() as s:
        await carga_manual(s, uuid.UUID(doc_id), user.id, "pliego", None, completar=_llm())
    r = await _subir(client, contenido)  # its proposal waits in Validación
    assert r.status_code == 409 and "Validación" in r.json()["detail"]
    assert len(limpio) == 1  # one analysis only


async def test_empty_ocr_cannot_be_approved(client, make_user, duena, monkeypatch):
    async def vacio(session, doc):
        return TextoExtraido("  ", "ocr", 1, False)

    monkeypatch.setattr(mod, "texto_de", vacio)
    user = await make_user(Rol.analista)
    async with SessionLocal() as s:
        p = await carga_manual(s, await _doc(s), user.id, "pliego", None, completar=_llm())
    assert p.estado == EstadoPropuesta.requiere_revision
    assert "escaneo_vacio" in p.contenido["revision"]
    # drill 05/11: "La salida no validó" read as a model failure; nothing was sent to it
    assert (
        p.justificacion
        == "El documento no tiene texto legible: revise el archivo o súbalo de nuevo."
    )
    await login(client, user.email)
    assert (await client.post(f"/api/propuestas/{p.id}/aprobar")).status_code == 409


async def test_manual_proposal_hidden_from_other_institution(client, make_user, duena):
    from app.models import Entidad
    from app.models.base import Alcance, Origen

    user = await make_user(Rol.analista)
    async with SessionLocal() as s:
        p = await carga_manual(s, await _doc(s), user.id, "pliego", None, completar=_llm())
        otra = Entidad(
            nombre=f"Otra {uuid.uuid4().hex[:6]}", nivel=Alcance.nacional, origen=Origen.manual
        )
        s.add(otra)
        await s.commit()
    await login(client, (await make_user(Rol.analista, institucion_id=otra.id)).email)
    items = (await client.get("/api/propuestas", params={"tipo": "caso_codice"})).json()["items"]
    assert str(p.id) not in [i["id"] for i in items]
    assert (await client.get(f"/api/propuestas/{p.id}")).status_code == 404


async def test_upload_requires_owner_institution(client, make_user, duena):
    from app.models import Entidad
    from app.models.base import Alcance, Origen

    async with SessionLocal() as s:
        otra = Entidad(
            nombre=f"Otra {uuid.uuid4().hex[:6]}", nivel=Alcance.nacional, origen=Origen.manual
        )
        s.add(otra)
        await s.commit()
    await login(client, (await make_user(Rol.analista, institucion_id=otra.id)).email)
    r = await _subir(client, _png())
    assert r.status_code == 403
    assert r.json()["detail"] == "Solo la institución dueña de los casos puede cargar pliegos."


async def test_extraction_failure_parks_proposal(make_user, monkeypatch):
    async def malo(session, doc):
        raise ExtraccionFallida("tesseract falló")

    monkeypatch.setattr(mod, "texto_de", malo)
    user = await make_user(Rol.analista)
    async with SessionLocal() as s:
        p = await carga_manual(s, await _doc(s), user.id, "pliego", None, completar=_llm())
    assert p.estado == EstadoPropuesta.requiere_revision
    assert "escaneo_error" in p.contenido["revision"]
    assert p.contenido["error"] == "ExtraccionFallida"
    assert p.justificacion == "No se pudo leer el documento: revise el archivo o súbalo de nuevo."


async def test_bad_request_from_llm_parks_proposal(make_user):
    import litellm

    async def malo(sistema, texto, esquema, *, contexto=None):
        raise litellm.BadRequestError("x", model="m", llm_provider="openai")

    user = await make_user(Rol.analista)
    async with SessionLocal() as s:
        p = await carga_manual(s, await _doc(s), user.id, "pliego", None, completar=malo)
    assert p.estado == EstadoPropuesta.requiere_revision
    assert "escaneo_error" in p.contenido["revision"]
    assert p.contenido["error"] == "BadRequestError"


async def test_document_already_linked_to_case_needs_review(make_user, duena):
    user = await make_user(Rol.analista)
    async with SessionLocal() as s:
        doc = await _doc(s)
        caso = Caso(
            id=uuid.uuid4(), codigo=codigo_caso(),
            tipo_origen="pliego", titulo="Pliego manual", estado="recibido", alcance="nacional",
            institucion_propietaria_id=duena.id, origen="manual",
        )  # fmt: skip
        s.add(caso)
        await s.flush()
        s.add(CasoDocumento(caso_id=caso.id, documento_id=doc, origen="manual"))
        await s.commit()
        p = await carga_manual(s, doc, user.id, "pliego", None, completar=_llm())
        await s.execute(delete(CasoDocumento).where(CasoDocumento.documento_id == doc))
        await s.commit()
    assert p.estado == EstadoPropuesta.requiere_revision
    assert "documento_con_caso" in p.contenido["revision"]


async def _caso_con_pliego(s, duena, texto, estado="recibido"):
    doc = await _doc(s)
    (await s.get(Documento, doc)).texto_extraido = texto
    caso = Caso(
        id=uuid.uuid4(), codigo=codigo_caso(), tipo_origen="pliego", titulo="Pliego manual",
        estado=estado, alcance="nacional", institucion_propietaria_id=duena.id, origen="manual",
    )  # fmt: skip
    s.add(caso)
    await s.flush()
    s.add(CasoDocumento(caso_id=caso.id, documento_id=doc, origen="manual"))
    await s.commit()
    return caso.id


async def test_a_response_citing_one_case_pliego_joins_that_case(make_user, duena, monkeypatch):
    user = await make_user(Rol.analista)
    resp = {**DET, "tipo": "respuesta", "puntos": []}

    async def texto(session, doc):
        return TextoExtraido("Ref.: ASTRAN-OR-CAP/0041/2026. Respuesta.", "ocr", 1, False)

    monkeypatch.setattr(mod, "texto_de", texto)
    async with SessionLocal() as s:
        caso_id = await _caso_con_pliego(s, duena, "CITE: ASTRAN-OR-CAP/0041/2026 pliego")
        doc = await _doc(s)
        p = await carga_manual(s, doc, user.id, "pliego", None, completar=_llm(resp))
        assert p.objeto_id == caso_id and p.objeto_tipo == "pliego_caso"
        assert "respuesta_sin_caso" not in p.contenido["revision"]
        assert await s.scalar(
            select(CasoDocumento.caso_id).where(CasoDocumento.documento_id == doc)
        ) == caso_id
        await s.execute(delete(CasoDocumento).where(CasoDocumento.caso_id == caso_id))
        await s.commit()


async def test_a_response_citing_no_known_cite_stays_parked(make_user, duena, monkeypatch):
    user = await make_user(Rol.analista)
    resp = {**DET, "tipo": "respuesta", "puntos": []}

    async def texto(session, doc):
        return TextoExtraido("Ref.: OTRA/0099/2026. Respuesta.", "ocr", 1, False)

    monkeypatch.setattr(mod, "texto_de", texto)
    async with SessionLocal() as s:
        caso_id = await _caso_con_pliego(s, duena, "CITE: ASTRAN-OR-CAP/0041/2026 pliego")
        p = await carga_manual(s, await _doc(s), user.id, "pliego", None, completar=_llm(resp))
        await s.execute(delete(CasoDocumento).where(CasoDocumento.caso_id == caso_id))
        await s.commit()
    assert "respuesta_sin_caso" in p.contenido["revision"]


async def test_scan_text_is_cut_before_the_prompt(make_user, monkeypatch):
    async def largo(session, doc):
        return TextoExtraido("a" * 50_000, "ocr", 1, False)

    monkeypatch.setattr(mod, "texto_de", largo)
    user = await make_user(Rol.analista)
    textos = []
    async with SessionLocal() as s:
        await carga_manual(s, await _doc(s), user.id, "pliego", None, completar=_llm(textos=textos))
    assert 20_000 <= len(textos[0]) < 20_600


def test_task_retries_transient_errors():
    t = tasks.carga_manual
    assert OSError in t.autoretry_for


async def test_retries_exhausted_still_creates_proposal(make_user, monkeypatch):
    t = tasks.carga_manual
    assert t.retry_backoff == 60 and t.retry_backoff_max == 900 and t.retry_jitter
    assert t.max_retries == 6
    user = await make_user(Rol.analista)
    async with SessionLocal() as s:
        doc = await _doc(s)
    args = (str(doc), str(user.id), "pliego", None)
    llamadas = []  # on_failure only forwards the error type to the same coroutine
    with monkeypatch.context() as m:
        m.setattr(tasks, "_carga_manual", lambda *a: llamadas.append(a) or a)
        m.setattr(tasks.asyncio, "run", lambda x: x)
        t.on_failure(ConnectionError("caído"), "tid", args, {}, None)
    assert llamadas[0][-1] == "ConnectionError"
    await tasks._carga_manual(doc, user.id, "pliego", None, "ConnectionError")
    async with SessionLocal() as s:
        p = await s.scalar(
            select(Propuesta).where(Propuesta.contenido["documento_id"].astext == str(doc))
        )
    assert p.estado == EstadoPropuesta.requiere_revision
    assert "escaneo_error" in p.contenido["revision"]
    assert p.contenido["error"] == "ConnectionError"


async def _en_analisis(client):
    r = await client.get("/api/documentos/en-analisis")
    assert r.status_code == 200, r.text
    return {i["documento_id"]: i for i in r.json()["items"]}


async def test_upload_shows_as_analyzing_then_ready(client, make_user, duena):
    user = await make_user(Rol.analista)
    await login(client, user.email)
    r = await _subir(client, _png(), nombre="pliego_wila_qala.png")
    doc_id = r.json()["documento_id"]
    fila = (await _en_analisis(client))[doc_id]
    assert fila["estado"] == "analizando" and fila["nombre"] == "pliego_wila_qala.png"
    assert fila["tipo"] == "pliego" and fila["propuesta_id"] is None and fila["subido_at"]
    async with SessionLocal() as s:
        p = await carga_manual(s, uuid.UUID(doc_id), user.id, "pliego", None, completar=_llm())
    fila = (await _en_analisis(client))[doc_id]
    assert fila["estado"] == "espera" and fila["propuesta_id"] == str(p.id)
    async with SessionLocal() as s:  # once reviewed it leaves the strip
        q = await s.get(Propuesta, p.id)
        q.estado = EstadoPropuesta.rechazada
        await s.commit()
    assert doc_id not in await _en_analisis(client)


async def test_a_deleted_document_leaves_the_strip(client, make_user, duena):
    user = await make_user(Rol.analista)
    await login(client, user.email)
    doc_id = (await _subir(client, _png())).json()["documento_id"]
    async with SessionLocal() as s:
        await s.execute(delete(Documento).where(Documento.id == uuid.UUID(doc_id)))
        await s.commit()
    assert doc_id not in await _en_analisis(client)


async def test_analysis_strip_is_scoped_by_institution(client, make_user, duena):
    from app.models import Entidad  # noqa: PLC0415
    from app.models.base import Alcance, Origen  # noqa: PLC0415

    user = await make_user(Rol.analista)
    await login(client, user.email)
    doc_id = (await _subir(client, _png())).json()["documento_id"]
    async with SessionLocal() as s:
        otra = Entidad(nombre=f"Otra {uuid.uuid4().hex[:6]}", nivel=Alcance.nacional,
                       origen=Origen.manual)  # fmt: skip
        s.add(otra)
        await s.commit()
    ajeno = await make_user(Rol.analista, institucion_id=otra.id)
    await login(client, ajeno.email)
    assert doc_id not in await _en_analisis(client)
    enlace = await make_user(Rol.entidad, entidad_id=duena.id)
    await login(client, enlace.email)
    assert (await client.get("/api/documentos/en-analisis")).status_code == 404


async def _aprobar(client, make_user, det, tipo="pliego"):
    user = await make_user(Rol.analista)
    async with SessionLocal() as s:
        doc = await _doc(s)
        creado = (await s.get(Documento, doc)).created_at
        p = await carga_manual(s, doc, user.id, tipo, None, completar=_llm(det))
    await login(client, user.email)
    r = await client.post(f"/api/propuestas/{p.id}/aprobar")
    assert r.status_code == 200, r.text
    async with SessionLocal() as s:
        return await s.scalar(select(Caso).where(Caso.titulo == "Pliego manual")), creado


async def test_document_date_is_the_case_start(client, make_user, duena):
    caso, _ = await _aprobar(client, make_user, {**DET, "fecha_documento": "2026-10-27"})
    assert str(caso.fecha_inicio) == "2026-10-27" and caso.codigo.startswith("SIGC-2026-")


async def test_without_a_date_the_upload_date_is_the_case_start(client, make_user, duena):
    from app.core.dates import LA_PAZ

    caso, creado = await _aprobar(client, make_user, DET)
    assert caso.fecha_inicio == creado.astimezone(LA_PAZ).date()


async def test_manual_measures_reach_the_case(client, make_user, duena):
    from app.models import Evento, Seguimiento

    medidas = [
        {"codigo": "bloqueo", "situacion": "anunciada", "cita": "bloquearemos"},
        {"codigo": "amenaza", "situacion": "anunciada", "cita": "ultimátum"},
    ]
    caso, _ = await _aprobar(
        client, make_user, {**DET, "medidas": medidas, "fecha_documento": str(AYER)}
    )
    async with SessionLocal() as s:
        segs = list(await s.scalars(select(Seguimiento).where(Seguimiento.caso_id == caso.id)))
        evs = list(await s.scalars(select(Evento).where(Evento.caso_id == caso.id)))
    assert {x.medida_presion_id for x in segs} == {"bloqueo", "amenaza"}
    assert [(e.tipo_evento_id, e.estado) for e in evs] == [("bloqueo", "anunciado")]


async def test_acta_on_an_existing_case_records_the_measures(client, make_user, duena):
    from app.models import Evento, Seguimiento
    from app.models.caso import TipoOrigen

    user = await make_user(Rol.analista)
    async with SessionLocal() as s:
        caso = Caso(
            codigo=codigo_caso(), tipo_origen=TipoOrigen.pliego, titulo="Caso del acta",
            estado="en_atencion", alcance="municipal", municipio_ine="031002",
            institucion_propietaria_id=duena.id, origen="manual", calidad="validado",
        )  # fmt: skip
        s.add(caso)
        doc = await _doc(s)
        await s.commit()
        cid = caso.id
        det = {
            **DET,
            "tipo": "acta",
            "fecha_documento": str(AYER),
            "medidas": [{"codigo": "bloqueo", "situacion": "en_curso", "cita": "bloqueamos"}],
        }
        p = await carga_manual(s, doc, user.id, "acta", None, completar=_llm(det), caso_id=cid)
        assert p.objeto_tipo == "acta_caso"
    await login(client, user.email)
    r = await client.post(
        f"/api/propuestas/{p.id}/corregir",
        json={"correccion": {"fecha_firma": str(AYER)}, "motivo": "del acta"},
    )
    assert r.status_code == 200, r.text
    async with SessionLocal() as s:
        segs = list(await s.scalars(select(Seguimiento).where(Seguimiento.caso_id == cid)))
        evs = list(await s.scalars(select(Evento).where(Evento.caso_id == cid)))
        estado = await s.scalar(select(Caso.estado).where(Caso.id == cid))
        eventos = select(Evento.id).where(Evento.caso_id == cid)
        await s.execute(delete(Alerta).where(Alerta.objeto_id.in_(eventos)))
        await s.execute(delete(Evento).where(Evento.caso_id == cid))
        await s.execute(delete(Caso).where(Caso.id == cid))
        await s.commit()
    assert [(x.medida_presion_id, x.fecha) for x in segs] == [("bloqueo", AYER)]
    assert [(e.tipo_evento_id, e.estado) for e in evs] == [("bloqueo", "activo")]
    assert estado == "acuerdo"  # the signed acta ends what the blockade raised


async def test_unusable_document_dates_fall_back_to_the_upload_date(client, make_user, duena):
    from app.core.dates import LA_PAZ

    futura = str(hoy_la_paz() + timedelta(days=2))
    caso, creado = await _aprobar(client, make_user, {**DET, "fecha_documento": futura})
    assert caso.fecha_inicio == creado.astimezone(LA_PAZ).date()


async def test_acuerdo_without_document_date_keeps_fecha_firma_empty(client, make_user, duena):
    from app.models import Acuerdo

    caso, creado = await _aprobar(client, make_user, {**DET, "tipo": "acta"}, tipo="acta")
    async with SessionLocal() as s:
        acuerdo = await s.scalar(select(Acuerdo).where(Acuerdo.caso_id == caso.id))
    assert acuerdo.fecha_firma is None and caso.fecha_inicio is not None


async def test_new_organization_becomes_the_demanding_actor_with_its_contact(
    client, make_user, duena
):
    from app.models import CasoActor, Contacto, Organizacion
    from app.models.caso import RolActor

    nombre = f"Central Agraria {uuid.uuid4().hex[:6]}"
    rep = {"nombre": "Fermín Quispe Mamani", "cargo": "Secretario Ejecutivo"}
    det = {**DET, "organizacion": nombre, "representante": rep}
    caso, _ = await _aprobar(client, make_user, det)
    async with SessionLocal() as s:
        org = await s.scalar(select(Organizacion).where(Organizacion.nombre_normalizado == nombre))
        actores = list(await s.scalars(select(CasoActor).where(CasoActor.caso_id == caso.id)))
        contacto = await s.scalar(select(Contacto).where(Contacto.caso_id == caso.id))
    assert org is not None
    assert [(a.organizacion_id, a.rol) for a in actores] == [(org.id, RolActor.demandante)]
    assert contacto.nombre == rep["nombre"] and contacto.organizacion_id == org.id
    r = await client.get(f"/api/casos/{caso.id}")
    assert r.json()["actores"][0]["organizacion_id"] == str(org.id)
    assert r.json()["contactos"][0]["organizacion_id"] == str(org.id)


async def test_approving_a_new_case_answers_with_its_case_id(client, make_user, duena):
    user = await make_user(Rol.analista)
    async with SessionLocal() as s:
        p = await carga_manual(s, await _doc(s), user.id, "pliego", None, completar=_llm(DET))
    await login(client, user.email)
    r = await client.post(f"/api/propuestas/{p.id}/aprobar")
    async with SessionLocal() as s:
        caso = await s.scalar(select(Caso).where(Caso.titulo == "Pliego manual"))
    assert r.json()["caso_id"] == str(caso.id)


# --- a response document (detector tipo "respuesta") joins its case as a follow-up ---

SIN_CASO = "Este documento responde a un caso existente: elija el caso al cargarlo."


def _respuesta(organizacion="CENTRAL X", **extra):
    return {
        "tipo": "respuesta", "confianza": 0.9, "titulo": "Informe DGR 241/2026",
        "justificacion": "Informe técnico de la DGR que responde al punto 1 del pliego.",
        "organizacion": organizacion, "departamento": None, "municipio": None, "puntos": [],
        **extra,
    }  # fmt: skip


@pytest.fixture
async def caso_abierto(duena):
    """An active case with 4 points and its demanding organization; removed afterwards."""
    from app.models import Demanda
    from tests.test_asignacion import _caso
    from tests.test_parecidos import _org

    caso, _, _ = await _caso(duena, estado="en_atencion")
    nombre, _ = await _org(caso.id)
    async with SessionLocal() as s:
        for n in (2, 3, 4):
            s.add(Demanda(caso_id=caso.id, numero=n, texto=f"Punto {n}", origen="manual"))
        await s.commit()
    yield caso, nombre
    async with SessionLocal() as s:
        await s.execute(delete(Propuesta).where(Propuesta.objeto_id == caso.id))
        await s.execute(delete(Caso).where(Caso.id == caso.id))
        await s.commit()


@pytest.fixture
def cola_evaluador(monkeypatch):
    from app.agents.evaluador import tasks as evaluador_tasks

    encolados = []
    monkeypatch.setattr(evaluador_tasks.evaluar_seguimiento, "delay", encolados.append)
    return encolados


async def _seguimientos(caso_id):
    from app.models import Seguimiento

    async with SessionLocal() as s:
        return list(await s.scalars(select(Seguimiento).where(Seguimiento.caso_id == caso_id)))


async def _demandas(caso_id):
    from app.models import Demanda

    async with SessionLocal() as s:
        return list(await s.scalars(select(Demanda.numero).where(Demanda.caso_id == caso_id)))


async def test_a_response_joins_its_case_as_a_follow_up(
    client, make_user, caso_abierto, cola_evaluador
):
    caso, nombre = caso_abierto
    user = await make_user(Rol.analista)
    async with SessionLocal() as s:
        doc = await _doc(s)
        det = _respuesta(nombre, fecha_documento=str(AYER))
        p = await carga_manual(s, doc, user.id, "pliego", None, completar=_llm(det))
    assert p.objeto_tipo == "reactivacion_caso" and p.objeto_id == caso.id
    await login(client, user.email)
    r = await client.post(f"/api/propuestas/{p.id}/aprobar")
    assert r.status_code == 200, r.text
    assert sorted(await _demandas(caso.id)) == [1, 2, 3, 4]  # no new point
    async with SessionLocal() as s:
        link = await s.scalar(
            select(CasoDocumento).where(
                CasoDocumento.caso_id == caso.id, CasoDocumento.documento_id == doc
            )
        )
    assert link is not None
    (seg,) = await _seguimientos(caso.id)
    assert seg.documento_id == doc and seg.fecha == AYER and seg.origen.value == "manual"
    assert seg.situacion.startswith("Respuesta recibida: Informe técnico de la DGR")
    assert seg.fuente_tipo == "unidad" and not seg.reactiva
    assert cola_evaluador == [str(seg.id)]  # queued after the commit


async def test_a_response_without_a_date_is_dated_today(
    client, make_user, caso_abierto, cola_evaluador
):
    caso, nombre = caso_abierto
    user = await make_user(Rol.analista)
    async with SessionLocal() as s:
        p = await carga_manual(
            s, await _doc(s), user.id, "pliego", None, completar=_llm(_respuesta(nombre))
        )
    await login(client, user.email)
    assert (await client.post(f"/api/propuestas/{p.id}/aprobar")).status_code == 200
    (seg,) = await _seguimientos(caso.id)
    assert seg.fecha == hoy_la_paz()


async def test_a_response_cannot_become_a_new_case(client, make_user, caso_abierto):
    caso, nombre = caso_abierto
    user = await make_user(Rol.analista)
    async with SessionLocal() as s:
        p = await carga_manual(
            s, await _doc(s), user.id, "pliego", None, completar=_llm(_respuesta(nombre))
        )
    await login(client, user.email)
    r = await client.post(
        f"/api/propuestas/{p.id}/corregir",
        json={"correccion": {"crear_nuevo": True}, "motivo": "Es otro"},
    )
    assert r.status_code == 422 and r.json()["detail"] == SIN_CASO
    assert await _seguimientos(caso.id) == []


async def test_a_response_without_a_case_is_parked_and_cannot_be_approved(client, make_user, duena):
    user = await make_user(Rol.analista)
    det = _respuesta(f"Nadie {uuid.uuid4().hex[:6]}")
    async with SessionLocal() as s:
        p = await carga_manual(s, await _doc(s), user.id, "pliego", None, completar=_llm(det))
    assert p.objeto_tipo == "caso_codice" and p.estado == EstadoPropuesta.requiere_revision
    assert "respuesta_sin_caso" in p.contenido["revision"]
    assert p.justificacion.startswith(SIN_CASO)
    await login(client, user.email)
    r = await client.post(f"/api/propuestas/{p.id}/aprobar")
    assert r.status_code == 422 and r.json()["detail"] == SIN_CASO


async def test_a_response_uploaded_onto_a_case_is_a_follow_up(
    client, make_user, caso_abierto, cola_evaluador
):
    caso, _ = caso_abierto
    user = await make_user(Rol.analista)
    async with SessionLocal() as s:
        doc = await _doc(s)
        s.add(CasoDocumento(caso_id=caso.id, documento_id=doc, origen="manual"))  # as the upload
        await s.commit()
        p = await carga_manual(
            s, doc, user.id, "pliego", None, completar=_llm(_respuesta()), caso_id=caso.id
        )
    assert p.objeto_tipo == "pliego_caso" and p.contenido["tipo"] == "respuesta"
    assert "sin_puntos" not in p.contenido["revision"]
    await login(client, user.email)
    r = await client.post(f"/api/propuestas/{p.id}/aprobar")
    assert r.status_code == 200, r.text
    assert sorted(await _demandas(caso.id)) == [1, 2, 3, 4]
    (seg,) = await _seguimientos(caso.id)
    assert seg.documento_id == doc and cola_evaluador == [str(seg.id)]


# --- final review: the analyst overrules the type (I1), a response never reactivates (I3) ---

PUNTOS = [{"texto": "Construir represa", "plazo": None}]


async def _vigilancia(caso_id):
    async with SessionLocal() as s:
        (await s.get(Caso, caso_id)).estado = "vigilancia"
        await s.commit()


async def _estado(caso_id):
    async with SessionLocal() as s:
        return await s.scalar(select(Caso.estado).where(Caso.id == caso_id))


async def _corregir(client, pid, correccion):
    return await client.post(
        f"/api/propuestas/{pid}/corregir", json={"correccion": correccion, "motivo": "Es pliego"}
    )


async def test_a_response_corrected_to_pliego_creates_its_demands(
    client, make_user, caso_abierto, cola_evaluador
):
    caso, nombre = caso_abierto
    user = await make_user(Rol.analista)
    async with SessionLocal() as s:
        det = _respuesta(nombre, puntos=PUNTOS)
        p = await carga_manual(s, await _doc(s), user.id, "pliego", None, completar=_llm(det))
    assert p.objeto_tipo == "reactivacion_caso"
    await login(client, user.email)
    r = await _corregir(client, p.id, {"tipo": "pliego"})
    assert r.status_code == 200, r.text
    assert sorted(await _demandas(caso.id)) == [1, 2, 3, 4, 5]
    assert await _seguimientos(caso.id) == [] and cola_evaluador == []


async def test_a_response_uploaded_onto_a_case_corrected_to_pliego_creates_its_demands(
    client, make_user, caso_abierto, cola_evaluador
):
    caso, _ = caso_abierto
    user = await make_user(Rol.analista)
    async with SessionLocal() as s:
        doc = await _doc(s)
        s.add(CasoDocumento(caso_id=caso.id, documento_id=doc, origen="manual"))
        await s.commit()
        det = _respuesta(puntos=PUNTOS)
        p = await carga_manual(
            s, doc, user.id, "pliego", None, completar=_llm(det), caso_id=caso.id
        )
    assert p.objeto_tipo == "pliego_caso"
    await login(client, user.email)
    r = await _corregir(client, p.id, {"tipo": "pliego"})
    assert r.status_code == 200, r.text
    assert sorted(await _demandas(caso.id)) == [1, 2, 3, 4, 5]


async def test_a_parked_response_corrected_to_pliego_becomes_a_case(client, make_user, duena):
    user = await make_user(Rol.analista)
    det = _respuesta(f"Nadie {uuid.uuid4().hex[:6]}", puntos=PUNTOS)
    async with SessionLocal() as s:
        p = await carga_manual(s, await _doc(s), user.id, "pliego", None, completar=_llm(det))
    assert p.objeto_tipo == "caso_codice"
    await login(client, user.email)
    r = await _corregir(client, p.id, {"tipo_origen": "pliego", "titulo": "Pliego manual"})
    assert r.status_code == 200, r.text
    assert sorted(await _demandas(uuid.UUID(r.json()["caso_id"]))) == [1]


async def test_a_response_on_a_case_in_vigilancia_ignores_incumplidos(
    client, make_user, caso_abierto, cola_evaluador
):
    caso, nombre = caso_abierto
    await _vigilancia(caso.id)
    user = await make_user(Rol.analista)
    async with SessionLocal() as s:
        p = await carga_manual(
            s, await _doc(s), user.id, "pliego", None, completar=_llm(_respuesta(nombre))
        )
        demanda = await s.scalar(select(Demanda.id).where(Demanda.caso_id == caso.id).limit(1))
    assert p.objeto_tipo == "reactivacion_caso"
    await login(client, user.email)
    inc = {"tipo": "demanda", "id": str(demanda), "motivo": "no_ejecutado"}
    r = await _corregir(client, p.id, {"incumplidos": [inc]})
    assert r.status_code == 200, r.text
    assert await _estado(caso.id) == "vigilancia"  # a response never reactivates
    assert len(await _seguimientos(caso.id)) == 1


async def test_a_response_uploaded_onto_a_case_in_vigilancia_does_not_reactivate(
    client, make_user, caso_abierto, cola_evaluador
):
    caso, _ = caso_abierto
    await _vigilancia(caso.id)
    user = await make_user(Rol.analista)
    async with SessionLocal() as s:
        doc = await _doc(s)
        s.add(CasoDocumento(caso_id=caso.id, documento_id=doc, origen="manual"))
        await s.commit()
        p = await carga_manual(
            s, doc, user.id, "pliego", None, completar=_llm(_respuesta()), caso_id=caso.id
        )
    await login(client, user.email)
    assert (await client.post(f"/api/propuestas/{p.id}/aprobar")).status_code == 200
    assert await _estado(caso.id) == "vigilancia"
    assert len(await _seguimientos(caso.id)) == 1


async def test_a_pliego_with_only_repeated_points_does_not_reactivate(
    client, make_user, caso_abierto
):
    caso, nombre = caso_abierto
    riego = "Construcción del sistema de riego por aspersión Wila Qala – Chojñapata"
    async with SessionLocal() as s:
        (await s.get(Caso, caso.id)).estado = "vigilancia"
        d = await s.scalar(select(Demanda).where(Demanda.caso_id == caso.id, Demanda.numero == 1))
        d.texto = riego
        await s.commit()
    user = await make_user(Rol.analista)
    det = DET | {"organizacion": nombre, "puntos": [{"texto": riego, "plazo": None}]}
    async with SessionLocal() as s:
        p = await carga_manual(s, await _doc(s), user.id, "pliego", None, completar=_llm(det))
    assert p.objeto_tipo == "reactivacion_caso"
    await login(client, user.email)
    r = await client.post(f"/api/propuestas/{p.id}/aprobar")
    assert r.status_code == 422 and r.json()["detail"] == "Marque al menos un ítem no cumplido."
    assert await _estado(caso.id) == "vigilancia"


async def test_manual_upload_source_follows_code(client, make_user, duena):
    user = await make_user(Rol.analista)
    await login(client, user.email)
    for nur, esperado in [
        ("E-MDPMAyA/261109-0001", "codice_v2:E-MDPMAyA/261109-0001"),
        ("M55/2026", "codice2:M55/2026"),
    ]:
        async with SessionLocal() as s:
            doc = await _doc(s)
            p = Propuesta(
                agente="detector", version_prompt=VERSIONES_VIGENTES[0], objeto_tipo="caso_codice",
                justificacion="x", estado=EstadoPropuesta.pendiente,
                contenido={
                    "fuente": "manual", "nur": nur, "fecha": "2026-03-01", "referencia": "P",
                    "revision": [], "documento_id": str(doc),
                    "escaneo": {"documento_ids": [str(doc)]},
                    "deteccion": {"tipo": "pliego", "titulo": "Pliego manual", "puntos": []},
                },
            )  # fmt: skip
            s.add(p)
            await s.commit()
            pid = p.id
        assert (await client.post(f"/api/propuestas/{pid}/aprobar")).status_code == 200
        async with SessionLocal() as s:
            caso = await s.scalar(select(Caso).where(Caso.codice_expediente == esperado))
            assert caso is not None
            await s.execute(delete(CasoDocumento).where(CasoDocumento.caso_id == caso.id))
            await s.execute(delete(Caso).where(Caso.id == caso.id))
            await s.execute(delete(Documento).where(Documento.id == doc))
            await s.commit()


async def test_a_discarded_upload_shows_why_in_the_strip(client, make_user, duena):
    user = await make_user(Rol.analista)
    await login(client, user.email)
    doc_id = (await _subir(client, _png(), nombre="achocalla.docx")).json()["documento_id"]
    det = DET | {"tipo": "otro", "justificacion": "Pedido institucional del GAM."}
    async with SessionLocal() as s:
        await carga_manual(s, uuid.UUID(doc_id), user.id, "pliego", None, completar=_llm(det=det))
    fila = (await _en_analisis(client))[doc_id]
    assert fila["estado"] == "descartado" and fila["motivo"] == "Pedido institucional del GAM."


async def test_a_response_uploaded_on_the_case_is_read_against_its_points(
    client, make_user, caso_abierto, cola_evaluador, limpio
):
    # Drill 05/11: a reply uploaded from the case's Documents panel was only linked; nobody read it.
    caso, _ = caso_abierto
    user = await make_user(Rol.analista)
    await login(client, user.email)
    r = await _subir(client, _png(), tipo="respuesta", caso_id=str(caso.id))
    assert r.status_code == 202, r.text
    doc = uuid.UUID(r.json()["documento_id"])
    assert limpio == []  # no detector proposal: the case is known
    (seg,) = await _seguimientos(caso.id)
    assert seg.documento_id == doc and seg.fecha == hoy_la_paz()
    assert seg.situacion == "Respuesta recibida." and seg.fuente_tipo == "unidad"
    assert cola_evaluador == [str(seg.id)]
    async with SessionLocal() as s:
        links = list(await s.scalars(select(CasoDocumento).where(CasoDocumento.caso_id == caso.id)))
    assert [x.documento_id for x in links] == [doc]


async def test_evidence_uploaded_on_the_case_is_only_linked(
    client, make_user, caso_abierto, cola_evaluador
):
    caso, _ = caso_abierto
    await login(client, (await make_user(Rol.analista)).email)
    r = await _subir(client, _png(), tipo="evidencia", caso_id=str(caso.id))
    assert r.status_code == 202, r.text
    assert await _seguimientos(caso.id) == [] and cola_evaluador == []


async def test_manual_point_upload_applies_to_case(
    monkeypatch, make_user, caso_abierto, cola_evaluador
):
    monkeypatch.setattr(aprobacion_automatica, "intentar", INTENTAR)  # on by default
    from app.agents.reiteracion import agent as reiteracion

    async def nada_repetido(sistema, usuario, esquema, *, contexto=None):
        datos = {"puntos": [None] * contexto["n"], "justificacion": "Todo es nuevo."}
        return llm.Resultado(esquema.model_validate(datos, context=contexto), 1, 10)

    caso, _ = caso_abierto
    user = await make_user(Rol.analista)
    async with SessionLocal() as s:
        doc = await _doc(s)
        s.add(CasoDocumento(caso_id=caso.id, documento_id=doc, origen="manual"))
        await s.commit()
        det = DET | {"puntos": PUNTOS}
        p = await carga_manual(
            s, doc, user.id, "pliego", None, completar=_llm(det), caso_id=caso.id
        )
        # E20 first: the points it repeats must not become new demands
        assert p.objeto_tipo == "pliego_caso" and p.estado == EstadoPropuesta.pendiente
        await reiteracion.marcar(s, p.id, completar=nada_repetido)
        p = await s.get(Propuesta, p.id, populate_existing=True)
    assert p.estado == EstadoPropuesta.aprobada and p.aprobada_por_sistema
    assert sorted(await _demandas(caso.id)) == [1, 2, 3, 4, 5]


async def test_manual_new_case_applies_as_system(monkeypatch, make_user, duena):
    monkeypatch.setattr(aprobacion_automatica, "intentar", INTENTAR)  # on by default
    user = await make_user(Rol.analista)
    det = DET | {"organizacion": f"CENTRAL {uuid.uuid4().hex[:6]}"}
    async with SessionLocal() as s:
        doc = await _doc(s)
        p = await carga_manual(s, doc, user.id, "pliego", None, completar=_llm(det))
        caso_id = await s.scalar(
            select(CasoDocumento.caso_id).where(CasoDocumento.documento_id == doc)
        )
    assert p.objeto_tipo == "caso_codice"
    assert p.estado == EstadoPropuesta.aprobada and p.aprobada_por_sistema
    assert caso_id is not None and sorted(await _demandas(caso_id)) == [1]


async def test_empty_and_damaged_files_are_told_apart_from_unsupported(client, make_user, duena):
    await login(client, (await make_user(Rol.analista)).email)
    r = await _subir(client, b"", nombre="a.pdf")
    assert r.status_code == 422 and r.json()["detail"] == "El archivo está vacío."
    casos = (("a.pdf", "PDF"), ("a.JPEG", "JPG"), ("a.tif", "TIFF"), ("a.docx", "DOCX"))
    for nombre, formato in casos:
        r = await _subir(client, b"no es nada" * 20, nombre=nombre)
        assert r.status_code == 415, nombre
        assert r.json()["detail"] == f"El archivo no es un {formato} válido o está dañado."


async def _prop(doc_id, **kw):
    async with SessionLocal() as s:
        p = Propuesta(
            agente="detector", objeto_tipo=kw.pop("objeto_tipo", "caso_codice"),
            contenido=kw.pop("contenido", {"documento_id": doc_id}), **kw,
        )  # fmt: skip
        s.add(p)
        await s.commit()
        return p.id


async def _caso(s, duena, titulo="Caso visto"):
    caso = Caso(
        codigo=codigo_caso(), tipo_origen="pliego", titulo=titulo, estado="recibido",
        alcance="nacional", institucion_propietaria_id=duena.id, origen="manual",
    )  # fmt: skip
    s.add(caso)
    await s.flush()
    return caso


async def _subida(client, make_user):
    user = await make_user(Rol.analista)
    await login(client, user.email)
    return (await _subir(client, _png())).json()["documento_id"]


async def test_strip_applied_new_case(client, make_user, duena):
    doc_id = await _subida(client, make_user)
    async with SessionLocal() as s:
        caso = await _caso(s, duena)
        s.add(CasoDocumento(caso_id=caso.id, documento_id=uuid.UUID(doc_id), origen="manual"))
        await s.commit()
    await _prop(doc_id, estado=EstadoPropuesta.aprobada, aprobada_por_sistema=True)
    f = (await _en_analisis(client))[doc_id]
    assert f["estado"] == "aplicado" and f["unido"] is False
    assert f["caso"] == {"id": str(caso.id), "codigo": caso.codigo, "titulo": "Caso visto"}


async def test_strip_applied_joined_to_existing_case(client, make_user, duena):
    doc_id = await _subida(client, make_user)
    async with SessionLocal() as s:
        caso = await _caso(s, duena)
        await s.commit()
    await _prop(doc_id, objeto_tipo="reactivacion_caso", objeto_id=caso.id,
                estado=EstadoPropuesta.aprobada, aprobada_por_sistema=True)  # fmt: skip
    f = (await _en_analisis(client))[doc_id]
    assert f["estado"] == "aplicado" and f["unido"] is True and f["caso"]["id"] == str(caso.id)
    async with SessionLocal() as s:  # a deleted case: no link, still "aplicado"
        await s.execute(delete(Caso).where(Caso.id == caso.id))
        await s.commit()
    assert (await _en_analisis(client))[doc_id]["caso"] is None


async def test_strip_waiting_says_why(client, make_user, duena):
    doc_id = await _subida(client, make_user)
    pid = await _prop(doc_id, estado=EstadoPropuesta.pendiente)
    f = (await _en_analisis(client))[doc_id]
    async with SessionLocal() as s:
        esperado = await aprobacion_automatica.por_que_espera(s, await s.get(Propuesta, pid))
    assert f["estado"] == "espera" and f["motivo_espera"] == (esperado and esperado["codigo"])
    assert f["propuesta_id"] == str(pid)


async def test_strip_unreadable(client, make_user, duena):
    doc_id = await _subida(client, make_user)
    await _prop(doc_id, estado=EstadoPropuesta.requiere_revision,
                contenido={"documento_id": doc_id, "revision": ["escaneo_vacio"]})  # fmt: skip
    assert (await _en_analisis(client))[doc_id]["estado"] == "ilegible"


async def test_strip_failed_when_nothing_arrives(client, make_user, duena):
    from app.models import Auditoria  # noqa: PLC0415

    doc_id = await _subida(client, make_user)
    assert (await _en_analisis(client))[doc_id]["estado"] == "analizando"
    async with SessionLocal() as s:
        a = await s.scalar(
            select(Auditoria).where(Auditoria.despues["documento_id"].astext == doc_id)
        )
        a.fecha = a.fecha - timedelta(minutes=11)
        await s.commit()
    assert (await _en_analisis(client))[doc_id]["estado"] == "fallido"


async def test_strip_applied_case_of_another_institution_is_hidden(client, make_user, duena):
    from app.models import Entidad  # noqa: PLC0415
    from app.models.base import Alcance, Origen  # noqa: PLC0415

    doc_id = await _subida(client, make_user)
    async with SessionLocal() as s:
        otra = Entidad(nombre=f"Otra {uuid.uuid4().hex[:6]}", nivel=Alcance.nacional,
                       origen=Origen.manual)  # fmt: skip
        s.add(otra)
        await s.flush()
        caso = await _caso(s, otra)
        await s.commit()
    await _prop(doc_id, objeto_tipo="reactivacion_caso", objeto_id=caso.id,
                estado=EstadoPropuesta.aprobada, aprobada_por_sistema=True)  # fmt: skip
    f = (await _en_analisis(client))[doc_id]
    assert f["estado"] == "aplicado" and f["caso"] is None


async def test_strip_applied_window_counts_from_decision(client, make_user, duena):
    from app.core.dates import ahora  # noqa: PLC0415

    doc_id = await _subida(client, make_user)
    viejo = ahora() - timedelta(minutes=30)
    pid = await _prop(doc_id, estado=EstadoPropuesta.aprobada, aprobada_por_sistema=True,
                      revisado_at=ahora())  # fmt: skip
    async with SessionLocal() as s:
        (await s.get(Propuesta, pid)).created_at = viejo
        await s.commit()
    assert (await _en_analisis(client))[doc_id]["estado"] == "aplicado"
