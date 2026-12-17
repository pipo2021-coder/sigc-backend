import re
from datetime import date
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from pydantic import BaseModel
from sqlalchemy import delete, func, select

from app.agents.llm import completar_json
from app.core.config import settings
from app.core.db import SessionLocal, engine
from app.models import Alerta, GastoIA
from app.models.alerta import TipoAlerta
from app.models.base import Rol
from app.services import gasto_ia
from tests.conftest import login


class Esq(BaseModel):
    ok: bool


def _resp(entrada=1000, salida=500, busquedas=0, cw=None, cr=None):
    usage = SimpleNamespace(
        prompt_tokens=entrada,
        completion_tokens=salida,
        total_tokens=entrada + salida,
        server_tool_use=SimpleNamespace(web_search_requests=busquedas),
    )
    if cw is not None:
        usage.cache_creation_input_tokens = cw
        usage.cache_read_input_tokens = cr
    msg = SimpleNamespace(content='{"ok": true}')
    return SimpleNamespace(usage=usage, choices=[SimpleNamespace(message=msg)])


@pytest.fixture(autouse=True)
async def limpio():
    await engine.dispose()
    async with SessionLocal() as s:
        await s.execute(delete(GastoIA))
        await s.execute(delete(Alerta).where(Alerta.tipo == TipoAlerta.presupuesto_ia))
        await s.commit()
    yield
    async with SessionLocal() as s:
        await s.execute(delete(GastoIA))
        await s.execute(delete(Alerta).where(Alerta.tipo == TipoAlerta.presupuesto_ia))
        await s.commit()


async def _total() -> float:
    async with SessionLocal() as s:
        return await gasto_ia.del_mes(s)


async def test_cost_recorded_per_call_with_search_count():
    with patch("litellm.acompletion", AsyncMock(return_value=_resp(1_000_000, 100_000, 3))) as m:
        r = await completar_json("s", "u", Esq, agente="investigador", busqueda_web=True)
    assert (r.tokens_entrada, r.tokens_salida, r.busquedas) == (1_000_000, 100_000, 3)
    assert r.tokens == 1_100_000
    tool = m.call_args.kwargs["tools"][0]
    assert tool["type"] == "web_search_20250305" and tool["max_uses"] == 8
    async with SessionLocal() as s:
        fila = (await s.scalars(select(GastoIA))).one()
    assert fila.agente == "investigador" and fila.busquedas == 3
    # 1 Mtok * 2.0 + 0.1 Mtok * 10.0 + 3 * 0.01
    assert fila.costo_usd == pytest.approx(3.03)


SONNET, HAIKU = "anthropic/claude-sonnet-5-5", "anthropic/claude-haiku-5-5"


def test_haiku_is_priced_as_haiku():
    assert gasto_ia.costo(HAIKU, 1_000_000, 100_000, 0) == pytest.approx(0.15)


def test_cache_tokens_priced_apart():
    got = gasto_ia.costo(SONNET, 1_000_000, 0, 0, cache_escritura=200_000, cache_lectura=500_000)
    assert got == pytest.approx(0.3 * 2 + 0.5 * 0.10 + 0.2 * 2.5)


def test_unknown_model_gets_the_dearest_price(caplog):
    assert gasto_ia.costo("x/otro", 1_000_000, 1_000_000, 0) == pytest.approx(12.0)
    assert "x/otro" in caplog.text


async def test_cache_usage_recorded():
    resp = _resp(1_000_000, 0, cw=200_000, cr=500_000)
    with patch("litellm.acompletion", AsyncMock(return_value=resp)):
        await completar_json("s", "u", Esq, agente="x", modelo=SONNET)
    async with SessionLocal() as s:
        fila = (await s.scalars(select(GastoIA))).one()
    assert (fila.cache_escritura, fila.cache_lectura, fila.entrada) == (200_000, 500_000, 1_000_000)
    assert fila.costo_usd == pytest.approx(1.15)


async def test_usage_without_cache_fields_records_zero():
    with patch("litellm.acompletion", AsyncMock(return_value=_resp())):
        await completar_json("s", "u", Esq, agente="x")
    async with SessionLocal() as s:
        fila = (await s.scalars(select(GastoIA))).one()
    assert (fila.cache_escritura, fila.cache_lectura) == (0, 0)


async def test_monthly_total_uses_la_paz_month():
    async with SessionLocal() as s:
        for dia, usd in ((date(2026, 10, 31), 5.0), (date(2026, 11, 1), 7.0)):
            s.add(GastoIA(agente="x", modelo="m", entrada=0, salida=0, busquedas=0,
                          costo_usd=usd, fecha=dia))  # fmt: skip
        await s.commit()
        assert await gasto_ia.del_mes(s, date(2026, 10, 15)) == 5.0
        assert await gasto_ia.del_mes(s, date(2026, 11, 30)) == 7.0
    with patch("app.services.gasto_ia.hoy_la_paz", return_value=date(2026, 11, 3)):
        assert await _total() == 7.0


async def test_investigator_disabled_at_budget():
    async with SessionLocal() as s:
        assert await gasto_ia.investigador_habilitado(s)
        s.add(GastoIA(agente="x", modelo="m", entrada=0, salida=0, busquedas=0,
                      costo_usd=settings.ia_presupuesto_mensual_usd))  # fmt: skip
        await s.commit()
        assert not await gasto_ia.investigador_habilitado(s)
        assert not await gasto_ia.presupuesto_disponible(s)


async def _alertas() -> int:
    async with SessionLocal() as s:
        return await s.scalar(
            select(func.count()).select_from(Alerta).where(Alerta.tipo == TipoAlerta.presupuesto_ia)
        )


async def test_alert_once_at_80_and_once_at_100(make_user):
    admin = await make_user(Rol.admin)
    mitad = settings.ia_presupuesto_mensual_usd * 0.5
    async with SessionLocal() as s:
        s.add(GastoIA(agente="x", modelo="m", entrada=0, salida=0, busquedas=0, costo_usd=mitad))
        await s.commit()
        await gasto_ia.avisar(s)
        await s.commit()
    assert await _alertas() == 0
    for extra, esperadas in ((0.35, 1), (0.01, 1), (0.2, 2), (0.1, 2)):
        async with SessionLocal() as s:
            s.add(GastoIA(agente="x", modelo="m", entrada=0, salida=0, busquedas=0,
                          costo_usd=settings.ia_presupuesto_mensual_usd * extra))  # fmt: skip
            await s.commit()
            await gasto_ia.avisar(s)
            await s.commit()
        assert await _alertas() == esperadas
    async with SessionLocal() as s:
        alertas = list(
            await s.scalars(select(Alerta).where(Alerta.tipo == TipoAlerta.presupuesto_ia))
        )
    assert all(a.destinatarios[0]["usuario_id"] for a in alertas)
    assert any(d["usuario_id"] == str(admin.id) for d in alertas[0].destinatarios)


async def test_recording_failure_does_not_break_the_call(caplog):
    with (
        patch("litellm.acompletion", AsyncMock(return_value=_resp())),
        patch("app.services.gasto_ia.registrar", AsyncMock(side_effect=RuntimeError("db down"))),
        caplog.at_level("WARNING"),
    ):
        r = await completar_json("s", "u", Esq)
    assert r.datos is not None and r.datos.ok
    assert "db down" in caplog.text


async def test_api_returns_month_spend(client, make_user, monkeypatch, institucion):
    monkeypatch.setattr(settings, "admin_institucion", institucion.nombre)
    u = await make_user(Rol.admin)
    await login(client, u.email)
    async with SessionLocal() as s:
        s.add(GastoIA(agente="x", modelo="m", entrada=0, salida=0, busquedas=0, costo_usd=25.0))
        await s.commit()
    r = await client.get("/api/aprendizaje/gasto-ia")
    assert r.status_code == 200
    d = r.json()
    assert d["gasto_usd"] == 25.0 and d["presupuesto_usd"] == settings.ia_presupuesto_mensual_usd
    assert d["porcentaje"] == pytest.approx(25.0)
    assert len(d["mes"]) == 7
    await login(client, (await make_user(Rol.analista)).email)  # B1-18: not on any analyst screen
    assert (await client.get("/api/aprendizaje/gasto-ia")).status_code == 403


def test_what_stops_at_the_cap_is_listed_from_the_code_that_asks():
    """Review of B5-63: the cap is no central cut. The screen and the guide name what stops from
    `gasto_ia.CONSULTAN_TOPE`; a new module that asks the cap, or a new agent that calls the
    model, must be listed there (or in `SIGUEN`) or this fails."""
    app = Path(gasto_ia.__file__).parents[1]
    piden = {
        str(f.relative_to(app))
        for f in app.rglob("*.py")
        if f.name != "gasto_ia.py"
        and re.search(r"presupuesto_disponible\(|investigador_habilitado\(", f.read_text())
    }
    assert piden == set(gasto_ia.CONSULTAN_TOPE)
    assert set(gasto_ia.CONSULTAN_TOPE.values()) == set(gasto_ia.SE_DETIENEN)
    llaman = {
        f.parent.name
        for f in (app / "agents").glob("*/*.py")
        if re.search(r"\bcompletar(_json)?\b", f.read_text())  # called or taken as a parameter
    }
    assert llaman <= set(gasto_ia.SE_DETIENEN) | set(gasto_ia.SIGUEN)
    assert llaman >= set(gasto_ia.SIGUEN)  # nothing listed as "keeps calling" that calls nothing


async def test_zero_budget_neither_breaks_the_api_nor_loses_the_spend(  # B5-63
    client, make_user, monkeypatch, institucion
):
    monkeypatch.setattr(settings, "admin_institucion", institucion.nombre)
    monkeypatch.setattr(settings, "ia_presupuesto_mensual_usd", 0)  # stops only SE_DETIENEN
    await make_user(Rol.admin)  # someone to alert
    await gasto_ia.registrar("x", "anthropic/claude-haiku-5-5", 1_000_000, 0, 0)
    assert await _total() == pytest.approx(0.10)
    assert await _alertas() == 2  # no budget: both thresholds are crossed by the first cent
    await login(client, (await make_user(Rol.admin)).email)
    r = await client.get("/api/aprendizaje/gasto-ia")
    assert r.status_code == 200, r.text
    assert r.json()["porcentaje"] is None and r.json()["presupuesto_usd"] == 0
    assert r.json()["se_detienen"] == list(gasto_ia.SE_DETIENEN.values())
    assert r.json()["siguen"] == list(gasto_ia.SIGUEN.values())


async def test_month_spend_is_for_the_simat_owners_administrator(client, make_user, institucion):
    """Review of B5-63: the ministry's budget pays it (as Medios, B3-51)."""
    await login(client, (await make_user(Rol.admin)).email)
    assert (await client.get("/api/aprendizaje/gasto-ia")).status_code == 404


@pytest.mark.parametrize(("usadas", "restan"), [(8, None), (3, 5)])
async def test_search_cap_is_per_document_across_the_retry(usadas, restan):
    mala = _resp(10, 10, usadas)
    mala.choices[0].message.content = "no es json"
    with patch("litellm.acompletion", AsyncMock(side_effect=[mala, _resp()])) as m:
        r = await completar_json("s", "u", Esq, busqueda_web=True, max_busquedas=8)
    assert r.datos is not None and r.busquedas == usadas
    primera, retry = (c.kwargs for c in m.call_args_list)
    assert primera["tools"][0]["max_uses"] == 8
    if restan is None:
        assert "tools" not in retry
    else:
        assert retry["tools"][0]["max_uses"] == restan
