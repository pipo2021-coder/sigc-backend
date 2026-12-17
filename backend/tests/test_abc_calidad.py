import uuid
from datetime import UTC, date, datetime

import httpx
import pytest
from sqlalchemy import delete, insert

from app.core.config import settings
from app.core.db import SessionLocal
from app.integrations.abc import cliente
from app.models import ConsultaIntegracion, Evento, Propuesta
from app.models.abc import ReporteAbc
from app.models.base import Origen, Rol
from app.models.propuesta import EstadoPropuesta
from app.services import abc, bloqueos
from tests.conftest import login
from tests.test_bloqueos import _caso

_ids = iter(range(8_700_000, 8_800_000))
CONFIRMADO = datetime(2026, 11, 3, 15, 0, tzinfo=UTC)


def _mock(monkeypatch, handler, url="http://abc.test"):
    monkeypatch.setattr(settings, "abc_api_url", url)
    monkeypatch.setattr(settings, "abc_api_token", "secreto")
    llamadas = []

    def abrir(**kw):
        llamadas.append(kw)
        return httpx.AsyncClient(base_url=url, transport=httpx.MockTransport(handler))

    monkeypatch.setattr(cliente, "abrir", abrir)
    return llamadas


def _estado(valida=True, edad=412):
    body = {"session": {"valid": valida}, "data": {"ageSeconds": edad, "lastError": None}}
    return lambda r: httpx.Response(200, json=body)


async def _login(client, make_user):
    await login(client, (await make_user(Rol.analista)).email)


async def test_not_configured_makes_no_http_call(client, make_user, monkeypatch):
    def boom(r):
        raise AssertionError("no HTTP call expected")

    _mock(monkeypatch, boom, url="")
    await _login(client, make_user)
    d = (await client.get("/api/calidad/abc")).json()
    assert d["configurada"] is False
    assert d["sesion_valida"] is None and d["error"] is None


async def _lecturas(*filas) -> None:
    """Rows the scheduled reading left: (ok, error). B5-55: the card reads them, it calls nobody."""
    c = ConsultaIntegracion
    async with SessionLocal() as s:
        await s.execute(delete(c).where(c.sistema == "abc"))
        for ok, error in filas:
            await s.execute(
                insert(c).values(
                    sistema="abc", at=datetime.now(UTC), ok=ok, latencia_ms=1, error=error
                )
            )
        await s.commit()


def _nadie(r):
    raise AssertionError("no HTTP call expected")


async def test_expired_session(client, make_user, monkeypatch):
    llamadas = _mock(monkeypatch, _nadie)
    monkeypatch.setattr(settings, "abc_activo", True)
    await _lecturas((False, "La ABC respondió con la sesión inválida: la lectura se descartó."))
    await _login(client, make_user)
    d = (await client.get("/api/calidad/abc")).json()
    assert d["configurada"] is True
    assert d["sesion_valida"] is False
    assert llamadas == []


async def test_unreachable_is_200_with_error_and_no_token(client, make_user, monkeypatch):
    _mock(monkeypatch, _nadie)
    monkeypatch.setattr(settings, "abc_activo", True)
    await _lecturas((False, "AbcError: ABC no disponible en /api/status: ConnectError"))
    await _login(client, make_user)
    r = await client.get("/api/calidad/abc")
    assert r.status_code == 200
    assert r.json()["error"] == "No responde: no se pudo conectar."
    assert "secreto" not in r.text


async def test_no_live_call_and_reports_switch(client, make_user, monkeypatch):
    llamadas = _mock(monkeypatch, _nadie)
    monkeypatch.setattr(settings, "abc_activo", False)
    await _login(client, make_user)
    d = (await client.get("/api/calidad/abc")).json()
    assert llamadas == []
    assert d["activo"] is False and d["estado"] == "apagada"
    monkeypatch.setattr(settings, "abc_activo", True)
    assert (await client.get("/api/calidad/abc")).json()["activo"] is True


async def test_malformed_url_is_200_with_error(client, make_user, monkeypatch):
    monkeypatch.setattr(settings, "abc_api_url", "http://abc:notaport")
    monkeypatch.setattr(settings, "abc_api_token", "secreto")
    monkeypatch.setattr(settings, "abc_activo", True)
    await _lecturas()
    with pytest.raises(cliente.AbcError):  # what the scheduled reading meets every 10 minutes
        cliente.abrir()
    await _login(client, make_user)
    r = await client.get("/api/calidad/abc")
    assert r.status_code == 200
    assert r.json()["error"] == "ABC_API_URL no es una URL válida" and "secreto" not in r.text


async def test_requires_validar(client, make_user, monkeypatch):
    _mock(monkeypatch, _estado())
    await login(client, (await make_user(Rol.consulta)).email)
    assert (await client.get("/api/calidad/abc")).status_code == 403


async def _reporte(**kw):
    n = next(_ids)
    async with SessionLocal() as s:
        s.add(ReporteAbc(
            id_registro=n, lat=-17.0, lon=-65.0, fecha_registro=CONFIRMADO,
            visto_primero=CONFIRMADO, visto_ultimo=CONFIRMADO, **kw,
        ))  # fmt: skip
        await s.commit()


async def test_counts(client, institucion, make_user, monkeypatch):
    _mock(monkeypatch, _estado())
    await _login(client, make_user)
    antes = (await client.get("/api/calidad/abc")).json()
    await _reporte(evento_ids=[str(uuid.uuid4())])
    await _reporte()
    await _reporte(liberado_at=CONFIRMADO)
    async with SessionLocal() as s:
        for dueno in (institucion.id, uuid.uuid4()):  # rule 8: only the user's own count
            s.add(Propuesta(
                agente=abc.AGENTE, version_prompt=abc.PROMPT, objeto_tipo=abc.OBJETO_BLOQUEO,
                objeto_id=uuid.uuid4(), contenido={"institucion_id": str(dueno)},
                estado=EstadoPropuesta.pendiente,
            ))  # fmt: skip
        await s.commit()
    d = (await client.get("/api/calidad/abc")).json()
    assert d["activos"] - antes["activos"] == 2
    assert d["confirmados"] - antes["confirmados"] == 1
    assert d["pendientes"] - antes["pendientes"] == 1


async def _evento(institucion, caso=None, **kw):
    async with SessionLocal() as s:
        e = Evento(
            tipo_evento_id="bloqueo", estado="activo", institucion_id=institucion.id,
            origen=Origen.manual, inicio=CONFIRMADO, caso_id=caso and caso.id, **kw,
        )  # fmt: skip
        s.add(e)
        await s.commit()
        return e.id


async def test_vista_has_confirmado_abc(institucion):
    async with SessionLocal() as s:
        con = await s.get(Evento, await _evento(institucion, confirmado_abc_at=CONFIRMADO))
        sin = await s.get(Evento, await _evento(institucion))
        assert (await bloqueos.vista(s, con, date(2026, 11, 3)))["confirmado_abc"].startswith(
            "2026-11-03T11:00:00"
        )
        assert (await bloqueos.vista(s, sin, date(2026, 11, 3)))["confirmado_abc"] is None


async def test_case_file_events_have_confirmado_abc(client, institucion, make_user):
    await _login(client, make_user)
    caso = await _caso(institucion)
    await _evento(institucion, caso, confirmado_abc_at=CONFIRMADO)
    await _evento(institucion, caso)
    evs = (await client.get(f"/api/casos/{caso.id}")).json()["eventos"]
    assert sorted(str(e["confirmado_abc"])[:10] for e in evs) == ["2026-11-03", "None"]
