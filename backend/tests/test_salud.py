"""Health of the external integrations: one row per call, summarised per system (telemetry, no
audit). The test database is shared with every other test, so assertions stay on their own rows."""

from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import delete, func, insert, select

from app.core.config import settings
from app.core.db import SessionLocal
from app.models import ConsultaIntegracion
from app.services import salud


async def _fila(sistema: str) -> dict:
    async with SessionLocal() as s:
        return next(f for f in await salud.resumen(s) if f["sistema"] == sistema)


async def test_registrar_y_resumen(monkeypatch):
    monkeypatch.setattr(settings, "prisma_db_host", "prisma.test")
    salud.registrar("prisma", True, 120)
    salud.registrar("prisma", False, 50, "connect to postgresql://u:secreto@prisma.test failed")
    fila = await _fila("prisma")
    assert fila["estado"] == "con_error" and fila["latencia_ms"] == 50
    assert fila["consultas_24h"] >= 2 and fila["fallos_24h"] >= 1
    assert "secreto" not in fila["ultimo_error"]
    assert "postgresql://prisma.test" in fila["ultimo_error"]
    assert fila["etiqueta"] == "PRISMA (datos_poa)" and fila["configurado"] is True


async def test_estados_sin_filas(monkeypatch):
    async with SessionLocal() as s:
        c = ConsultaIntegracion
        await s.execute(delete(c).where(c.sistema == "core_rrhh"))
        await s.commit()
    monkeypatch.setattr(settings, "core_db_host", None)
    fila = await _fila("core_rrhh")
    assert fila["estado"] == "sin_configurar" and fila["ultima_consulta_at"] is None
    monkeypatch.setattr(settings, "core_db_host", "core.test")
    assert (await _fila("core_rrhh"))["estado"] == "sin_consultar"


async def test_resumen_borra_filas_viejas():
    limite = datetime.now(UTC) - salud.RETENCION
    async with SessionLocal() as s:
        await s.execute(
            insert(ConsultaIntegracion).values(
                sistema="abc", at=limite - timedelta(days=1), ok=True, latencia_ms=1
            )
        )
        # the newest row of a system is kept whatever its age (it says since when it is late)
        await s.execute(
            insert(ConsultaIntegracion).values(
                sistema="abc", at=datetime.now(UTC), ok=True, latencia_ms=1
            )
        )
        await s.commit()
        await salud.resumen(s)
        viejas = await s.scalar(
            select(func.count())
            .select_from(ConsultaIntegracion)
            .where(ConsultaIntegracion.sistema == "abc", ConsultaIntegracion.at < limite)
        )
    assert viejas == 0


async def test_medir_sync_y_async():
    with pytest.raises(RuntimeError):
        with salud.medir("simat_lectura"):
            raise RuntimeError("caído")
    async with salud.medir("simat_lectura"):
        pass
    with pytest.raises(FileNotFoundError):
        with salud.medir("minio", ok_si=(FileNotFoundError,)):
            raise FileNotFoundError("x")
    async with SessionLocal() as s:
        filas = (
            await s.scalars(
                select(ConsultaIntegracion)
                .where(ConsultaIntegracion.sistema.in_(("simat_lectura", "minio")))
                .order_by(ConsultaIntegracion.at)
            )
        ).all()
    assert [(f.sistema, f.ok) for f in filas][-3:] == [
        ("simat_lectura", False),
        ("simat_lectura", True),
        ("minio", True),
    ]
    # the row keeps the class, not the text of the error (it can carry a host or a user)
    assert filas[-3].error == "RuntimeError" and filas[-3].latencia_ms >= 0


def test_registrar_no_lanza(monkeypatch, caplog):
    def roto():
        raise RuntimeError("sin base")

    monkeypatch.setattr(salud, "_motor", roto)
    salud.registrar("abc", True, 1)
    assert "sin base" in caplog.text


def test_sistemas_en_orden():
    assert [s for s, _, _ in salud.SISTEMAS] == [
        "codice2", "codice_emapa", "codice_v2", "minio", "escaneos", "simat_lectura",
        "simat_envio", "simat_cola", "prisma", "core_rrhh", "modelo_ia", "embeddings", "medios",
        "abc", "abc_capas", "smtp", "whatsapp", "reporte_diario", "celery",
    ]  # fmt: skip


def test_permiso_ver_salud():
    from app.core.permissions import puede
    from app.models.base import Rol

    assert puede(Rol.admin, "ver_salud") and puede(Rol.analista, "ver_salud")
    assert not puede(Rol.entidad, "ver_salud") and not puede(Rol.pantalla, "ver_salud")


async def test_endpoint_lista_todos_los_sistemas(client, make_user):
    from app.models.base import Rol
    from tests.conftest import login

    assert (await client.get("/api/salud/integraciones")).status_code == 401
    await login(client, (await make_user(Rol.autoridad)).email)
    assert (await client.get("/api/salud/integraciones")).status_code == 403
    await client.post("/api/auth/logout")
    await login(client, (await make_user(Rol.analista)).email)
    r = await client.get("/api/salud/integraciones")
    assert r.status_code == 200
    # the model has one row per model called (B5-44): the rest keeps the order of SISTEMAS
    vistos = [f["sistema"].split(":")[0] for f in r.json()]
    assert list(dict.fromkeys(vistos)) == [s for s, _, _ in salud.SISTEMAS]
    claves = {
        "etiqueta", "configurado", "estado", "ultima_consulta_at", "latencia_ms",
        "ultimo_error", "consultas_24h", "fallos_24h", "parciales_24h", "detalle", "periodo_s",
        "mide",
    }  # fmt: skip
    assert claves <= set(r.json()[0])


async def _ultima(sistema: str) -> ConsultaIntegracion:
    async with SessionLocal() as s:
        return await s.scalar(
            select(ConsultaIntegracion)
            .where(ConsultaIntegracion.sistema == sistema)
            .order_by(ConsultaIntegracion.at.desc())
            .limit(1)
        )


async def test_connect_codice_registra_fallo(monkeypatch):
    from app.integrations.codice import connect_codice

    monkeypatch.setattr(settings, "codice_db_host", "127.0.0.1")
    monkeypatch.setattr(settings, "codice_db_port", 1)
    with pytest.raises(Exception):  # noqa: B017 — any pymysql connect error
        connect_codice("codice2")
    ultima = await _ultima("codice2")
    assert ultima.ok is False and "OperationalError" in ultima.error


async def test_whatsapp_registra(monkeypatch):
    import httpx

    from app.integrations.whatsapp import WhatsApp, WhatsAppError

    monkeypatch.setattr(settings, "evolution_api_url", "https://evo.test")
    monkeypatch.setattr(settings, "evolution_instance_name", "x")
    monkeypatch.setattr(settings, "evolution_api_key", "k")
    await WhatsApp(httpx.MockTransport(lambda _: httpx.Response(200, json={}))).enviar("591", "h")
    assert (await _ultima("whatsapp")).ok is True
    with pytest.raises(WhatsAppError):
        await WhatsApp(httpx.MockTransport(lambda _: httpx.Response(500))).enviar("591", "h")
    ultima = await _ultima("whatsapp")
    assert ultima.ok is False and "Evolution respondió 500" in ultima.error


async def test_medios_registra_corrida(monkeypatch):
    """`leer_todas` never raises: the row comes from the result (ok unless every source failed)."""
    import httpx

    from app.integrations.medios import lector
    from tests.test_medios_lector import AHORA, nueva_fuente, sin_pausa

    buena = await nueva_fuente()
    await nueva_fuente()
    monkeypatch.setattr(settings, "medios_activo", True)

    async def falsa(session, fuente, client, ahora, pausa):
        if fuente.id == buena.id:
            return 1
        raise httpx.ConnectError("caída")

    monkeypatch.setattr(lector, "leer_fuente", falsa)
    async with SessionLocal() as s, httpx.AsyncClient() as c:
        await lector.leer_todas(s, c, AHORA, sin_pausa)
    assert (await _ultima("medios")).ok is True

    async def todas_mal(*a):
        raise httpx.ConnectError("caída")

    monkeypatch.setattr(lector, "leer_fuente", todas_mal)
    async with SessionLocal() as s, httpx.AsyncClient() as c:
        await lector.leer_todas(s, c, AHORA, sin_pausa)
    ultima = await _ultima("medios")
    assert ultima.ok is False and ultima.error.startswith("todas las fuentes fallaron (")


async def test_minio_access_denied_es_error():
    """A missing key means the server answered; a denied read means the credentials are wrong."""
    from minio.error import S3Error

    from app.integrations.objetos import LectorObjetos

    class Cliente:
        def __init__(self, code):
            self.code = code

        def get_object(self, bucket, clave):
            raise S3Error(None, self.code, "denegado", "r", "id", "host")

    with pytest.raises(FileNotFoundError):
        LectorObjetos(Cliente("NoSuchKey")).leer_adjunto({"clave": "a/b.pdf"})
    assert (await _ultima("minio")).ok is True
    with pytest.raises(PermissionError):
        LectorObjetos(Cliente("AccessDenied")).leer_adjunto({"clave": "a/b.pdf"})
    assert (await _ultima("minio")).ok is False


def test_motor_tiene_connect_timeout():
    assert salud._motor().url.query.get("connect_timeout") == "3"


async def test_registrar_oculta_claves_api():
    salud.registrar("modelo_ia", False, 1, "Incorrect API key provided: sk-abc123def456ghi")
    ultima = await _ultima("modelo_ia")
    assert "abc123def456ghi" not in ultima.error and "sk-" in ultima.error
