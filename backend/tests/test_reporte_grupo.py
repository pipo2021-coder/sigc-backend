"""Copy of every alert and escalation notice to the WhatsApp group "Reportes Sigc"
(Álvaro, 2026-11-01): a clear text per notice, AVISO when it informs, ALERTA when it
demands action; off when the group is not configured."""

import uuid
from datetime import date
from types import SimpleNamespace

import httpx
import pytest
from sqlalchemy import update

from app.core.config import settings
from app.core.db import SessionLocal
from app.integrations.whatsapp import WhatsApp
from app.models.alerta import TipoAlerta
from app.models.grupo_whatsapp import GrupoWhatsapp
from app.services import reporte_grupo

GRUPO = "120363432890356375@g.us"
HOY = date(2026, 9, 18)


def _alerta(tipo, objeto_tipo="demanda", nivel=None):
    return SimpleNamespace(
        id=uuid.uuid4(), tipo=tipo, nivel=nivel, objeto_tipo=objeto_tipo, objeto_id=uuid.uuid4()
    )


def _ctx(**extra):
    caso = SimpleNamespace(
        id=uuid.UUID("48070d4f-8262-498b-a1f8-d72e84a69267"),
        codigo="SIGC-2026-00175",
        titulo="Pliego petitorio de productores de coca",
    )
    return {
        "caso": caso,
        "objeto": "El compromiso",
        "texto": "Firma del convenio interinstitucional del Sello Final",
        "plazo": date(2026, 9, 17),
        "responsable": "DG de Desarrollo Integral de la Hoja de Coca",
    } | extra


def test_vencido_is_an_alerta_with_what_who_when_and_what_to_do():
    t = reporte_grupo.texto(_alerta(TipoAlerta.vencido, "compromiso"), _ctx(), HOY)
    assert t.startswith("🔴 ALERTA · Plazo vencido\n")
    assert "Caso SIGC-2026-00175 · Pliego petitorio de productores de coca" in t
    assert "El compromiso: Firma del convenio interinstitucional del Sello Final" in t
    assert "Responsable: DG de Desarrollo Integral de la Hoja de Coca" in t
    assert "Venció: 17/09/2026 (hace 1 día)" in t
    assert "Qué hacer: subir la evidencia del cumplimiento o registrar la nueva fecha." in t
    ver = f"Ver: {settings.sigc_url}/casos/48070d4f-8262-498b-a1f8-d72e84a69267"
    assert t.rstrip().endswith(ver)


def test_an_overdue_demand_asks_for_an_answer():
    t = reporte_grupo.texto(
        _alerta(TipoAlerta.vencido, "demanda"), _ctx(objeto="La demanda N.º 5"), HOY
    )
    assert "Qué hacer: responder el punto o registrar por qué sigue pendiente." in t


def test_por_vencer_is_an_aviso_with_days_left_and_prefix():
    ctx = _ctx(objeto="La demanda N.º 3", texto="Dotación de maquinaria", plazo=date(2026, 9, 23))
    pref = "[SIMULACIÓN 18/09/2026]"
    t = reporte_grupo.texto(_alerta(TipoAlerta.por_vencer), ctx, HOY, prefijo=pref)
    assert t.startswith("[SIMULACIÓN 18/09/2026]\n🟡 AVISO · Plazo por vencer\n")
    assert "Vence: 23/09/2026 (en 5 días)" in t


def test_every_type_has_a_heading_except_the_daily_digest():
    for tipo in TipoAlerta:
        t = reporte_grupo.texto(_alerta(tipo, "caso"), _ctx(), HOY)
        if tipo in (
            TipoAlerta.resumen_diario,
            TipoAlerta.hr_mal_ruteada,
            TipoAlerta.borrador_revisado,
            TipoAlerta.bloqueo_anunciado,
            TipoAlerta.bloqueo_diario,
            TipoAlerta.bloqueo_levantado,
            TipoAlerta.bloqueo_reanudado,  # in the next daily blockade message, not one by one
            TipoAlerta.bloqueo_sin_novedad,  # a question for who can answer, not for the group
            TipoAlerta.proyecto_en_riesgo,
            TipoAlerta.evento_medios,
            TipoAlerta.bloqueo_abc,
            TipoAlerta.reporte_urgente,
            TipoAlerta.decision_autoridad,
        ):
            assert t is None
        else:
            assert t.split(" · ")[0] in ("🔴 ALERTA", "🟡 AVISO", "🟢 AVISO"), tipo


def test_escalation_notices_of_a_case_go_as_one_alerta():
    caso = _ctx()["caso"]
    avisos = [
        SimpleNamespace(texto="Punto 1 sin respuesta hace 21 días.\nVer el caso: http://x/casos/1")
    ]
    t = reporte_grupo.texto_avisos(caso, avisos, prefijo="")
    assert t.startswith("🔴 ALERTA · Escalamiento\nCaso SIGC-2026-00175 · ")
    assert "Punto 1 sin respuesta hace 21 días." in t and t.rstrip().endswith(
        "Ver el caso: http://x/casos/1"
    )


async def _autoridades(jid):
    async with SessionLocal() as s:
        await s.execute(
            update(GrupoWhatsapp).where(GrupoWhatsapp.clave == "autoridades").values(jid=jid)
        )
        await s.commit()


def _configurar(monkeypatch):
    monkeypatch.setattr(settings, "evolution_api_url", "http://evo")
    monkeypatch.setattr(settings, "evolution_instance_name", "Bots")
    monkeypatch.setattr(settings, "evolution_api_key", "k")


@pytest.mark.usefixtures("grupos_limpios")
async def test_enviar_posts_to_autoridades_and_is_off_without_its_jid(monkeypatch):
    enviados = []

    def handler(request):
        enviados.append(request.read().decode())
        return httpx.Response(201, json={})

    wa = WhatsApp(transport=httpx.MockTransport(handler))
    _configurar(monkeypatch)
    async with SessionLocal() as s:
        assert await reporte_grupo.enviar(s, "hola", whatsapp=wa) is False
    assert enviados == []
    await _autoridades(GRUPO)
    async with SessionLocal() as s:
        assert await reporte_grupo.enviar(s, "hola", whatsapp=wa) is True
    assert GRUPO in enviados[0] and "hola" in enviados[0]


@pytest.mark.usefixtures("grupos_limpios")
async def test_a_failed_send_never_raises(monkeypatch):
    def handler(request):
        return httpx.Response(500, json={})

    _configurar(monkeypatch)
    await _autoridades(GRUPO)
    wa = WhatsApp(transport=httpx.MockTransport(handler))
    async with SessionLocal() as s:
        assert await reporte_grupo.enviar(s, "hola", whatsapp=wa) is False


@pytest.mark.parametrize("tipo", [TipoAlerta.vencido, TipoAlerta.incumplido])
def test_action_types_are_alertas(tipo):
    assert reporte_grupo.texto(_alerta(tipo), _ctx(), HOY).startswith("🔴 ALERTA")


def test_b3_23_contacts_never_reach_the_group():
    caso = SimpleNamespace(
        id=uuid.uuid4(), codigo="SIGC-2026-00001", titulo="Pliego, cel. 71234567"
    )
    ctx = _ctx(caso=caso, texto="Llamar a juan@correo.bo por el convenio")
    t = reporte_grupo.texto(_alerta(TipoAlerta.vencido), ctx, HOY)
    assert "71234567" not in t and "juan@correo.bo" not in t
    t = reporte_grupo.texto_avisos(caso, [SimpleNamespace(texto="Punto 1 sin respuesta.")])
    assert "71234567" not in t


@pytest.mark.parametrize(
    ("con_autoridad", "sale"), [(["A"], True), (["B"], False), (["A", "B"], False), ([], False)]
)
async def test_b3_23_group_copy_follows_rule_8_like_the_daily_report(
    monkeypatch, con_autoridad, sale
):
    from app.services import reporte_urgente

    ids = {"A": uuid.uuid4(), "B": uuid.uuid4()}
    enviados = []

    async def instituciones(_session):
        return [ids[k] for k in con_autoridad]

    async def enviar(session, texto_, claves=None, whatsapp=None):
        enviados.append(texto_)
        return True

    monkeypatch.setattr(reporte_urgente, "_instituciones_con_autoridad", instituciones)
    monkeypatch.setattr(reporte_grupo, "enviar", enviar)

    async def _hay(*a, **k):
        return True

    monkeypatch.setattr(reporte_grupo, "hay_grupo", _hay)
    caso = SimpleNamespace(
        id=uuid.uuid4(), codigo="SIGC-2026-00001", titulo="X", institucion_propietaria_id=ids["A"]
    )
    alerta = _alerta(TipoAlerta.riesgo_alto, "caso")
    assert await reporte_grupo.enviar_alerta(None, alerta, _ctx(caso=caso)) is sale
    assert bool(enviados) is sale
