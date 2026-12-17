"""Haiku triage before Sonnet in the press monitor: off, shadow (stored only) or active."""

import uuid

import pytest
from pydantic import ValidationError
from sqlalchemy import select

from app.agents import llm
from app.agents.medios import agent, sombra
from app.core.config import settings
from app.core.db import SessionLocal
from app.models import Auditoria
from app.models.medios import EstadoNoticia, Noticia
from tests.test_medios_detector import _detectar, _leer, _noticia, _salida, duena  # noqa: F401

pytestmark = pytest.mark.usefixtures("sin_aplicacion_automatica", "duena")


@pytest.fixture
def modelos(monkeypatch):
    """Answers by model: Haiku (`modelo` = the triage model) or Sonnet (no `modelo`)."""
    llamadas = {"haiku": [], "sonnet": []}

    def usar(haiku=None, sonnet=None):
        async def fake(sistema, usuario, esquema, *, contexto=None, modelo=None, **kw):
            if modelo is None:
                quien, datos = "sonnet", sonnet
            else:
                assert modelo == settings.medios_modelo_triaje
                quien, datos = "haiku", haiku
            llamadas[quien].append(kw | {"modelo": modelo})
            if isinstance(datos, BaseException):
                raise datos
            try:
                return llm.Resultado(esquema.model_validate(datos, context=contexto), 1, 10)
            except ValidationError:
                return llm.Resultado(None, 2, 10, "no validó")

        monkeypatch.setattr(llm, "completar_json", fake)
        return llamadas

    return usar


@pytest.fixture
def modo(monkeypatch):
    return lambda m: monkeypatch.setattr(settings, "medios_triaje", m)


async def test_off_by_default_calls_only_sonnet(modelos):
    llamadas = modelos(haiku={"es_conflicto": False}, sonnet=_salida())
    n = await _noticia()
    assert await _detectar(n) == {"propuestas": 1}
    assert len(llamadas["sonnet"]) == 1 and llamadas["haiku"] == []
    leida = await _leer(n)
    assert leida.estado == EstadoNoticia.detectada and leida.triaje_conflicto is None


async def test_shadow_records_haiku_and_lets_sonnet_decide(modelos, modo):
    modo("sombra")
    llamadas = modelos(haiku={"es_conflicto": False}, sonnet=_salida())
    n = await _noticia()
    await _detectar(n)
    leida = await _leer(n)
    assert leida.estado == EstadoNoticia.detectada and leida.triaje_conflicto is False
    assert len(llamadas["sonnet"]) == 1 and len(llamadas["haiku"]) == 1


async def test_shadow_verdict_is_in_the_audit_row(modelos, modo):
    modo("sombra")
    modelos(haiku={"es_conflicto": False}, sonnet=_salida())
    n = await _noticia()
    await _detectar(n)
    async with SessionLocal() as s:
        (fila,) = await s.scalars(
            select(Auditoria).where(
                Auditoria.objeto_tipo == "noticia",
                Auditoria.despues["noticia_id"].astext == str(n.id),
            )
        )
    assert fila.despues["triaje"] is False and fila.despues["resultado"] == "propuestas"


async def test_shadow_survives_a_haiku_failure(modelos, modo):
    modo("sombra")
    modelos(haiku=RuntimeError("caído"), sonnet=_salida())
    n = await _noticia()
    conteo = await _detectar(n)
    assert "reintentar" not in conteo
    leida = await _leer(n)
    assert leida.estado == EstadoNoticia.detectada and leida.triaje_conflicto is None


async def test_shadow_keeps_the_verdict_when_sonnet_says_no(modelos, modo):
    modo("sombra")
    modelos(haiku=_salida(), sonnet={"es_conflicto": False})
    n = await _noticia()
    await _detectar(n)
    leida = await _leer(n)
    assert leida.estado == EstadoNoticia.sin_conflicto and leida.triaje_conflicto is True


async def test_active_negative_skips_sonnet(modelos, modo):
    modo("activo")
    llamadas = modelos(haiku={"es_conflicto": False}, sonnet=_salida())
    n = await _noticia()
    assert await _detectar(n) == {"triaje_descartadas": 1}
    assert llamadas["sonnet"] == []
    leida = await _leer(n)
    assert leida.estado == EstadoNoticia.sin_conflicto and leida.triaje_conflicto is False


async def test_active_positive_goes_to_sonnet(modelos, modo):
    modo("activo")
    modelos(haiku=_salida(), sonnet={"es_conflicto": False})
    n = await _noticia()
    await _detectar(n)
    leida = await _leer(n)
    assert leida.estado == EstadoNoticia.sin_conflicto and leida.triaje_conflicto is True


async def test_active_unvalidated_triage_falls_to_sonnet(modelos, modo):
    modo("activo")
    llamadas = modelos(haiku={"es_conflicto": True}, sonnet=_salida())
    n = await _noticia()
    await _detectar(n)
    assert len(llamadas["sonnet"]) == 1
    leida = await _leer(n)
    assert leida.estado == EstadoNoticia.detectada and leida.triaje_conflicto is None


async def test_active_transient_haiku_error_stops_like_today(modelos, modo):
    modo("activo")
    llamadas = modelos(haiku=TimeoutError(), sonnet=_salida())
    n = await _noticia()
    assert "reintentar" in await _detectar(n)
    assert llamadas["sonnet"] == []
    assert (await _leer(n)).estado == EstadoNoticia.nueva


async def test_triage_discards_do_not_spend_the_cap(modelos, modo, monkeypatch):
    modo("activo")
    monkeypatch.setattr(settings, "medios_max_ia_por_corrida", 1)
    modelos(haiku={"es_conflicto": False}, sonnet=_salida())
    notas = [await _noticia() for _ in range(3)]
    assert await _detectar(*notas) == {"triaje_descartadas": 3}
    for n in notas:
        assert (await _leer(n)).estado == EstadoNoticia.sin_conflicto


async def test_haiku_spend_is_labelled_triaje(modelos, modo):
    modo("sombra")
    llamadas = modelos(haiku={"es_conflicto": False}, sonnet=_salida())
    await _detectar(await _noticia())
    (h,) = llamadas["haiku"]
    assert h["agente"] == agent.AGENTE_TRIAJE == "medios_triaje"
    assert h["modelo"] == settings.medios_modelo_triaje
    assert h["cache_hasta"] == agent.CORTE_CACHE
    assert llamadas["sonnet"][0]["agente"] == agent.AGENTE


async def _con_triaje(estado, triaje) -> Noticia:
    n = await _noticia(titulo=f"Nota {uuid.uuid4().hex[:6]}")
    async with SessionLocal() as s:
        fila = await s.get(Noticia, n.id)
        fila.estado, fila.triaje_conflicto = estado, triaje
        await s.commit()
    return n


async def _reporte() -> dict:
    async with SessionLocal() as s:
        return await sombra.discrepancias(s, dias=7)


async def test_discrepancias_lists_lost_detections():
    antes = await _reporte()
    perdida = await _con_triaje(EstadoNoticia.detectada, False)
    bien = await _con_triaje(EstadoNoticia.detectada, True)
    sobrante = await _con_triaje(EstadoNoticia.sin_conflicto, True)
    r = await _reporte()
    assert r["evaluadas"] - antes["evaluadas"] == 3
    assert r["coinciden"] - antes["coinciden"] == 1
    perdidas = {p["id"] for p in r["perdidas"]}
    assert str(perdida.id) in perdidas and str(bien.id) not in perdidas
    assert {"id": str(perdida.id), "titulo": perdida.titulo, "estado": "detectada"} in r["perdidas"]
    assert str(sobrante.id) in {p["id"] for p in r["sobrantes"]}
    assert str(sobrante.id) not in perdidas


async def test_discrepancias_counts_notes_haiku_never_judged():
    antes = await _reporte()
    await _con_triaje(EstadoNoticia.sin_conflicto, None)
    await _con_triaje(EstadoNoticia.detectada, None)
    await _con_triaje(EstadoNoticia.nueva, None)  # never reached the model
    await _con_triaje(EstadoNoticia.detectada, True)
    r = await _reporte()
    assert r["sin_veredicto"] - antes["sin_veredicto"] == 2


async def test_active_permanent_haiku_error_falls_to_sonnet(modelos, modo):
    modo("activo")
    if not llm.PERMANENTES:
        pytest.skip("litellm not installed")
    error = llm.PERMANENTES[0].__new__(llm.PERMANENTES[0])
    llamadas = modelos(haiku=error, sonnet=_salida())
    n = await _noticia()
    await _detectar(n)
    assert len(llamadas["sonnet"]) == 1
    leida = await _leer(n)
    assert leida.estado == EstadoNoticia.detectada and leida.triaje_conflicto is None


async def test_active_unknown_haiku_model_falls_to_sonnet(modelos, modo):
    from litellm.exceptions import NotFoundError

    modo("activo")
    error = NotFoundError.__new__(NotFoundError)
    llamadas = modelos(haiku=error, sonnet=_salida())
    n = await _noticia()
    assert "reintentar" not in await _detectar(n)
    assert len(llamadas["sonnet"]) == 1
    assert (await _leer(n)).estado == EstadoNoticia.detectada


async def test_shadow_transient_sonnet_error_keeps_the_note_new(modelos, modo):
    modo("sombra")
    modelos(haiku=_salida(), sonnet=TimeoutError())
    n = await _noticia()
    assert "reintentar" in await _detectar(n)
    assert (await _leer(n)).estado == EstadoNoticia.nueva
