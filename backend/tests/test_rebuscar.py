"""Spec A.3b / A.4: a parked proposal (falta_documento) gets its scan from an hourly re-check of
CÓDICE or from an upload in the SIGC, whichever comes first."""

import asyncio
import io
import uuid

import pytest
from PIL import Image
from sqlalchemy import delete, select

from app.agents.detector import enriquecer as mod
from app.agents.detector import manual
from app.agents.detector.manual import carga_manual
from app.core.db import SessionLocal
from app.integrations.codice.documentos import SQL_ADJUNTOS, leer_adjuntos
from app.models import Alerta, Documento, Propuesta, StagingCodiceDocumento
from app.models.alerta import NivelAlerta, TipoAlerta
from app.models.propuesta import EstadoPropuesta
from app.services.almacen import guardar_documento
from app.services.texto_documento import TextoExtraido
from tests.test_enriquecer import Codice, Lector, _crear, _get, _llm, _run, fallas  # noqa: F401
from tests.test_simulacion import _Conn, reloj  # noqa: F401 (fixture)

pytestmark = pytest.mark.usefixtures("sin_aplicacion_automatica")  # the analyst's review


@pytest.fixture(autouse=True)
async def limpio(tmp_path, monkeypatch):
    from app.core.config import settings

    monkeypatch.setattr(settings, "documentos_dir", str(tmp_path))

    monkeypatch.setattr(manual, "_Codice", _codice_que(""))  # never the real CÓDICE in tests

    async def texto(session, doc):
        doc.texto_extraido = "Texto del escaneo"
        return TextoExtraido("Texto del escaneo", "ocr", 1, False)

    monkeypatch.setattr(mod, "texto_de", texto)
    monkeypatch.setattr(manual, "texto_de", texto)

    async def borrar():
        async with SessionLocal() as s:
            await s.execute(delete(Alerta).where(Alerta.tipo == TipoAlerta.falta_documento))
            await s.execute(delete(Propuesta).where(Propuesta.objeto_tipo == "caso_codice"))
            await s.execute(delete(StagingCodiceDocumento))
            await s.commit()

    await borrar()
    yield
    await borrar()


async def _parada():
    """A detector proposal parked without scan, plus its upload-request alert."""
    pid = await _crear()
    await _run(codice=Codice(0))
    async with SessionLocal() as s:
        s.add(
            Alerta(
                tipo=TipoAlerta.falta_documento, nivel=NivelAlerta.advertencia,
                objeto_tipo="propuesta", objeto_id=pid,
            )
        )  # fmt: skip
        await s.commit()
    return pid


async def _alerta(pid):
    async with SessionLocal() as s:
        return await s.scalar(select(Alerta.id).where(Alerta.objeto_id == pid))


async def _rebuscar(**kw):
    kw.setdefault("completar", _llm())
    kw.setdefault("lector", Lector())
    kw.setdefault("codice", Codice())
    async with SessionLocal() as s:
        return await mod.rebuscar(s, **kw)


async def _documento():
    b = io.BytesIO()
    Image.new("L", (60, 40), 180).save(b, "PNG")
    async with SessionLocal() as s:
        doc = await guardar_documento(s, b.getvalue() + uuid.uuid4().bytes, "pliego")
        await s.commit()
        return doc.id


async def _subir(doc_id, nur="N1", completar=None):
    async with SessionLocal() as s:
        return await carga_manual(
            s, doc_id, uuid.uuid4(), "pliego", nur, completar=completar or _llm()
        )


async def _manuales():
    async with SessionLocal() as s:
        q = select(Propuesta.id).where(Propuesta.contenido["fuente"].astext == "manual")
        return list(await s.scalars(q))


async def test_rebuscar_finds_scan_and_clears_flag():
    pid = await _parada()
    assert (await _rebuscar(codice=Codice(0)))["enriquecidas"] == 0  # still nothing in CÓDICE
    assert (await _get(pid)).contenido["falta_documento"] is True and await _alerta(pid)
    r = await _rebuscar()
    assert r["enriquecidas"] == 1
    p = await _get(pid)
    assert "falta_documento" not in p.contenido and p.contenido["revision"] == []
    assert len(p.contenido["escaneo"]["documento_ids"]) == 1
    assert p.estado == EstadoPropuesta.pendiente  # no mark left: the analyst or auto-approval
    assert await _alerta(pid) is None


async def test_rebuscar_leaves_other_proposals_alone():
    otra = await _crear(n=78)  # never enriched: enriquecer's, not rebuscar's
    assert (await _rebuscar())["enriquecidas"] == 0
    assert "escaneo" not in (await _get(otra)).contenido


def test_rebuscar_respects_simulated_cut(reloj):  # noqa: F811
    conn = _Conn()
    leer_adjuntos(conn, 5)
    assert conn.log[-1] == (SQL_ADJUNTOS, (5,))  # real clock: unchanged
    reloj.write_text("2026-08-04")
    leer_adjuntos(conn, 5)
    sql, args = conn.log[-1]
    assert "AND fecha < %s ORDER BY" in sql and args == (5, "2026-08-05")


async def test_upload_attaches_to_waiting_proposal():
    pid = await _parada()
    doc = await _documento()
    p = await _subir(doc)
    assert p.id == pid
    p = await _get(pid)
    assert p.contenido["escaneo"]["documento_ids"] == [str(doc)]
    assert len(p.contenido["deteccion"]["puntos"]) == 3
    assert "falta_documento" not in p.contenido and p.estado == EstadoPropuesta.pendiente
    assert await _alerta(pid) is None
    assert await _manuales() == []  # no new manual proposal


async def test_upload_without_waiting_proposal_keeps_old_path():
    pid = await _crear()  # same NUR but not waiting for a document
    from tests.test_carga_manual import _llm as detectar

    p = await _subir(await _documento(), completar=detectar())
    assert p.id != pid and p.contenido["fuente"] == "manual"
    assert "escaneo" not in (await _get(pid)).contenido


async def test_scan_and_upload_same_day_processed_once():
    pid = await _parada()
    doc = await _documento()
    llamadas, subida = [], []

    async def subir_mientras():  # the upload arrives while the re-check is asking the LLM
        subida.append(asyncio.create_task(_subir(doc, completar=_llm(llamadas))))
        await asyncio.sleep(0.3)

    await _rebuscar(completar=_llm(llamadas, antes=subir_mientras))
    await subida[0]
    assert len(llamadas) == 1  # one LLM call: the upload found nothing left to do
    p = await _get(pid)
    assert str(doc) not in p.contenido["escaneo"]["documento_ids"]
    assert "falta_documento" not in p.contenido
    assert await _manuales() == []
    async with SessionLocal() as s:
        assert await s.get(Documento, doc)  # the upload itself is kept


def _codice_que(hdr=None, error=None):
    class C(Codice):
        def hdr(self, fuente, nur):
            if error:
                raise error
            return hdr

        def cerrar(self):
            pass

    return C


async def test_upload_passes_hdr_text_to_the_llm(monkeypatch):
    pid = await _parada()
    monkeypatch.setattr(manual, "_Codice", _codice_que("Proveído 71234567"))
    textos = []
    await _subir(await _documento(), completar=_llm(textos))
    assert len(textos) == 1 and "Proveído 71234567" in textos[0]
    assert "71234567" in (await _get(pid)).contenido["telefonos"]


async def test_upload_goes_on_when_hdr_read_fails(monkeypatch):
    pid = await _parada()
    monkeypatch.setattr(manual, "_Codice", _codice_que(error=OSError("caído")))
    await _subir(await _documento())
    assert "falta_documento" not in (await _get(pid)).contenido


async def test_upload_first_then_rebuscar_skips(monkeypatch):
    pid = await _parada()
    doc = await _documento()
    original = mod._candidatas

    async def listar_y_subir(session, rebuscando=False):
        filas = await original(session, rebuscando)
        assert [f[0] for f in filas] == [pid]  # listed while still waiting
        await _subir(doc)  # the upload completes before the run takes its turn
        return filas

    monkeypatch.setattr(mod, "_candidatas", listar_y_subir)
    llamadas = []
    r = await _rebuscar(completar=_llm(llamadas))
    assert llamadas == [] and r["enriquecidas"] == 0
    assert (await _get(pid)).contenido["escaneo"]["documento_ids"] == [str(doc)]
