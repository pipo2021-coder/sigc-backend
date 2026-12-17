"""Block 5 fixes of Integraciones (B5-31..45). The test database is shared: every test cleans and
reads only the rows of its own system."""

import smtplib
import uuid
from datetime import UTC, datetime, timedelta

import httpx
import pytest
from pydantic import BaseModel
from sqlalchemy import delete, insert, select

from app.core.config import settings
from app.core.db import SessionLocal
from app.models import ConsultaIntegracion
from app.services import salud

C = ConsultaIntegracion


async def _limpiar(*sistemas: str) -> None:
    async with SessionLocal() as s:
        for sistema in sistemas:
            await s.execute(delete(C).where(C.sistema.like(sistema)))
        await s.commit()


async def _poner(sistema: str, ok: bool = True, hace: timedelta = timedelta(0), error=None, ms=10):
    async with SessionLocal() as s:
        await s.execute(
            insert(C).values(
                sistema=sistema, at=datetime.now(UTC) - hace, ok=ok, latencia_ms=ms, error=error
            )
        )
        await s.commit()


async def _filas() -> list[dict]:
    async with SessionLocal() as s:
        return await salud.resumen(s)


async def _fila(sistema: str) -> dict:
    return next(f for f in await _filas() if f["sistema"] == sistema)


async def _ultima(sistema: str) -> ConsultaIntegracion:
    async with SessionLocal() as s:
        return await s.scalar(select(C).where(C.sistema == sistema).order_by(C.at.desc()).limit(1))


# --- B5-33 / B5-34: «Apagada» at once ------------------------------------------------------


async def test_switched_off_reads_apagada_whatever_its_last_row(monkeypatch):
    await _limpiar("medios", "abc")
    await _poner("medios", ok=True, error="5 de 35 fuentes no se pudieron leer")
    await _poner("abc", ok=False, hace=timedelta(hours=1), error="AbcError: ABC respondió 502")
    monkeypatch.setattr(settings, "medios_activo", False)
    monkeypatch.setattr(settings, "abc_api_url", "http://abc.test")
    monkeypatch.setattr(settings, "abc_activo", False)
    medios, abc = await _fila("medios"), await _fila("abc")
    assert medios["estado"] == abc["estado"] == "apagada"
    assert medios["configurado"] is False
    assert "apagad" in medios["detalle"] and "apagad" in abc["detalle"]
    # off: neither when it last ran nor how long it took (it would read «hace 20 días»)
    assert abc["ultima_consulta_at"] is None and medios["latencia_ms"] is None
    # an error of before it was switched off says nothing of now
    assert abc["ultimo_error"] is None and medios["ultimo_error"] is None


async def test_switched_off_without_rows_is_apagada_not_sin_configurar(monkeypatch):
    await _limpiar("medios")
    monkeypatch.setattr(settings, "medios_activo", False)
    assert (await _fila("medios"))["estado"] == "apagada"


async def test_not_configured_reads_sin_configurar_whatever_its_last_row(monkeypatch):
    await _limpiar("codice2")
    await _poner("codice2", ok=True, hace=timedelta(hours=48))
    monkeypatch.setattr(settings, "codice_db_host", None)
    assert (await _fila("codice2"))["estado"] == "sin_configurar"


async def test_simat_send_switched_off_reads_apagada(monkeypatch):
    await _limpiar("simat_envio")
    await _poner("simat_envio", ok=True)  # the daily conciliation connected
    monkeypatch.setattr(settings, "simat_escritura_host", "simat.test")
    monkeypatch.setattr(settings, "simat_envio_activo", False)
    fila = await _fila("simat_envio")
    assert fila["estado"] == "apagada" and "envío" in fila["detalle"]
    assert fila["ultima_consulta_at"] is not None  # the conciliation still calls it: kept
    # the daily conciliation still connects: if the SIMAT stops answering, the row says so
    await _poner("simat_envio", ok=False, error="OperationalError: (2003, 'x')")
    assert (await _fila("simat_envio"))["ultimo_error"] == "No responde: no se pudo conectar."
    await _limpiar("simat_envio")
    await _poner("simat_envio", ok=True)
    monkeypatch.setattr(settings, "simat_envio_activo", True)
    assert (await _fila("simat_envio"))["estado"] == "arriba"


# --- B5-36 / B5-43: «Atrasada» for scheduled readers, nothing asked of on-demand ones ------


async def test_scheduled_reader_that_stopped_reads_atrasada(monkeypatch):
    await _limpiar("codice2", "smtp")
    monkeypatch.setattr(settings, "codice_db_host", "codice.test")
    monkeypatch.setattr(settings, "codice_db_names", "codice2,codice_emapa")
    monkeypatch.setattr(settings, "codice_entidades", "codice2:1")
    monkeypatch.setattr(settings, "smtp_host", "smtp.test")
    await _poner("codice2", ok=True, hace=timedelta(hours=48))
    await _poner("smtp", ok=True, hace=timedelta(hours=48))
    codice, smtp = await _fila("codice2"), await _fila("smtp")
    assert codice["estado"] == "atrasada" and codice["periodo_s"] == 15 * 60
    assert smtp["estado"] == "arriba" and smtp["periodo_s"] is None  # only sent when needed
    await _poner("codice2", ok=True, hace=timedelta(minutes=20))
    assert (await _fila("codice2"))["estado"] == "arriba"  # within two periods


async def test_a_codice_base_no_task_reads_has_no_period(monkeypatch):
    monkeypatch.setattr(settings, "codice_db_host", "codice.test")
    monkeypatch.setattr(settings, "codice_db_names", "codice2,codice_emapa")
    monkeypatch.setattr(settings, "codice_entidades", "codice2:1")
    assert (await _fila("codice_emapa"))["periodo_s"] is None


async def test_periods_follow_the_beat(monkeypatch):
    monkeypatch.setattr(settings, "medios_leer_minuto", "*/15")
    assert salud.periodo("medios") == timedelta(minutes=15)
    monkeypatch.setattr(settings, "medios_leer_minuto", "5,35")
    assert salud.periodo("medios") == timedelta(minutes=30)
    monkeypatch.setattr(settings, "medios_leer_minuto", "7")
    assert salud.periodo("medios") == timedelta(hours=1)
    assert salud.periodo("abc") == timedelta(minutes=10)
    assert salud.periodo("prisma") == timedelta(days=1)
    assert salud.periodo("whatsapp") is None and salud.periodo("core_rrhh") is None
    assert salud.periodo("simat_lectura") == timedelta(days=1)  # `simat.extraer`, every night


async def test_whatsapp_needs_url_instance_and_key(monkeypatch):
    await _limpiar("whatsapp")
    monkeypatch.setattr(settings, "evolution_api_url", "https://evo.test")
    monkeypatch.setattr(settings, "evolution_instance_name", None)
    monkeypatch.setattr(settings, "evolution_api_key", None)
    assert (await _fila("whatsapp"))["estado"] == "sin_configurar"
    monkeypatch.setattr(settings, "evolution_instance_name", "x")
    monkeypatch.setattr(settings, "evolution_api_key", "k")
    assert (await _fila("whatsapp"))["estado"] == "sin_consultar"


# --- B5-37 / B5-38: partial runs apart from failures; what the time measures ---------------


async def test_partial_runs_are_not_failures(monkeypatch):
    await _limpiar("medios")
    monkeypatch.setattr(settings, "medios_activo", True)
    for _ in range(3):
        await _poner("medios", ok=True, error="5 de 35 fuentes no se pudieron leer", ms=183402)
    await _poner("medios", ok=True, ms=180000)
    fila = await _fila("medios")
    assert fila["estado"] == "arriba"
    assert (fila["consultas_24h"], fila["fallos_24h"], fila["parciales_24h"]) == (4, 0, 3)
    assert fila["mide"] == "corrida" and fila["latencia_ms"] == 180000


async def test_a_fixed_zero_is_not_a_latency(monkeypatch):
    await _limpiar("reporte_diario", "smtp")
    monkeypatch.setattr(settings, "smtp_host", "smtp.test")
    await _poner("reporte_diario", ok=True, ms=0)
    await _poner("smtp", ok=True, ms=412)
    reporte, smtp = await _fila("reporte_diario"), await _fila("smtp")
    assert reporte["mide"] is None and reporte["latencia_ms"] is None
    assert smtp["mide"] == "llamada" and smtp["latencia_ms"] == 412
    assert (await _fila("prisma"))["mide"] == "corrida"


# --- B5-39: the last error as a Spanish sentence -------------------------------------------


@pytest.mark.parametrize(
    "crudo, frase",
    [
        (
            'OperationalError: connection failed: connection to server at "10.1.2.3", port 5432 '
            "failed: Connection refused",
            "No responde: no se pudo conectar.",
        ),
        (
            "OperationalError: (2003, \"Can't connect to MySQL server on '10.1.2.3'\")",
            "No responde",
        ),
        ("ConnectError: [Errno -2] Name or service not known", "No responde"),
        ("TimeoutError: timed out", "Tiempo agotado"),
        ("ReadTimeout: The read operation timed out", "Tiempo agotado"),
        ("QueryCanceled: canceling statement due to statement timeout", "Tiempo agotado"),
        (
            "OperationalError: connection failed: FATAL: password authentication failed for user "
            '"sigc_ro"',
            "Credencial rechazada",
        ),
        ("OperationalError: (1045, \"Access denied for user 'codice2'@'10.0.0.9'\")", "Credencial"),
        ("AuthenticationError: Incorrect API key provided: sk-***", "Credencial rechazada"),
        ("SMTPAuthenticationError: (535, b'5.7.8 Error: authentication failed')", "Credencial"),
        ("PermissionError: [Errno 13] a/b.pdf", "Credencial rechazada"),
        (
            "SMTPRecipientsRefused: {'funcionaria.inventada@ejemplo.test': (550, b'no such user')}",
            "El servidor de correo rechazó al destinatario.",
        ),
        ("RateLimitError: litellm.RateLimitError: 429 Too Many Requests", "Límite de uso"),
        ("WhatsAppIncierto: Evolution respondió 503", "respondió con un error (503)"),
        ("AbcError: ABC respondió 502 en /api/status", "respondió con un error (502)"),
        ("UndefinedColumn: column d.asunto does not exist", "La consulta falló"),
        ("ProgrammingError: (1054, \"Unknown column 'x' in 'field list'\")", "La consulta falló"),
        ("InsufficientPrivilege: permission denied for table hoja_ruta", "Credencial rechazada"),
        ("OSError: S3Error: NoSuchBucket", "El depósito de archivos configurado no existe."),
        ("RuntimeError: ESCANEOS_SSH_HOSTKEY no está configurada (host key obligatoria)", "config"),
        ("KeyError: 'x'", "Falló la consulta"),
    ],
)
def test_driver_errors_become_a_spanish_sentence(crudo, frase):
    dicho = salud.frase_error(crudo)
    assert frase in dicho
    # nothing of the raw text: no address, database user, e-mail or English of the driver
    for resto in ("10.1.2.3", "sigc_ro", "codice2", "ejemplo.test", "Error:", "sk-", "failed"):
        assert resto not in dicho


@pytest.mark.parametrize(
    "propio",
    [
        "5 de 35 fuentes no se pudieron leer",
        "todas las fuentes fallaron (35)",
        "2 autoridades sin reporte hoy",
        "La ABC respondió con datos vencidos: la lectura se descartó.",
    ],
)
def test_sentences_the_sigc_wrote_stay_as_they_are(propio):
    assert salud.frase_error(propio) == propio


def test_no_error_no_sentence():
    assert salud.frase_error(None) is None


async def test_the_screen_gets_the_sentence_and_the_log_the_detail(monkeypatch, caplog):
    await _limpiar("prisma")
    monkeypatch.setattr(settings, "prisma_db_host", "prisma.test")
    crudo = 'OperationalError: connection to server at "10.9.8.7" failed: Connection refused'
    with caplog.at_level("WARNING", logger="sigc.salud"):
        salud.registrar("prisma", False, 50, crudo)
    fila = await _fila("prisma")
    assert fila["ultimo_error"] == "No responde: no se pudo conectar."
    assert "10.9.8.7" in caplog.text and "prisma" in caplog.text


# --- B5-31: MinIO ------------------------------------------------------------------------


async def test_minio_wrong_bucket_is_an_error_not_a_missing_file():
    from minio.error import S3Error

    from app.integrations.objetos import LectorObjetos

    class Cliente:
        def get_object(self, bucket, clave):
            raise S3Error(
                None, "NoSuchBucket", "The specified bucket does not exist", "r", "i", "h"
            )

    await _limpiar("minio")
    with pytest.raises(FileNotFoundError):  # the reader's contract does not change
        LectorObjetos(Cliente()).leer_adjunto({"clave": "a/b.pdf"})
    ultima = await _ultima("minio")
    assert ultima.ok is False and ultima.error == "_SinBucket: depósito inexistente"


# --- B5-32: ABC --------------------------------------------------------------------------


def _abc(status, eventos=None):
    def handler(req):
        if req.url.path == "/api/status":
            return httpx.Response(200, json=status)
        return httpx.Response(200, json=eventos if eventos is not None else [])

    return httpx.AsyncClient(base_url="http://abc.test", transport=httpx.MockTransport(handler))


@pytest.mark.parametrize(
    "status, eventos",
    [
        ({"session": {"valid": False}, "data": {"ageSeconds": 10}}, []),  # session lost
        ({"session": {"valid": True}, "data": {"ageSeconds": 999999}}, []),  # stale data
        ({"session": {"valid": True}, "data": {"ageSeconds": None}}, []),
        (["otra forma"], []),
        ({"session": {"valid": True}, "data": {"ageSeconds": 10}}, {"no": "lista"}),
    ],
)
async def test_abc_answer_the_sigc_discards_is_not_arriba(monkeypatch, status, eventos):
    from app.core.dates import ahora
    from app.services import abc

    await _limpiar("abc")
    monkeypatch.setattr(settings, "abc_activo", True)
    monkeypatch.setattr(settings, "abc_api_url", "http://abc.test")
    async with SessionLocal() as s:
        out = await abc.leer(s, _abc(status, eventos), ahora())
    assert out["omitido"]
    ultima = await _ultima("abc")
    assert ultima.ok is False and ultima.error
    assert (await _fila("abc"))["estado"] == "con_error"


# --- B5-35: a query that fails after a good connection ---------------------------------------


async def test_codice_query_failure_leaves_a_row(monkeypatch):
    import pymysql

    from app.integrations import codice

    class Base:
        db = "codice2"

    def rota(self, query, args=None):
        raise pymysql.err.ProgrammingError(1054, "Unknown column 'x' in 'field list'")

    await _limpiar("codice2")
    monkeypatch.setattr(pymysql.cursors.DictCursor, "execute", rota)
    cur = codice.CursorSoloLectura.__new__(codice.CursorSoloLectura)
    cur.connection = Base()
    with pytest.raises(pymysql.err.ProgrammingError):
        cur.execute("SELECT id FROM nurs WHERE id = %s", (1,))
    ultima = await _ultima("codice2")
    # the class and the server's code, never the server's text (it can carry values)
    assert ultima.ok is False and ultima.error == "ProgrammingError: (1054)"
    assert salud.frase_error(ultima.error).startswith("La consulta falló")
    await _limpiar("codice2")
    with pytest.raises(ValueError, match="Consulta no permitida"):
        cur.execute("SELECT password FROM users")  # the guard is ours, not an outage
    assert await _ultima("codice2") is None


async def test_codice_v2_query_failure_leaves_a_row(monkeypatch):
    import psycopg

    from app.integrations import codice

    original = psycopg.Cursor.execute

    def rota(self, query, params=None, **kw):
        if isinstance(self, codice.CursorV2):
            raise psycopg.errors.UndefinedColumn("column h.x does not exist")
        return original(self, query, params, **kw)  # `registrar` writes through psycopg too

    await _limpiar("codice_v2")
    monkeypatch.setattr(psycopg.Cursor, "execute", rota)
    cur = codice.CursorV2.__new__(codice.CursorV2)
    with pytest.raises(psycopg.errors.UndefinedColumn):
        cur.execute("SELECT h.codigo_hr FROM hoja_ruta h WHERE h.id_hr = %s", (1,))
    ultima = await _ultima("codice_v2")
    assert ultima.ok is False and ultima.error == "UndefinedColumn: sqlstate 42703"
    assert salud.frase_error(ultima.error).startswith("La consulta falló")


async def test_a_bad_value_is_not_an_outage_and_is_never_stored(monkeypatch):
    """A parameter the database refuses (`invalid input syntax for type bigint: "x"`) says
    nothing of the source, and its text carries the value."""
    import psycopg
    import pymysql

    from app.integrations import codice

    original = psycopg.Cursor.execute

    def pg(self, query, params=None, **kw):
        if isinstance(self, codice.CursorV2):
            raise psycopg.errors.InvalidTextRepresentation(
                'invalid input syntax for type bigint: "valor-secreto"'
            )
        return original(self, query, params, **kw)

    def mysql(self, query, args=None):
        raise pymysql.err.DataError(1366, "Incorrect integer value: 'valor-secreto' for column")

    class Base:
        db = "codice2"

    await _limpiar("codice_v2", "codice2")
    monkeypatch.setattr(psycopg.Cursor, "execute", pg)
    monkeypatch.setattr(pymysql.cursors.DictCursor, "execute", mysql)
    dos = codice.CursorV2.__new__(codice.CursorV2)
    with pytest.raises(psycopg.DataError):
        dos.execute("SELECT h.codigo_hr FROM hoja_ruta h WHERE h.id_hr = %s", ("valor-secreto",))
    v1 = codice.CursorSoloLectura.__new__(codice.CursorSoloLectura)
    v1.connection = Base()
    with pytest.raises(pymysql.err.DataError):
        v1.execute("SELECT id FROM nurs WHERE id = %s", ("valor-secreto",))
    assert await _ultima("codice_v2") is None and await _ultima("codice2") is None


async def test_a_timeout_is_stored_by_its_class_and_reads_as_a_timeout(monkeypatch):
    import psycopg
    import pymysql

    from app.integrations import codice

    original = psycopg.Cursor.execute

    def pg(self, query, params=None, **kw):
        if isinstance(self, codice.CursorV2):
            raise psycopg.errors.QueryCanceled("canceling statement due to statement timeout")
        return original(self, query, params, **kw)

    def mysql(self, query, args=None):
        raise pymysql.err.OperationalError(2013, "Lost connection to MySQL server during query")

    class Base:
        db = "codice2"

    await _limpiar("codice_v2", "codice2")
    monkeypatch.setattr(psycopg.Cursor, "execute", pg)
    monkeypatch.setattr(pymysql.cursors.DictCursor, "execute", mysql)
    with pytest.raises(psycopg.errors.QueryCanceled):
        codice.CursorV2.__new__(codice.CursorV2).execute("SELECT id_hr FROM hoja_ruta")
    v1 = codice.CursorSoloLectura.__new__(codice.CursorSoloLectura)
    v1.connection = Base()
    with pytest.raises(pymysql.err.OperationalError):
        v1.execute("SELECT id FROM nurs")
    dos, uno = await _ultima("codice_v2"), await _ultima("codice2")
    assert dos.error == "QueryCanceled: sqlstate 57014" and uno.error == "OperationalError: (2013)"
    assert salud.frase_error(dos.error) == salud.frase_error(uno.error)
    assert salud.frase_error(uno.error) == "Tiempo agotado: no respondió a tiempo."


async def test_core_query_failure_leaves_a_row(monkeypatch):
    import asyncpg

    from app.integrations import core_rrhh

    class Conn:
        async def fetch(self, sql, **kw):
            raise asyncpg.UndefinedColumnError("column c.nombre does not exist")

        async def close(self):
            pass

    async def conectar():
        return Conn()

    await _limpiar("core_rrhh")
    monkeypatch.setattr(core_rrhh, "_conectar", conectar)
    with pytest.raises(asyncpg.UndefinedColumnError):
        await core_rrhh.leer_titulares()
    with pytest.raises(asyncpg.UndefinedColumnError):
        await core_rrhh.leer_estructura()
    ultima = await _ultima("core_rrhh")
    assert ultima.ok is False and ultima.error == "UndefinedColumnError: sqlstate 42703"


def test_codice_reads_have_a_time_limit(monkeypatch):
    import psycopg
    import pymysql

    from app.integrations import codice

    visto = {}

    def falso_mysql(**kw):
        visto["v1"] = kw
        raise pymysql.err.OperationalError(2003, "x")

    def falso_pg(**kw):
        visto["v2"] = kw
        raise psycopg.OperationalError("x")

    monkeypatch.setattr(salud, "registrar", lambda *a, **k: None)
    monkeypatch.setattr(settings, "codice_db_host", "codice.test")
    monkeypatch.setattr(settings, "codice_v2_db_host", "v2.test")
    monkeypatch.setattr(pymysql, "connect", falso_mysql)
    monkeypatch.setattr(psycopg, "connect", falso_pg)
    with pytest.raises(pymysql.err.OperationalError):
        codice.connect_codice("codice2")
    with pytest.raises(psycopg.OperationalError):
        codice.connect_codice(codice.FUENTE_V2)
    assert visto["v1"]["read_timeout"] == codice.LIMITE_LECTURA_S
    assert f"statement_timeout={codice.LIMITE_LECTURA_S * 1000}" in visto["v2"]["options"]


# --- B5-40: SMTP ---------------------------------------------------------------------------


class _SmtpRechaza:
    def __init__(self, *a, **k):
        pass

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def starttls(self, **k):
        pass

    def login(self, *a):
        pass

    def send_message(self, msg):
        raise smtplib.SMTPRecipientsRefused({msg["To"]: (550, b"no such user")})


async def test_a_refused_recipient_is_not_a_mail_outage(make_user, monkeypatch):
    from app.models import Usuario
    from app.models.base import Rol
    from app.services.invitaciones import crear_invitacion

    await _limpiar("smtp")
    monkeypatch.setattr(settings, "smtp_host", "smtp.test")
    user = await make_user(Rol.analista)
    async with SessionLocal() as s:
        with pytest.raises(smtplib.SMTPRecipientsRefused):
            await crear_invitacion(s, await s.get(Usuario, user.id), smtp=_SmtpRechaza)
    ultima = await _ultima("smtp")
    assert ultima.ok is True  # the server answered; the address is the problem
    assert (await _fila("smtp"))["estado"] == "arriba"


# --- B5-41: scans --------------------------------------------------------------------------


async def test_scans_are_configured_only_with_their_key_file(monkeypatch, tmp_path):
    await _limpiar("escaneos")
    monkeypatch.setattr(settings, "escaneos_ssh_host", "scanner.test")
    monkeypatch.setattr(settings, "escaneos_ssh_key", str(tmp_path / "no_esta"))
    assert (await _fila("escaneos"))["estado"] == "sin_configurar"
    llave = tmp_path / "escaneos_key"
    llave.write_text("x")
    monkeypatch.setattr(settings, "escaneos_ssh_key", str(llave))
    assert (await _fila("escaneos"))["estado"] == "sin_consultar"


async def test_a_scans_configuration_error_leaves_a_row(monkeypatch):
    from app.integrations import escaneos

    await _limpiar("escaneos")
    monkeypatch.setattr(settings, "escaneos_ssh_hostkey", "  ")
    with pytest.raises(RuntimeError):
        escaneos._conectar()
    ultima = await _ultima("escaneos")
    assert ultima.ok is False and ultima.error == "RuntimeError: configuración"


# --- B5-44: one row per model --------------------------------------------------------------


async def test_each_model_has_its_row(monkeypatch):
    await _limpiar("modelo_ia%")
    await _poner("modelo_ia:anthropic/claude-sonnet-5-5", ok=True)
    await _poner("modelo_ia:anthropic/claude-haiku-5-5", ok=False, error="RateLimitError: 429")
    filas = [f for f in await _filas() if f["sistema"].startswith("modelo_ia")]
    por_clave = {f["sistema"]: f for f in filas}
    assert por_clave["modelo_ia:anthropic/claude-sonnet-5-5"]["estado"] == "arriba"
    haiku = por_clave["modelo_ia:anthropic/claude-haiku-5-5"]
    assert haiku["estado"] == "con_error" and "claude-haiku-5-5" in haiku["etiqueta"]
    assert "modelo_ia" not in por_clave  # the generic row only stands in when nothing was called
    todas = [f["sistema"] for f in await _filas()]
    assert todas.index(filas[0]["sistema"]) == todas.index("core_rrhh") + 1  # same place as before


async def test_without_calls_the_model_row_is_one(monkeypatch):
    await _limpiar("modelo_ia%")
    filas = [f for f in await _filas() if f["sistema"].startswith("modelo_ia")]
    assert [f["sistema"] for f in filas] == ["modelo_ia"]
    assert filas[0]["estado"] == "sin_consultar"


async def test_model_rows_say_which_agents_are_off(monkeypatch):
    await _limpiar("modelo_ia%")
    monkeypatch.setattr(settings, "recomendador_activo", False)
    monkeypatch.setattr(settings, "consultor_activo", True)
    monkeypatch.setattr(settings, "riesgo_activo", False)
    detalle = (await _fila("modelo_ia"))["detalle"]
    assert "recomendador" in detalle and "riesgo" in detalle and "consultor" not in detalle


async def test_the_model_call_is_recorded_under_its_model(monkeypatch):
    import litellm

    from app.agents import llm

    async def falla(**kw):
        raise RuntimeError("sin red")

    await _limpiar("modelo_ia%")
    monkeypatch.setattr(litellm, "acompletion", falla)

    class Nada(BaseModel):
        x: int = 0

    with pytest.raises(Exception):  # noqa: B017 — whatever completar_json makes of it
        await llm.completar_json("s", "u", Nada, modelo="anthropic/claude-haiku-5-5")
    assert (await _ultima("modelo_ia:anthropic/claude-haiku-5-5")).ok is False


# --- B5-45: the SIMAT queue and the scheduled tasks ----------------------------------------


async def test_the_scheduled_tasks_have_a_heartbeat_row():
    from app.workers import salud_tasks
    from app.workers.celery_app import celery_app

    await _limpiar("celery")
    assert (await _fila("celery"))["estado"] == "sin_consultar"
    salud_tasks.latido()
    fila = await _fila("celery")
    assert fila["estado"] == "arriba" and fila["periodo_s"] == 5 * 60 and fila["mide"] is None
    await _limpiar("celery")
    await _poner("celery", ok=True, hace=timedelta(minutes=11))
    assert (await _fila("celery"))["estado"] == "atrasada"
    assert "salud.latido" in {v["task"] for v in celery_app.conf.beat_schedule.values()}
    assert "app.workers.salud_tasks" in celery_app.conf.include


async def test_the_simat_queue_has_a_row(monkeypatch):
    import uuid

    from app.models import SyncSimat
    from app.models.sync import EstadoSync

    monkeypatch.setattr(settings, "simat_escritura_host", "simat.test")
    monkeypatch.setattr(settings, "simat_envio_activo", True)
    async with SessionLocal() as s:
        await s.execute(delete(SyncSimat).where(SyncSimat.objeto_tipo == "prueba_b5"))
        antes = (await _fila("simat_cola"))["cola"]
        vieja = datetime.now(UTC) - timedelta(hours=3)
        for estado, creado in (
            (EstadoSync.pendiente, vieja),
            (EstadoSync.pendiente, datetime.now(UTC)),
            (EstadoSync.error, vieja),
            (EstadoSync.enviado, vieja),
            (EstadoSync.base, vieja),
        ):
            s.add(
                SyncSimat(
                    objeto_tipo="prueba_b5", objeto_id=uuid.uuid4(), operacion="insert",
                    payload={}, estado=estado, created_at=creado,
                )
            )  # fmt: skip
        await s.commit()
    try:
        fila = await _fila("simat_cola")
        cola = fila["cola"]
        assert cola["pendientes"] == antes["pendientes"] + 2
        assert cola["con_error"] == antes["con_error"] + 1
        assert cola["mas_antigua_at"] is not None
        assert fila["estado"] == "atrasada"  # something has waited more than two sending rounds
        assert "pendiente" in fila["detalle"] and "con error" in fila["detalle"]
        assert fila["consultas_24h"] is None and fila["ultima_consulta_at"] is None
        monkeypatch.setattr(settings, "simat_envio_activo", False)
        apagada = await _fila("simat_cola")
        assert apagada["estado"] == "apagada" and "en cola" in apagada["detalle"]
    finally:
        async with SessionLocal() as s:
            await s.execute(delete(SyncSimat).where(SyncSimat.objeto_tipo == "prueba_b5"))
            await s.commit()


async def test_rows_in_error_show_on_the_simat_send_row(monkeypatch):
    import uuid

    from app.models import SyncSimat
    from app.models.sync import EstadoSync

    await _limpiar("simat_envio")
    await _poner("simat_envio", ok=True)
    monkeypatch.setattr(settings, "simat_escritura_host", "simat.test")
    monkeypatch.setattr(settings, "simat_envio_activo", True)
    async with SessionLocal() as s:
        s.add(
            SyncSimat(
                objeto_tipo="prueba_b5", objeto_id=uuid.uuid4(), operacion="insert", payload={},
                estado=EstadoSync.error,
            )
        )  # fmt: skip
        await s.commit()
    try:
        fila = await _fila("simat_envio")
        assert fila["estado"] == "parcial" and "con error" in fila["detalle"]
    finally:
        async with SessionLocal() as s:
            await s.execute(delete(SyncSimat).where(SyncSimat.objeto_tipo == "prueba_b5"))
            await s.commit()


# --- B5-04 in Integraciones: PRISMA answered, with a load that came short ---------------------


async def test_prisma_row_is_partial_when_the_last_load_was_incomplete(monkeypatch):
    from sqlalchemy import delete as borrar

    from app.models.auditoria import Auditoria

    await _limpiar("prisma")
    monkeypatch.setattr(settings, "prisma_db_host", "prisma.test")
    await _poner("prisma", ok=True, ms=96250)
    async with SessionLocal() as s:
        carga = Auditoria(
            objeto_tipo="proyecto", accion="carga",
            despues={"incompleta": True, "leidos": 50, "vigentes": 69, "aviso": "Carga incompleta"},
        )  # fmt: skip
        s.add(carga)
        await s.commit()
    try:
        fila = await _fila("prisma")
        assert fila["estado"] == "parcial"
        assert fila["detalle"] == "La última carga de PRISMA llegó incompleta: 50 de 69 proyectos."
    finally:
        async with SessionLocal() as s:
            await s.execute(borrar(Auditoria).where(Auditoria.id == carga.id))
            await s.commit()
    await _poner("prisma", ok=False, error="OperationalError: (2003, 'x')")
    assert (await _fila("prisma"))["estado"] == "con_error"  # a failure is still a failure


# --- B5-23 in Integraciones: the nightly extraction of the SIMAT -------------------------------


async def test_simat_reading_says_when_the_last_extraction_failed(monkeypatch):
    from sqlalchemy import delete as borrar

    from app.integrations.simat.extract import CARGA_FALLIDA
    from app.models.auditoria import Auditoria

    await _limpiar("simat_lectura")
    monkeypatch.setattr(settings, "simat_db_host", "simat.test")
    await _poner("simat_lectura", ok=True, hace=timedelta(days=3))
    assert (await _fila("simat_lectura"))["estado"] == "atrasada"  # it has a nightly task now
    await _poner("simat_lectura", ok=True)
    assert (await _fila("simat_lectura"))["estado"] == "arriba"
    async with SessionLocal() as s:
        fallo = Auditoria(
            objeto_tipo="staging_simat_caso", accion=CARGA_FALLIDA, despues={"error": "x"}
        )
        s.add(fallo)
        await s.commit()
    try:
        fila = await _fila("simat_lectura")
        assert fila["estado"] == "parcial"
        assert fila["detalle"].startswith("La última lectura del SIMAT falló")
        assert "se conserva la copia anterior" in fila["detalle"]
    finally:
        async with SessionLocal() as s:
            await s.execute(borrar(Auditoria).where(Auditoria.id == fallo.id))
            await s.commit()


# --- review of B5-31..58 -----------------------------------------------------------------------


async def test_a_reader_that_stopped_long_ago_is_still_atrasada(monkeypatch):
    """Rows are pruned after 7 days; with all of them gone the row read «Sin consultar» and left
    the «N atrasadas» of the summary. The last row of each system is kept."""
    await _limpiar("codice2")
    monkeypatch.setattr(settings, "codice_db_host", "codice.test")
    monkeypatch.setattr(settings, "codice_db_names", "codice2,codice_emapa")
    monkeypatch.setattr(settings, "codice_entidades", "codice2:1")
    await _poner("codice2", ok=True, hace=timedelta(days=12))
    await _poner("codice2", ok=True, hace=timedelta(days=9))
    for _ in range(2):  # the first call prunes, the second reads what is left
        fila = await _fila("codice2")
    assert fila["estado"] == "atrasada" and fila["ultima_consulta_at"] is not None
    async with SessionLocal() as s:
        quedan = (await s.scalars(select(C).where(C.sistema == "codice2"))).all()
    assert len(quedan) == 1 and datetime.now(UTC) - quedan[0].at < timedelta(days=10)


CRUDOS = [
    'OperationalError: connection failed: connection to server at "10.1.2.3", port 5432 failed: '
    'FATAL: password authentication failed for user "sigc_ro"',
    'OperationalError: connection failed: connection to server at "10.1.2.3", port 5432 failed: '
    "Connection refused",
    "OperationalError: (1045, \"Access denied for user 'codice2'@'10.1.2.3' (using password)\")",
    "OperationalError: (2003, \"Can't connect to MySQL server on '10.1.2.3' (timed out)\")",
    'InvalidPasswordError: password authentication failed for user "sigc_ro"',
    "ConnectionRefusedError: [Errno 111] Connect call failed ('10.1.2.3', 5432)",
    "SMTPRecipientsRefused: {'funcionaria.inventada@ejemplo.test': (550, b'no such user')}",
    "S3Error: S3 operation failed; code: AccessDenied, host_id: 10.1.2.3, bucket_name: codice-v2",
    "AuthenticationException: Authentication failed for sigc_lector@10.1.2.3",
]


@pytest.mark.parametrize("crudo", CRUDOS)
def test_the_row_keeps_the_class_and_a_code_never_host_or_user(crudo):
    """Point 7: what goes to `consulta_integracion.error` for a failed connection."""
    guardado = salud.sin_detalle(crudo)
    assert guardado.split(":")[0] == crudo.split(":")[0]  # the class
    for resto in ("10.1.2.3", "sigc_ro", "codice2", "ejemplo.test", "sigc_lector", "codice-v2"):
        assert resto not in guardado
    assert len(guardado) < 60
    # and the screen says the same as it would of the raw text
    assert salud.frase_error(guardado) == salud.frase_error(crudo)
    assert salud.sin_detalle(guardado) == guardado  # what is already stored stays


@pytest.mark.parametrize(
    "propio",
    [
        "5 de 35 fuentes no se pudieron leer: Diario Inventado",
        "La ABC respondió con datos vencidos: la lectura se descartó.",
        "ABC_API_URL no es una URL válida",
        "AbcError: ABC respondió 502 en /api/status",
        "WhatsAppError: Evolution respondió 500",
        "ProgrammingError: (1054)",
        "QueryCanceled: sqlstate 57014",
    ],
)
def test_what_the_sigc_wrote_is_stored_as_it_is(propio):
    assert salud.sin_detalle(propio) == propio


async def test_registrar_stores_no_host_or_user_and_logs_the_detail(caplog):
    await _limpiar("core_rrhh")
    crudo = 'InvalidPasswordError: password authentication failed for user "sigc_ro" at 10.9.8.7'
    with caplog.at_level("WARNING", logger="sigc.salud"):
        salud.registrar("core_rrhh", False, 12, crudo)
    ultima = await _ultima("core_rrhh")
    assert ultima.error == "InvalidPasswordError: credencial rechazada"
    assert "sigc_ro" in caplog.text and "10.9.8.7" in caplog.text  # the detail is in the log


@pytest.mark.parametrize(
    "guardado, frase",
    [
        ("TimeoutError", "Tiempo agotado: no respondió a tiempo."),  # asyncio, no text
        ("OperationalError: sin conexión", "No responde: no se pudo conectar."),
        ("AdminShutdown: sqlstate 08006", "No responde: no se pudo conectar."),
        ("OperationalError: (2006)", "No responde: no se pudo conectar."),
        ("KeyError", "Falló la consulta. En el registro del servidor queda el tipo de error."),
    ],
)
def test_bare_classes_and_lost_connections_read_in_words(guardado, frase):
    assert salud.frase_error(guardado) == frase


async def test_a_lost_connection_during_a_query_is_stored_as_such(monkeypatch):
    import psycopg

    from app.integrations import codice

    original = psycopg.Cursor.execute

    def pg(self, query, params=None, **kw):
        if isinstance(self, codice.CursorV2):
            raise psycopg.OperationalError("server closed the connection unexpectedly")
        return original(self, query, params, **kw)

    await _limpiar("codice_v2")
    monkeypatch.setattr(psycopg.Cursor, "execute", pg)
    with pytest.raises(psycopg.OperationalError):
        codice.CursorV2.__new__(codice.CursorV2).execute("SELECT id_hr FROM hoja_ruta")
    assert (await _ultima("codice_v2")).error == "OperationalError: sin conexión"


# --- point 8: a bad header is not a mail outage -----------------------------------------------


async def test_a_message_that_cannot_be_built_is_not_a_mail_outage(institucion, monkeypatch):
    from app.services import notificaciones
    from tests.conftest import SmtpFalso
    from tests.test_notificaciones import _alerta

    def malo(*a, **k):
        raise ValueError("Header values may not contain linefeed or carriage return characters")

    await _alerta(institucion)
    await _limpiar("smtp")
    monkeypatch.setattr(settings, "smtp_host", "smtp.sigc.test")
    monkeypatch.setattr(notificaciones, "_mensaje", malo)
    async with SessionLocal() as s:
        await notificaciones.enviar_pendientes(s, smtp=SmtpFalso)
    assert await _ultima("smtp") is None  # the mail server was never the problem


# --- point 9: one row per ABC reading -----------------------------------------------------------


async def _filas_abc() -> list:
    async with SessionLocal() as s:
        return list(await s.scalars(select(C).where(C.sistema == "abc").order_by(C.id)))


async def test_one_abc_reading_is_one_row(monkeypatch):
    from app.core.dates import ahora
    from app.services import abc

    monkeypatch.setattr(settings, "abc_activo", True)
    monkeypatch.setattr(settings, "abc_api_url", "http://abc.test")
    await _limpiar("abc")
    async with SessionLocal() as s:
        await abc.leer(s, _abc({"session": {"valid": False}, "data": {"ageSeconds": 10}}), ahora())
    filas = await _filas_abc()
    assert [f.ok for f in filas] == [False]  # not an ok for the call plus a failure for the use
    assert "sesión inválida" in filas[0].error
    await _limpiar("abc")
    async with SessionLocal() as s:
        await abc.leer(s, _abc({"session": {"valid": True}, "data": {"ageSeconds": 10}}), ahora())
    filas = await _filas_abc()
    assert [(f.ok, f.error) for f in filas] == [(True, None)]
    async with SessionLocal() as s:
        buena = (await salud.estado_de(s, "abc"))["ultima_buena_at"]
    assert buena == filas[0].at  # the last usable reading, for the Calidad card


# --- point 10: what the screen says in three odd cases ----------------------------------------


async def test_prisma_incomplete_load_without_counts_says_no_none(monkeypatch):
    from sqlalchemy import delete as borrar

    from app.models.auditoria import Auditoria

    await _limpiar("prisma")
    monkeypatch.setattr(settings, "prisma_db_host", "prisma.test")
    await _poner("prisma", ok=True)
    async with SessionLocal() as s:  # a load from before B5-04: only the warning text
        carga = Auditoria(objeto_tipo="proyecto", accion="carga", despues={"aviso": "Incompleta"})
        s.add(carga)
        await s.commit()
    try:
        fila = await _fila("prisma")
        assert fila["estado"] == "parcial"
        assert fila["detalle"] == "La última carga de PRISMA llegó incompleta."
    finally:
        async with SessionLocal() as s:
            await s.execute(borrar(Auditoria).where(Auditoria.id == carga.id))
            await s.commit()


async def test_a_model_no_longer_configured_does_not_count(monkeypatch):
    await _limpiar("modelo_ia%")
    monkeypatch.setattr(settings, "llm_model", "anthropic/claude-sonnet-5-5")
    monkeypatch.setattr(settings, "medios_modelo_triaje", "anthropic/claude-haiku-5-5")
    await _poner("modelo_ia:anthropic/claude-sonnet-5-5", ok=True)
    await _poner("modelo_ia:openai/gpt-viejo", ok=False, error="RateLimitError: límite de uso")
    filas = {f["sistema"]: f for f in await _filas() if f["sistema"].startswith("modelo_ia")}
    viejo = filas["modelo_ia:openai/gpt-viejo"]
    assert viejo["estado"] == "sin_configurar" and viejo["ultimo_error"] is None
    assert "ya no está configurado" in viejo["detalle"]
    assert filas["modelo_ia:anthropic/claude-sonnet-5-5"]["estado"] == "arriba"


async def test_medios_without_sources_switched_on_says_so(monkeypatch):
    import httpx as _httpx
    from sqlalchemy import update

    from app.integrations.medios import lector
    from app.models import FuenteMedio
    from tests.test_medios_lector import AHORA, sin_pausa

    await _limpiar("medios")
    monkeypatch.setattr(settings, "medios_activo", True)
    async with SessionLocal() as s:
        activas = list(await s.scalars(select(FuenteMedio.id).where(FuenteMedio.activa)))
        await s.execute(update(FuenteMedio).values(activa=False))
        await s.commit()
    try:
        async with SessionLocal() as s, _httpx.AsyncClient() as c:
            await lector.leer_todas(s, c, AHORA, sin_pausa)
        async with SessionLocal() as s, _httpx.AsyncClient() as c:
            await lector.leer_todas(s, c, AHORA, sin_pausa)  # a second run: two rows
        fila = await _fila("medios")
        # nothing to read is not a failure: a neutral state with its reason, out of the counts
        assert fila["estado"] == "apagada"
        assert fila["detalle"] == "No hay fuentes de medios encendidas."
        assert fila["ultimo_error"] is None
        assert (fila["fallos_24h"], fila["parciales_24h"]) == (0, 0)
    finally:
        async with SessionLocal() as s:
            await s.execute(
                update(FuenteMedio).where(FuenteMedio.id.in_(activas)).values(activa=True)
            )
            await s.commit()


# --- second pass of the review: (e), (f) and (c) ----------------------------------------------


async def test_a_row_without_configuration_shows_no_last_call_either(monkeypatch):
    await _limpiar("codice2")
    await _poner("codice2", ok=True, hace=timedelta(days=20), ms=38)
    monkeypatch.setattr(settings, "codice_db_host", None)
    fila = await _fila("codice2")
    assert fila["estado"] == "sin_configurar"
    assert fila["ultima_consulta_at"] is None and fila["latencia_ms"] is None


async def test_the_daily_abc_layers_do_not_pass_for_a_reading(monkeypatch):
    """`abc.capas` downloads the map layers once a day: a good download must not make the
    ten-minute reading look good, nor move «the last usable reading»."""
    from app.integrations.abc import cliente

    monkeypatch.setattr(settings, "abc_activo", True)
    monkeypatch.setattr(settings, "abc_api_url", "http://abc.test")
    await _limpiar("abc", "abc_capas")
    http = httpx.AsyncClient(
        base_url="http://abc.test",
        transport=httpx.MockTransport(lambda r: httpx.Response(200, json={"type": "x"})),
    )
    await cliente.geojson(http, "tramos")
    assert await _ultima("abc") is None
    assert (await _ultima("abc_capas")).ok is True
    capas = await _fila("abc_capas")
    assert capas["etiqueta"] == "ABC · capas del mapa" and capas["periodo_s"] == 86400
    async with SessionLocal() as s:
        assert (await salud.estado_de(s, "abc"))["ultima_buena_at"] is None
    monkeypatch.setattr(settings, "abc_activo", False)
    assert (await _fila("abc_capas"))["estado"] == "apagada"


async def _aparcado(codigo="CITE-APARCADO", nur="N-APARCADO", fuente="codice2"):
    import hashlib

    from app.agents.detector.agent import PROMPT_VERSION
    from app.models import StagingCodiceDocumento

    n = uuid.uuid4().int % 10**8
    async with SessionLocal() as s:
        fila = StagingCodiceDocumento(
            archivo=fuente,
            id_fuente=str(n),
            payload={"id": n, "nur": nur, "codigo": codigo, "referencia": "Pliego inventado"},
            hash_registro=hashlib.sha256(str(n).encode()).hexdigest(),
            evaluacion={"version": PROMPT_VERSION, "tipo": "fallido", "fallos": 3},
        )
        s.add(fila)
        await s.commit()
        return fila.id


async def _borrar_aparcados(*ids) -> None:
    from app.models import StagingCodiceDocumento

    async with SessionLocal() as s:
        await s.execute(delete(StagingCodiceDocumento).where(StagingCodiceDocumento.id.in_(ids)))
        await s.commit()


async def test_documents_the_detector_parked_show_on_their_source_row(monkeypatch):
    """A parked document (`tipo: fallido`) was seen by nobody: its source row says how many,
    which ones (to the institution that owns them), why and what to do."""
    await _limpiar("codice2")
    monkeypatch.setattr(settings, "codice_db_host", "codice.test")
    monkeypatch.setattr(settings, "codice_db_names", "codice2,codice_emapa")
    monkeypatch.setattr(settings, "codice_entidades", "codice2:1")
    await _poner("codice2", ok=True)
    fila_id = await _aparcado()
    try:
        async with SessionLocal() as s:
            propia = next(
                f for f in await salud.resumen(s, propia=True) if f["sistema"] == "codice2"
            )
            ajena = next(f for f in await salud.resumen(s) if f["sistema"] == "codice2")
        assert propia["estado"] == "parcial"
        assert propia["aparcados"]["total"] >= 1
        assert {"codigo": "CITE-APARCADO", "nur": "N-APARCADO"} in propia["aparcados"]["documentos"]
        # a document is parked for failed reads or for failed evaluations: the text fits both
        assert "tres fallos seguidos" in propia["detalle"]
        assert "Cargar pliego o acuerdo" in propia["detalle"]
        # another institution learns that something is parked, not which documents
        assert ajena["aparcados"]["documentos"] == []
        assert ajena["aparcados"]["total"] == propia["aparcados"]["total"]
        # the retry is offered only to who can use it: the others are told whom to tell
        assert propia["aparcados"]["puede_reintentar"] is False  # no administrator asked
        assert "Avise a un administrador" in propia["detalle"]
        async with SessionLocal() as s:
            filas = await salud.resumen(s, propia=True, reintenta=True)
        admin = next(f for f in filas if f["sistema"] == "codice2")
        assert admin["aparcados"]["puede_reintentar"] is True
        assert "Reintentar la lectura" in admin["detalle"] and "Avise" not in admin["detalle"]
    finally:
        await _borrar_aparcados(fila_id)
    assert "aparcados" not in await _fila("codice2") or not (await _fila("codice2"))["aparcados"]


async def test_parked_documents_can_be_sent_back_to_the_detector(
    client, make_user, institucion, monkeypatch
):
    from sqlalchemy import select as sel

    from app.models import StagingCodiceDocumento
    from app.models.auditoria import Auditoria
    from app.models.base import Rol
    from tests.conftest import login

    monkeypatch.setattr(settings, "admin_institucion", institucion.nombre)
    monkeypatch.setattr(settings, "codice_db_host", "codice.test")
    monkeypatch.setattr(settings, "codice_v2_db_host", "v2.test")
    fila_id = await _aparcado()
    otra_id = await _aparcado("CITE-V2", "E-X/261109-0001", fuente="codice_v2")
    url = "/api/salud/detector/reintentar"

    async def fila_de(sistema: str) -> dict:
        r = await client.get("/api/salud/integraciones")
        return next(f for f in r.json() if f["sistema"] == sistema)

    try:
        await login(client, (await make_user(Rol.analista)).email)
        assert (await client.post(url, params={"fuente": "codice2"})).status_code == 403
        # an analyst sees it and cannot retry
        assert (await fila_de("codice2"))["aparcados"]["puede_reintentar"] is False
        await login(client, (await make_user(Rol.admin)).email)
        assert (await client.post(url)).status_code == 422  # the row's source is required
        monkeypatch.setattr(settings, "admin_institucion", "Otra institución")
        assert (await client.post(url, params={"fuente": "codice2"})).status_code == 404
        # nor can an administrator of another institution
        assert (await fila_de("codice2"))["aparcados"]["puede_reintentar"] is False
        monkeypatch.setattr(settings, "admin_institucion", institucion.nombre)
        assert (await fila_de("codice2"))["aparcados"]["puede_reintentar"] is True
        r = await client.post(url, params={"fuente": "codice2"})
        assert r.status_code == 200 and r.json()["reintentados"] >= 1
        async with SessionLocal() as s:
            fila = await s.get(StagingCodiceDocumento, fila_id)
            otra = await s.get(StagingCodiceDocumento, otra_id)
            assert fila.evaluacion is None  # the next run of the detector reads it again
            assert otra.evaluacion["tipo"] == "fallido"  # only the source of the row
            rastro = await s.scalar(
                sel(Auditoria)
                .where(Auditoria.objeto_tipo == "staging_codice_documento")
                .order_by(Auditoria.fecha.desc())
                .limit(1)
            )
        assert rastro.despues["fuente"] == "codice2"
        assert "CITE-APARCADO" in rastro.despues["codigos"]
        assert not (await fila_de("codice2")).get("aparcados")
        assert (await fila_de("codice_v2"))["aparcados"]["total"] >= 1
        assert (await client.post(url, params={"fuente": "prisma"})).json() == {"reintentados": 0}
    finally:
        await _borrar_aparcados(fila_id, otra_id)
