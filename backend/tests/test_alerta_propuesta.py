import pytest
from sqlalchemy import delete, null, select, update

from app.agents.detector import manual as mod
from app.core.config import settings
from app.core.dates import ahora
from app.core.db import SessionLocal
from app.models import Alerta, Caso, Propuesta, StagingCodiceDocumento
from app.models.alerta import NivelAlerta, TipoAlerta
from app.models.base import Rol
from app.models.propuesta import EstadoPropuesta
from app.services.notificaciones import avisar_propuesta_nueva, enviar_pendientes
from app.services.texto_documento import TextoExtraido
from tests.conftest import SmtpFalso, login
from tests.test_carga_manual import _llm as _llm_manual
from tests.test_carga_manual import _png
from tests.test_detector import PLIEGO, _doc
from tests.test_reactivacion_propuesta import (
    TIPOS,
    _detectar,
    _en_vigilancia,
    _nur,
    _propuestas,
    duena,  # noqa: F401  (fixture)
)

REF = "Pliego petitorio de regantes"


@pytest.fixture(autouse=True)
async def limpio(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "documentos_dir", str(tmp_path))

    async def texto(session, doc):
        return TextoExtraido("Pliego de regantes", "ocr", 1, False)

    monkeypatch.setattr(mod, "texto_de", texto)

    async def borrar():
        async with SessionLocal() as s:
            await s.execute(delete(Alerta).where(Alerta.tipo == TipoAlerta.propuesta_nueva))
            await s.execute(delete(Propuesta).where(Propuesta.objeto_tipo.in_(TIPOS)))
            await s.execute(delete(StagingCodiceDocumento))
            await s.execute(delete(Caso).where(Caso.codice_expediente.like("codice2:R%")))
            await s.commit()

    await borrar()
    yield
    await borrar()


async def _alertas():
    async with SessionLocal() as s:
        return list(
            await s.scalars(select(Alerta).where(Alerta.tipo == TipoAlerta.propuesta_nueva))
        )


async def _usuarios(make_user, institucion):
    enlace = await make_user(Rol.entidad, entidad_id=institucion.id)
    return await make_user(Rol.analista), await make_user(Rol.admin), enlace


def _ids(alerta):
    return {d["usuario_id"] for d in alerta.destinatarios}


async def test_new_case_proposal_alerts_only_the_ministry_analyst(duena, make_user):  # noqa: F811
    analista, admin, enlace = await _usuarios(make_user, duena)
    await _detectar(_doc(1, _nur(), REF))
    (p,) = await _propuestas("caso_codice")
    (a,) = await _alertas()
    assert (a.objeto_tipo, a.objeto_id, a.nivel.value) == ("propuesta", p.id, "info")
    assert _ids(a) == {str(analista.id)} and str(admin.id) not in _ids(a)
    assert str(enlace.id) not in _ids(a)
    assert a.destinatarios[0]["email"] == analista.email and a.destinatarios[0]["nombre"]


async def test_reactivation_proposal_alerts_too(duena, make_user):  # noqa: F811
    analista = await make_user(Rol.analista)
    _, nombre = await _en_vigilancia(duena)
    await _detectar(_doc(1, _nur(), REF), det=PLIEGO | {"organizacion": nombre})
    (p,) = await _propuestas("reactivacion_caso")
    (a,) = await _alertas()
    assert a.objeto_id == p.id and _ids(a) == {str(analista.id)}


async def _abierta_por_sistema(tipo, caso, nur):
    """A pending CÓDICE proposal whose alert already went out, then applied by the system."""
    contenido = {"fuente": "codice2", "nur": nur, "referencia": REF, "caso_destino": str(caso.id)}
    async with SessionLocal() as s:
        p = Propuesta(agente="detector", objeto_tipo=tipo, contenido=contenido)
        s.add(p)
        await s.flush()
        await avisar_propuesta_nueva(s, p)
        await s.execute(update(Alerta).where(Alerta.objeto_id == p.id).values(enviada_at=ahora()))
        p.estado, p.aprobada_por_sistema = EstadoPropuesta.aprobada, True
        await avisar_propuesta_nueva(s, p)
        await s.commit()
        await enviar_pendientes(s, smtp=SmtpFalso)


@pytest.mark.parametrize(
    ("tipo", "verbo"), [("caso_codice", "abrió"), ("reactivacion_caso", "reactivó")]
)
async def test_system_opened_case_is_announced(tipo, verbo, duena, make_user, monkeypatch):  # noqa: F811
    monkeypatch.setattr(settings, "smtp_host", "smtp.sigc.test")
    SmtpFalso.enviados = []
    analista = await make_user(Rol.analista)
    caso, _ = await _en_vigilancia(duena)
    nur = _nur()
    async with SessionLocal() as s:  # caso_codice finds the case it created by its HDR
        await s.execute(
            update(Caso).where(Caso.id == caso.id).values(codice_expediente=f"codice2:{nur}")
        )
        await s.commit()
    await _abierta_por_sistema(tipo, caso, nur)
    (m,) = [m for m in SmtpFalso.enviados if m["To"] == analista.email]
    assert m["Subject"] == f"[SIGC] El SIGC {verbo} el caso {caso.codigo}: {caso.titulo}"
    assert f"/casos/{caso.id}" in m.get_content()


async def test_manual_upload_does_not_alert(duena, make_user):  # noqa: F811
    from app.agents.detector.manual import carga_manual
    from app.services.almacen import guardar_documento

    user = await make_user(Rol.analista)
    async with SessionLocal() as s:
        doc = (await guardar_documento(s, _png(), "pliego")).id
        await s.commit()
        await carga_manual(s, doc, user.id, "pliego", None, completar=_llm_manual(PLIEGO))
    assert await _propuestas("caso_codice") and await _alertas() == []


async def test_running_twice_does_not_duplicate(duena, make_user):  # noqa: F811
    await make_user(Rol.analista)
    await _detectar(_doc(1, _nur(), REF))
    await _detectar()
    (p,) = await _propuestas("caso_codice")
    async with SessionLocal() as s:
        await avisar_propuesta_nueva(s, await s.get(Propuesta, p.id))
        await s.commit()
    assert len(await _alertas()) == 1


async def test_mail_subject_and_inbox_detail(client, duena, make_user, monkeypatch):  # noqa: F811
    monkeypatch.setattr(settings, "smtp_host", "smtp.sigc.test")
    SmtpFalso.enviados = []
    analista = await make_user(Rol.analista)
    nur = _nur()
    await _detectar(_doc(1, nur, REF))
    async with SessionLocal() as s:
        await enviar_pendientes(s, smtp=SmtpFalso)
    (m,) = [m for m in SmtpFalso.enviados if m["To"] == analista.email]
    assert m["Subject"] == f"[SIGC] Pliego nuevo por validar: {REF}"
    assert nur in m.get_content()

    await login(client, analista.email)
    (p,) = await _propuestas("caso_codice")
    item = next(
        i
        for i in (await client.get("/api/alertas")).json()["items"]
        if i["tipo"] == "propuesta_nueva"
    )
    assert item["propuesta_id"] == str(p.id) and item["objeto_tipo"] == "propuesta"
    assert item["propuesta_tipo"] == "caso_codice"  # the inbox tab the bell links to
    assert item["referencia"] == REF and item["nur"] == nur


async def test_reevaluated_document_replaces_the_alert(duena, make_user):  # noqa: F811
    await make_user(Rol.analista)
    await _detectar(_doc(1, _nur(), REF))
    (antes,) = await _propuestas("caso_codice")
    async with SessionLocal() as s:  # a source edit resets evaluacion to SQL NULL
        await s.execute(StagingCodiceDocumento.__table__.update().values(evaluacion=null()))
        await s.commit()
    await _detectar()
    (despues,) = await _propuestas("caso_codice")
    (a,) = await _alertas()
    assert despues.id != antes.id and a.objeto_id == despues.id


async def _alerta_de(referencia, estado=None):
    """A detector proposal with its propuesta_nueva alert for one test analyst."""
    async with SessionLocal() as s:
        p = Propuesta(
            agente="detector", version_prompt="prompt_v2", objeto_tipo="caso_codice",
            contenido={"referencia": referencia, "nur": "R1"}, confianza=0.9,
        )  # fmt: skip
        if estado:
            p.estado = estado
        s.add(p)
        await s.flush()
        a = Alerta(
            tipo=TipoAlerta.propuesta_nueva, nivel=NivelAlerta.info, objeto_tipo="propuesta",
            objeto_id=p.id, destinatarios=[{"usuario_id": "x", "email": "a@sigc.test"}],
        )  # fmt: skip
        s.add(a)
        await s.commit()
        return a.id


async def test_referencia_with_line_breaks_mails_a_one_line_subject(monkeypatch):
    monkeypatch.setattr(settings, "smtp_host", "smtp.sigc.test")
    SmtpFalso.enviados = []
    larga = "Pliego\r\nde   regantes\n" + "x" * 300
    alerta_id = await _alerta_de(larga)
    async with SessionLocal() as s:
        await enviar_pendientes(s, smtp=SmtpFalso)
        assert (await s.get(Alerta, alerta_id)).enviada_at is not None
    (m,) = [m for m in SmtpFalso.enviados if "Pliego de regantes" in m["Subject"]]
    assert "\n" not in m["Subject"] and "\r" not in m["Subject"]
    assert m["Subject"].startswith("[SIGC] Pliego nuevo por validar: Pliego de regantes x")
    assert len(m["Subject"]) <= 150


async def test_a_bad_alert_does_not_stop_the_next_one(monkeypatch):
    from app.services import notificaciones

    monkeypatch.setattr(settings, "smtp_host", "smtp.sigc.test")
    SmtpFalso.enviados = []
    mala, buena = await _alerta_de("mala"), await _alerta_de("buena")
    original = notificaciones._mensaje

    def mensaje(alerta, ctx, d):
        if alerta.id == mala:
            raise ValueError("cabecera inválida")
        return original(alerta, ctx, d)

    monkeypatch.setattr(notificaciones, "_mensaje", mensaje)
    async with SessionLocal() as s:
        await enviar_pendientes(s, smtp=SmtpFalso)
        assert (await s.get(Alerta, mala)).enviada_at is None
        assert (await s.get(Alerta, buena)).enviada_at is not None


async def test_decided_proposal_alert_is_closed_without_mail(monkeypatch):
    monkeypatch.setattr(settings, "smtp_host", "smtp.sigc.test")
    SmtpFalso.enviados = []
    decidida = await _alerta_de("decidida", estado=EstadoPropuesta.aprobada)
    async with SessionLocal() as s:
        await enviar_pendientes(s, smtp=SmtpFalso)
        assert (await s.get(Alerta, decidida)).enviada_at is not None
    assert not [m for m in SmtpFalso.enviados if "decidida" in m["Subject"]]


async def test_system_applied_reactivation_still_alerts(duena, make_user):  # noqa: F811
    """Analysts hear that the system reactivated a case (final review, 10/11)."""
    await make_user(Rol.analista)
    _, nombre = await _en_vigilancia(duena)
    await _detectar(_doc(1, _nur(), REF), det=PLIEGO | {"tipo": "acta", "organizacion": nombre})
    (p,) = await _propuestas("reactivacion_caso")
    (a,) = await _alertas()
    assert p.estado == EstadoPropuesta.aprobada and a.objeto_id == p.id
