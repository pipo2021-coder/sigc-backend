import pytest
from sqlalchemy import delete

from app.agents.detector import enriquecer as mod
from app.core.db import SessionLocal
from app.models import Propuesta, StagingCodiceDocumento
from app.models.base import Rol
from app.models.propuesta import EstadoPropuesta
from app.services import propuestas
from app.services.texto_documento import ExtraccionFallida, TextoExtraido
from tests.test_enriquecer import (  # noqa: F401 (fixtures)
    Codice,
    Lector,
    _crear,
    _get,
    _llm,
    _run,
    fallas,
)
from tests.test_reactivacion_propuesta import duena  # noqa: F401  (fixture)

pytestmark = pytest.mark.usefixtures("sin_aplicacion_automatica")  # the analyst's review


@pytest.fixture(autouse=True)
async def limpio(tmp_path, monkeypatch):
    """Like test_enriquecer's, but keeps documents: later suites may reference the same scan."""
    from app.core.config import settings

    monkeypatch.setattr(settings, "documentos_dir", str(tmp_path))

    async def texto(session, doc):
        doc.texto_extraido = "Texto del escaneo"
        return TextoExtraido("Texto del escaneo", "ocr", 1, False)

    monkeypatch.setattr(mod, "texto_de", texto)

    async def borrar():
        async with SessionLocal() as s:
            await s.execute(delete(Propuesta).where(Propuesta.objeto_tipo == "caso_codice"))
            await s.execute(delete(StagingCodiceDocumento))
            await s.commit()

    await borrar()
    yield
    await borrar()


def _falta(p):
    c = p.contenido
    assert c["falta_documento"] is True and "falta_documento" in c["revision"]
    assert p.estado == EstadoPropuesta.requiere_revision


async def test_no_attachments_marks_falta_documento():
    pid = await _crear()
    r = await _run(codice=Codice(0))
    p = await _get(pid)
    _falta(p)
    assert r["sin_adjunto"] == 1 and p.contenido["escaneo"]["documento_ids"] == []


async def test_blank_scan_marks_falta_documento(monkeypatch):
    async def texto(session, doc):
        return TextoExtraido("  \n ", "ocr", 1, False)

    monkeypatch.setattr(mod, "texto_de", texto)
    pid = await _crear()
    await _run()
    p = await _get(pid)
    _falta(p)
    assert "escaneo_vacio" in p.contenido["revision"] and p.contenido["escaneo"]["vacio"]


async def test_all_attachments_fail_marks_falta_documento(monkeypatch):
    async def malo(session, doc):
        raise ExtraccionFallida("tesseract falló")

    monkeypatch.setattr(mod, "texto_de", malo)
    pid = await _crear()
    await _run(codice=Codice(2))
    p = await _get(pid)
    _falta(p)
    assert p.contenido["escaneo"]["error"] == "ExtraccionFallida"
    assert "escaneo_error" not in p.contenido["revision"]


async def test_one_of_two_fails_is_escaneo_error_not_falta(monkeypatch):
    real = mod.texto_de
    n = []

    async def uno_malo(session, doc):
        n.append(1)
        if len(n) == 2:
            raise ExtraccionFallida("tesseract falló")
        return await real(session, doc)

    monkeypatch.setattr(mod, "texto_de", uno_malo)
    pid = await _crear()
    await _run(codice=Codice(2))
    p = await _get(pid)
    assert "escaneo_error" in p.contenido["revision"] and "falta_documento" not in p.contenido
    assert p.estado == EstadoPropuesta.requiere_revision


async def test_scans_down_is_not_falta_documento():
    pid = await _crear()
    await _run(lector=Lector(OSError("caído")))
    c = (await _get(pid)).contenido
    assert "escaneo" not in c and "falta_documento" not in c


async def test_confianza_puntos_stored():
    pid = await _crear()
    await _run()
    assert (await _get(pid)).contenido["confianza_puntos"] == 0.8


async def test_falta_documento_can_be_written_again_when_a_document_arrives():
    pid = await _crear()
    await _run(codice=Codice(0))
    async with SessionLocal() as s:
        assert await mod.procesar_texto(
            s, pid, "Texto nuevo", ["doc"], "ocr", completar=_llm(), destinos=await _destinos(s)
        )
    c = (await _get(pid)).contenido
    assert "falta_documento" not in c and "falta_documento" not in c["revision"]
    assert c["escaneo"]["documento_ids"] == ["doc"]


async def _destinos(s):
    return await mod.destinos_del_detector(s)


async def _con_falta():
    pid = await _crear()
    await _run(codice=Codice(0))
    return pid


@pytest.mark.parametrize("accion", [EstadoPropuesta.aprobada, EstadoPropuesta.corregida])
async def test_approve_or_correct_with_falta_documento_is_409(make_user, monkeypatch, accion):
    async def si(session, p, usuario, **_):
        return True

    monkeypatch.setattr(propuestas, "de_la_institucion", si)
    pid = await _con_falta()
    u = await make_user(Rol.analista)
    async with SessionLocal() as s:
        with pytest.raises(propuestas.RevisionError) as e:
            await propuestas.revisar(
                s, pid, u, accion, correccion={"titulo": "x"}, motivo="porque sí"
            )
    assert e.value.status_code == 409
    assert e.value.detail == (
        "Falta el documento escaneado; súbalo en el SIGC (Cargar pliego o acuerdo) "
        "con la hoja de ruta N1."
    )


async def test_reject_with_falta_documento_allowed(make_user, monkeypatch):
    async def si(session, p, usuario, **_):
        return True

    monkeypatch.setattr(propuestas, "de_la_institucion", si)
    pid = await _con_falta()
    u = await make_user(Rol.analista)
    async with SessionLocal() as s:
        await propuestas.revisar(s, pid, u, EstadoPropuesta.rechazada, motivo="no es un pliego")
    assert (await _get(pid)).estado == EstadoPropuesta.rechazada


async def test_rewrite_drops_marks_of_the_earlier_attempt(monkeypatch):
    real = mod.texto_de

    async def blanco(session, doc):
        return TextoExtraido(" ", "ocr", 1, False)

    monkeypatch.setattr(mod, "texto_de", blanco)
    pid = await _crear()
    await _run()
    assert "escaneo_vacio" in (await _get(pid)).contenido["revision"]
    monkeypatch.setattr(mod, "texto_de", real)
    async with SessionLocal() as s:
        await mod.procesar_texto(
            s, pid, "Texto real", ["doc"], "ocr", completar=_llm(), destinos=await _destinos(s)
        )
    assert (await _get(pid)).contenido["revision"] == []


SIN_LEER = (
    "Aún no se leyó el escaneo de la hoja de ruta N1; espere a que el SIGC lo lea "
    "o súbalo en el SIGC."
)


@pytest.mark.parametrize("accion", [EstadoPropuesta.aprobada, EstadoPropuesta.corregida])
async def test_approve_or_correct_before_the_scan_is_read_is_409(make_user, monkeypatch, accion):
    async def si(session, p, usuario, **_):
        return True

    monkeypatch.setattr(propuestas, "de_la_institucion", si)
    pid = await _crear()  # CÓDICE proposal, scan not read yet
    u = await make_user(Rol.analista)
    async with SessionLocal() as s:
        with pytest.raises(propuestas.RevisionError) as e:
            await propuestas.revisar(
                s, pid, u, accion, correccion={"titulo": "x"}, motivo="porque sí"
            )
    assert (e.value.status_code, e.value.detail) == (409, SIN_LEER)
    # the batch gets the same answer
    r = await propuestas.aprobar_lote(SessionLocal, [pid], u)
    assert r == [{"id": str(pid), "error": {"status": 409, "detail": SIN_LEER}}]
    # rejecting is still allowed
    async with SessionLocal() as s:
        await propuestas.revisar(s, pid, u, EstadoPropuesta.rechazada, motivo="no es un pliego")
    assert (await _get(pid)).estado == EstadoPropuesta.rechazada


async def test_parking_asks_for_the_scan_right_away(duena):  # noqa: F811
    from sqlalchemy import select

    from app.models import Alerta
    from app.models.alerta import TipoAlerta

    async def pedidas(pid):
        async with SessionLocal() as s:
            return list(
                await s.scalars(
                    select(Alerta).where(
                        Alerta.objeto_id == pid, Alerta.tipo == TipoAlerta.falta_documento
                    )
                )
            )

    pid = await _con_falta()
    try:
        (a,) = await pedidas(pid)  # the 3 business days to "critical" count from today
        assert a.enviada_at is None and a.destinatarios is not None
        await _run(codice=Codice(0))  # still missing on the next pass: no second request
        assert len(await pedidas(pid)) == 1
    finally:
        async with SessionLocal() as s:
            await s.execute(delete(Alerta).where(Alerta.objeto_id == pid))
            await s.commit()
