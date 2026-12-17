import uuid

import pytest
from sqlalchemy import select

from app.agents import llm
from app.agents.evaluador import borrador as agente
from app.core.db import SessionLocal
from app.models import Alerta, BorradorRespuesta, Demanda, Documento, Escalamiento, Propuesta
from app.models.alerta import TipoAlerta
from app.models.base import Rol
from app.models.borrador import EstadoBorrador
from tests.test_escalamiento import _escenario

REVISION = {
    "puntos": [{"pedido": "Asfaltar", "estado": "parcial", "cita": "se asfaltará"}],
    "resultado": "parcial",
    "falta": ["Indicar la fecha del asfaltado"],
    "justificacion": "Promete sin fecha.",
}


@pytest.fixture
def llm_falso(monkeypatch):
    llamadas = []

    def usar(datos):
        async def fake(sistema, usuario, esquema, *, contexto=None, agente=None, **kw):
            llamadas.append({"sistema": sistema, "usuario": usuario, "agente": agente})
            if datos is None:
                return llm.Resultado(None, 2, 10, "no validó")
            return llm.Resultado(esquema.model_validate(datos), 1, 10)

        monkeypatch.setattr(llm, "completar_json", fake)
        return llamadas

    return usar


async def _borrador(institucion, make_user, texto="Se asfaltará la vía.", comentario=None):
    caso, d, *_ = await _escenario(institucion)
    autor = await make_user(Rol.entidad, entidad_id=institucion.id)
    async with SessionLocal() as s:
        doc = Documento(
            tipo="pliego", archivo_path="x", sha256=uuid.uuid4().hex * 2,
            texto_extraido=texto, extraccion={"metodo": "pdf_texto", "paginas": 1},
        )  # fmt: skip
        s.add(doc)
        await s.flush()
        b = BorradorRespuesta(
            demanda_id=d.id, entidad_id=institucion.id, autor_id=autor.id,
            documento_id=doc.id, comentario=comentario,
        )  # fmt: skip
        s.add(b)
        await s.commit()
        return b, d, autor


async def _revisar(bid):
    async with SessionLocal() as s:
        return await agente.revisar_borrador(s, bid)


async def _alertas(bid):
    async with SessionLocal() as s:
        q = select(Alerta).where(
            Alerta.objeto_id == bid, Alerta.tipo == TipoAlerta.borrador_revisado
        )
        return list(await s.scalars(q))


async def test_review_stores_result_and_alerts_author(institucion, make_user, llm_falso):
    llamadas = llm_falso(REVISION)
    b, d, autor = await _borrador(institucion, make_user)
    await _revisar(b.id)
    async with SessionLocal() as s:
        b2 = await s.get(BorradorRespuesta, b.id)
        assert b2.estado == EstadoBorrador.listo and b2.revisado_at is not None
        assert b2.revision["resultado"] == "parcial"
        assert b2.revision["falta"] == ["Indicar la fecha del asfaltado"]
        assert b2.version_prompt == "prompt_borrador_v1"
        assert (await s.get(Demanda, d.id)).estado == d.estado
        assert not list(await s.scalars(select(Escalamiento).where(Escalamiento.objeto_id == d.id)))
        assert not list(await s.scalars(select(Propuesta).where(Propuesta.objeto_id == d.id)))
    [a] = await _alertas(b.id)
    assert a.objeto_tipo == "borrador"
    assert [x["usuario_id"] for x in a.destinatarios] == [str(autor.id)]
    assert a.destinatarios[0]["email"] == autor.email
    assert llamadas[0]["agente"] == "evaluador_borrador"


async def test_model_gets_demand_draft_and_comment(institucion, make_user, llm_falso):
    llamadas = llm_falso(REVISION)
    b, *_ = await _borrador(
        institucion, make_user, texto="TEXTO DEL BORRADOR", comentario="MI NOTA"
    )
    await _revisar(b.id)
    u = llamadas[0]["usuario"]
    assert "Asfaltado" in u and "TEXTO DEL BORRADOR" in u and "MI NOTA" in u


async def test_unreadable_document_ends_in_error_without_alert(institucion, make_user, llm_falso):
    llamadas = llm_falso(REVISION)
    b, *_ = await _borrador(institucion, make_user, texto="   ")
    await _revisar(b.id)
    async with SessionLocal() as s:
        assert (await s.get(BorradorRespuesta, b.id)).estado == EstadoBorrador.error
    assert not await _alertas(b.id) and not llamadas


async def test_invalid_model_output_ends_in_error(institucion, make_user, llm_falso):
    llm_falso(None)
    b, *_ = await _borrador(institucion, make_user)
    await _revisar(b.id)
    async with SessionLocal() as s:
        b2 = await s.get(BorradorRespuesta, b.id)
        assert b2.estado == EstadoBorrador.error and b2.revision is None
    assert not await _alertas(b.id)


async def test_model_exception_ends_in_error(institucion, make_user, monkeypatch):
    async def boom(*a, **k):
        raise RuntimeError("down")

    monkeypatch.setattr(llm, "completar_json", boom)
    b, *_ = await _borrador(institucion, make_user)
    await _revisar(b.id)
    async with SessionLocal() as s:
        assert (await s.get(BorradorRespuesta, b.id)).estado == EstadoBorrador.error


async def test_only_revisando_rows_are_processed(institucion, make_user, llm_falso):
    llamadas = llm_falso(REVISION)
    b, *_ = await _borrador(institucion, make_user)
    await _revisar(b.id)
    await _revisar(b.id)
    assert len(llamadas) == 1 and len(await _alertas(b.id)) == 1
    assert await _revisar(uuid.uuid4()) is None


def test_schema_coherence():
    from pydantic import ValidationError

    from app.agents.evaluador.schema import RevisionBorrador

    ok = {**REVISION, "puntos": [{"pedido": "x", "estado": "atendido"}], "resultado": "satisface"}
    with pytest.raises(ValidationError):  # satisface but something lacking
        RevisionBorrador.model_validate(ok)
    RevisionBorrador.model_validate({**ok, "falta": []})
    with pytest.raises(ValidationError):  # lacking but empty list
        RevisionBorrador.model_validate({**REVISION, "falta": []})
    with pytest.raises(ValidationError):  # more than 5
        RevisionBorrador.model_validate({**REVISION, "falta": ["x"] * 6})


async def test_email_and_alert_object_point_to_the_case(institucion, make_user, llm_falso):
    from app.api.alertas import _objeto
    from app.models import Caso
    from app.services import notificaciones

    llm_falso(REVISION)
    b, d, autor = await _borrador(institucion, make_user)
    await _revisar(b.id)
    [a] = await _alertas(b.id)
    async with SessionLocal() as s:
        ctx = await notificaciones._contexto(s, a)
        caso = await s.get(Caso, d.caso_id)
        assert (await _objeto(s, a))["caso"]["id"] == str(caso.id)
    m = notificaciones._mensaje(a, ctx, a.destinatarios[0])
    assert m["Subject"] == f"SIGC - Revisión de su borrador: {caso.codigo}"
    body = m.get_content()
    assert "solo en parte" in body and "Qué le falta" in body and "Indicar la fecha" in body
    assert f"/casos/{caso.id}" in body


async def test_exhausted_budget_ends_in_error_without_calling_the_model(
    institucion, make_user, llm_falso, monkeypatch
):
    from app.services import gasto_ia

    async def agotado(session):
        return False

    monkeypatch.setattr(gasto_ia, "presupuesto_disponible", agotado)
    llamadas = llm_falso(REVISION)
    b, *_ = await _borrador(institucion, make_user)
    await _revisar(b.id)
    async with SessionLocal() as s:
        assert (await s.get(BorradorRespuesta, b.id)).estado == EstadoBorrador.error
    assert not llamadas and not await _alertas(b.id)


async def test_failure_after_the_model_ends_in_error_without_alert(
    institucion, make_user, llm_falso, monkeypatch
):
    llm_falso(REVISION)

    def boom(*a, **k):
        raise RuntimeError("audit down")

    monkeypatch.setattr(agente, "audit_bulk", boom)
    b, *_ = await _borrador(institucion, make_user)
    await _revisar(b.id)
    async with SessionLocal() as s:
        b2 = await s.get(BorradorRespuesta, b.id)
        assert b2.estado == EstadoBorrador.error
    assert not await _alertas(b.id)
