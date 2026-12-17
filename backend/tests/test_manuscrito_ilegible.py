"""B1-03 and B1-25: a handwritten scan neither the OCR nor the model could read waits for a person
(Álvaro 05/11/2026: never decided on its own), on the upload and on the CÓDICE path, and the
model fallback is asked again on a later read when the provider was down."""

import hashlib
import io
import types
import uuid

import pytest
from PIL import Image, UnidentifiedImageError
from sqlalchemy import delete, or_, select, text, update

from app.agents import llm
from app.agents.detector import enriquecer
from app.agents.detector import manual as carga
from app.agents.detector.manual import carga_manual
from app.core.config import settings
from app.core.db import SessionLocal
from app.models import (
    Alerta,
    Caso,
    CasoDocumento,
    Documento,
    Evento,
    Propuesta,
    StagingCodiceDocumento,
)
from app.models.base import Rol
from app.models.propuesta import EstadoPropuesta
from app.services import almacen, aprobacion_automatica
from app.services.propuestas import REVISABLES
from app.services.texto_documento import ExtraccionFallida, TextoExtraido
from tests.test_carga_manual import (
    DET,
    _doc,
    duena,  # noqa: F401 (fixture)
)
from tests.test_carga_manual import _llm as _deteccion
from tests.test_enriquecer import Codice, Lector, _get
from tests.test_enriquecer import _llm as _puntos
from tests.test_rebuscar import _codice_que, _subir
from tests.test_rebuscar import _documento as _subida
from tests.test_transcriptor import _documento, _ocr_malo

INTENTAR = aprobacion_automatica.intentar  # the real one: applying is what is under test
RUIDO = TextoExtraido("co“unilad Aisa ev Pr mt.", "ocr", 1, confianza_ocr=39.2)


async def _ilegible(session, doc):
    doc.texto_extraido = RUIDO.texto  # like the real texto_de
    return RUIDO


class _Lector(Lector):
    """This test's own scan bytes: a document other suites keep is never touched."""

    def __init__(self, contenido):
        super().__init__()
        self.contenido = contenido

    def leer(self, sub, nombre):
        return self.contenido


async def _borrar(mio):
    """Only this test's rows (shared rows other suites keep may be referenced, e.g. respuesta)."""
    async with SessionLocal() as s:
        sha = hashlib.sha256(mio.escaneo).hexdigest()
        docs = [*mio.docs, *await s.scalars(select(Documento.id).where(Documento.sha256 == sha))]
        pids = list(
            await s.scalars(
                select(Propuesta.id).where(
                    or_(
                        Propuesta.id.in_(mio.pids),
                        Propuesta.contenido["documento_id"].astext.in_([str(d) for d in docs]),
                    )
                )
            )
        )
        casos = select(CasoDocumento.caso_id).where(CasoDocumento.documento_id.in_(docs))
        eventos = select(Evento.id).where(Evento.caso_id.in_(casos))
        await s.execute(delete(Alerta).where(Alerta.objeto_id.in_(eventos)))
        await s.execute(delete(Alerta).where(Alerta.objeto_id.in_(pids)))
        await s.execute(delete(Evento).where(Evento.caso_id.in_(casos)))
        await s.execute(delete(Caso).where(Caso.id.in_(casos)))
        await s.execute(delete(Propuesta).where(Propuesta.id.in_(pids)))
        await s.execute(
            delete(StagingCodiceDocumento).where(StagingCodiceDocumento.id.in_(mio.filas))
        )
        await s.execute(delete(Documento).where(Documento.id.in_(docs)))
        await s.commit()


@pytest.fixture(autouse=True)
async def limpio(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "documentos_dir", str(tmp_path))
    monkeypatch.setattr(aprobacion_automatica, "intentar", INTENTAR)
    monkeypatch.setattr(carga, "_Codice", _codice_que(""))  # never the real CÓDICE in tests

    async def nada(*a, **k):  # the integration alert is not under test
        return None

    monkeypatch.setattr(enriquecer, "registrar_falla", nada)
    monkeypatch.setattr(enriquecer, "registrar_exito", nada)
    b = io.BytesIO()
    Image.new("L", (200, 100), 251).save(b, "PNG")
    mio = types.SimpleNamespace(
        docs=[], pids=[], filas=[], escaneo=b.getvalue() + uuid.uuid4().bytes
    )

    async def candidatas(session, rebuscando=False):  # the run sees this test's proposals only
        filas = await session.execute(
            select(Propuesta.id, StagingCodiceDocumento.payload)
            .join(StagingCodiceDocumento, StagingCodiceDocumento.id == Propuesta.objeto_id)
            .where(Propuesta.id.in_(mio.pids), ~Propuesta.contenido.has_key("escaneo"))
        )
        return [tuple(f) for f in filas]

    monkeypatch.setattr(enriquecer, "_candidatas", candidatas)
    yield mio
    await _borrar(mio)


async def _crear(mio):
    """Like test_enriquecer's, with its own source id and HDR code."""
    n = uuid.uuid4().int % 10**9
    nur = f"T4M-{n}"
    async with SessionLocal() as s:
        fila = StagingCodiceDocumento(
            archivo="codice2", id_fuente=str(n), hash_registro="h" * 64,
            payload={"id": n, "nur": nur, "referencia": "Pliego"},
        )  # fmt: skip
        s.add(fila)
        await s.flush()
        p = Propuesta(
            agente="detector", version_prompt="prompt_v3", objeto_tipo="caso_codice",
            objeto_id=fila.id, justificacion="x", estado=EstadoPropuesta.pendiente,
            contenido={
                "fuente": "codice2", "nur": nur, "fecha": "2026-03-01", "referencia": "Pliego",
                "deteccion": {"tipo": "pliego", "puntos": []}, "revision": [],
            },
        )  # fmt: skip
        s.add(p)
        await s.commit()
    mio.filas.append(fila.id)
    mio.pids.append(p.id)
    return p.id, nur


async def _enriquecer(mio, codice=None):
    async with SessionLocal() as s:
        return await enriquecer.enriquecer(
            s, completar=_puntos(), lector=_Lector(mio.escaneo), codice=codice or Codice()
        )


async def test_an_illegible_upload_waits_for_a_person(monkeypatch, make_user, duena, limpio):  # noqa: F811
    monkeypatch.setattr(carga, "texto_de", _ilegible)
    user = await make_user(Rol.analista)
    det = DET | {"organizacion": f"CENTRAL {uuid.uuid4().hex[:6]}"}  # no other case of it
    async with SessionLocal() as s:
        doc = await _doc(s)
        limpio.docs.append(doc)
        p = await carga_manual(s, doc, user.id, "pliego", None, completar=_deteccion(det))
        ligado = await s.scalar(select(CasoDocumento).where(CasoDocumento.documento_id == doc))
        assert p.estado in REVISABLES and not p.aprobada_por_sistema and ligado is None
        assert await aprobacion_automatica.motivo_espera(s, p) == "manuscrito_ilegible"
    assert "manuscrito_ilegible" in p.contenido["revision"]


async def test_an_illegible_codice_scan_is_marked_and_waits(monkeypatch, duena, limpio):  # noqa: F811
    monkeypatch.setattr(enriquecer, "texto_de", _ilegible)
    pid, _ = await _crear(limpio)
    assert (await _enriquecer(limpio))["enriquecidas"] == 1
    p = await _get(pid)
    assert "manuscrito_ilegible" in p.contenido["revision"]
    assert p.estado in REVISABLES and not p.aprobada_por_sistema
    async with SessionLocal() as s:
        assert await aprobacion_automatica.motivo_espera(s, p) == "manuscrito_ilegible"


async def test_an_illegible_codice_duplicate_keeps_both_marks(monkeypatch, duena, limpio):  # noqa: F811
    # coordinator's ruling 11/11: the duplicate check goes first, so the analyst sees both
    monkeypatch.setattr(enriquecer, "texto_de", _ilegible)
    pid, _ = await _crear(limpio)
    async with SessionLocal() as s:
        marca = text("""'{"revision": ["hdr_con_caso"]}'::jsonb""")
        nuevo = Propuesta.contenido.op("||")(marca)
        await s.execute(update(Propuesta).where(Propuesta.id == pid).values(contenido=nuevo))
        await s.commit()
    assert (await _enriquecer(limpio))["enriquecidas"] == 1
    p = await _get(pid)
    assert {"hdr_con_caso", "manuscrito_ilegible", "posible_duplicado"} <= set(
        p.contenido["revision"]
    )
    assert p.estado == EstadoPropuesta.requiere_revision and not p.aprobada_por_sistema


async def test_an_illegible_upload_for_a_parked_codice_case_is_marked(
    monkeypatch,
    duena,  # noqa: F811
    limpio,
):
    # manual._adjuntar: the upload is the scan a parked CÓDICE proposal waits for
    monkeypatch.setattr(carga, "texto_de", _ilegible)
    pid, nur = await _crear(limpio)
    assert (await _enriquecer(limpio, Codice(0)))["sin_adjunto"] == 1  # parked: falta_documento
    doc = await _subida()
    limpio.docs.append(doc)
    assert (await _subir(doc, nur=nur, completar=_puntos())).id == pid
    p = await _get(pid)
    assert str(doc) in p.contenido["escaneo"]["documento_ids"]
    assert "manuscrito_ilegible" in p.contenido["revision"] and "falta_documento" not in p.contenido
    assert p.estado in REVISABLES and not p.aprobada_por_sistema


async def test_the_model_is_asked_again_after_it_failed(tmp_path, monkeypatch, limpio):
    doc_id = await _documento(tmp_path, monkeypatch)
    limpio.docs.append(doc_id)
    ocr = []
    monkeypatch.setattr(almacen, "extraer_texto", lambda *a: ocr.append(1) or _ocr_malo(*a))

    async def caido(ruta, formato):
        raise RuntimeError("proveedor caído")

    async def bien(ruta, formato):
        return TextoExtraido("Pedimos el canal de riego", "ia_vision", 1)

    monkeypatch.setattr(almacen, "transcribir", caido)
    async with SessionLocal() as s:
        assert (await almacen.texto_de(s, await s.get(Documento, doc_id))).ilegible
        await s.commit()
    monkeypatch.setattr(almacen, "transcribir", bien)
    async with SessionLocal() as s:  # a retry, a re-search or a re-upload reads it again
        r = await almacen.texto_de(s, await s.get(Documento, doc_id))
        await s.commit()
    assert r.metodo == "ia_vision" and r.texto == "Pedimos el canal de riego"
    assert len(ocr) == 1  # the stored OCR is reused, only the model is asked again
    async with SessionLocal() as s:  # read well: stored as final
        d = await s.get(Documento, doc_id)
        assert d.texto_extraido == "Pedimos el canal de riego"
        assert "respaldo_fallido" not in d.extraccion


async def test_a_page_the_model_called_unreadable_is_not_asked_again(tmp_path, monkeypatch, limpio):
    doc_id = await _documento(tmp_path, monkeypatch)
    limpio.docs.append(doc_id)
    monkeypatch.setattr(almacen, "extraer_texto", _ocr_malo)
    llamadas = []

    async def ilegible(ruta, formato):
        llamadas.append(1)
        return None  # the model answered: nothing readable (no point paying for it again)

    monkeypatch.setattr(almacen, "transcribir", ilegible)
    for _ in range(2):
        async with SessionLocal() as s:
            assert (await almacen.texto_de(s, await s.get(Documento, doc_id))).ilegible
            await s.commit()
    assert llamadas == [1]


@pytest.mark.parametrize(
    "error",
    [
        ExtraccionFallida("pdftoppm falló"),  # the pages could not be rasterized
        UnidentifiedImageError("no es una imagen"),
        llm.PERMANENTES[0](message="imagen demasiado grande", model="m", llm_provider="openai"),
    ],
)
async def test_a_failure_that_repeats_is_not_asked_again(tmp_path, monkeypatch, limpio, error):
    doc_id = await _documento(tmp_path, monkeypatch)
    limpio.docs.append(doc_id)
    monkeypatch.setattr(almacen, "extraer_texto", _ocr_malo)
    llamadas = []

    async def falla(ruta, formato):
        llamadas.append(1)
        raise error

    monkeypatch.setattr(almacen, "transcribir", falla)
    for _ in range(2):
        async with SessionLocal() as s:
            assert (await almacen.texto_de(s, await s.get(Documento, doc_id))).ilegible
            await s.commit()
    assert llamadas == [1]


async def test_the_model_is_asked_at_most_three_times(tmp_path, monkeypatch, limpio):
    doc_id = await _documento(tmp_path, monkeypatch)
    limpio.docs.append(doc_id)
    monkeypatch.setattr(almacen, "extraer_texto", _ocr_malo)
    llamadas = []

    async def caido(ruta, formato):
        llamadas.append(1)
        raise ConnectionError("proveedor caído")  # an OSError, but an outage

    monkeypatch.setattr(almacen, "transcribir", caido)
    for _ in range(5):
        async with SessionLocal() as s:
            assert (await almacen.texto_de(s, await s.get(Documento, doc_id))).ilegible
            await s.commit()
    assert len(llamadas) == 3  # then a person reads it
    async with SessionLocal() as s:
        assert (await s.get(Documento, doc_id)).extraccion["respaldo_fallido"] == 3
