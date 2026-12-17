import asyncio
import itertools
import os
import re
import uuid
from pathlib import Path

# Point at throwaway test databases before the app reads its settings.
_db_url = os.environ.get("DATABASE_URL", "postgresql+asyncpg://sigc:sigc@db:5432/sigc")
if not _db_url.endswith("_test"):
    os.environ["DATABASE_URL"] = _db_url + "_test"
os.environ["REDIS_URL"] = (
    re.sub(r"/\d+$", "", os.environ.get("REDIS_URL", "redis://redis:6379/0")) + "/15"
)
# Tests never use real mail credentials.
os.environ["SMTP_USER"] = ""
os.environ["SMTP_PASSWORD"] = ""
for _v in (
    "WHATSAPP_GRUPO_REPORTES",
    "EVOLUTION_API_URL",
    "EVOLUTION_INSTANCE_NAME",
    "EVOLUTION_API_KEY",
):
    os.environ[_v] = ""  # tests never reach the real Evolution or the real group
os.environ["LOG_FILE"] = "/tmp/sigc-test.log"
# Tests run on the real clock even if `make sim-dia` left the dev clock on.
os.environ["SIGC_RELOJ_ARCHIVO"] = ""
os.environ["CODICE_OFICINAS_INGRESO"] = (
    ""  # dev filters by ventanilla única; tests read every office
)

import asyncpg  # noqa: E402
import pytest  # noqa: E402
from httpx import ASGITransport, AsyncClient  # noqa: E402
from pytest_asyncio import is_async_test  # noqa: E402

from alembic import command  # noqa: E402
from alembic.config import Config  # noqa: E402
from app.core.config import settings  # noqa: E402
from app.core.db import SessionLocal, engine  # noqa: E402
from app.core.security import hash_password  # noqa: E402
from app.main import app  # noqa: E402
from app.models import Entidad, Usuario  # noqa: E402
from app.models.base import Alcance, Origen, Rol  # noqa: E402
from scripts.seed import seed_catalogos, seed_municipios  # noqa: E402

PASSWORD = "clave-de-prueba-123"


def pytest_collection_modifyitems(items):
    # One event loop for the whole run: the engine and Redis pools are module-level.
    marker = pytest.mark.asyncio(loop_scope="session")
    for item in items:
        if is_async_test(item):
            item.add_marker(marker, append=False)


@pytest.fixture(autouse=True)
def _memo_vacio():
    """Endpoint memos are process-wide: each test starts without entries from another."""
    from app.core import memo

    memo.limpiar()
    yield


@pytest.fixture(scope="session", autouse=True)
def database():
    url = os.environ["DATABASE_URL"]
    name = url.rsplit("/", 1)[1]
    admin_dsn = url.replace("+asyncpg", "").rsplit("/", 1)[0] + "/postgres"

    async def recreate():
        conn = await asyncpg.connect(admin_dsn)
        await conn.execute(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')
        await conn.execute(f'CREATE DATABASE "{name}"')
        await conn.close()

    asyncio.run(recreate())
    command.upgrade(Config("alembic.ini"), "head")

    async def catalogs():
        async with SessionLocal() as session:
            await seed_catalogos(session, Path(settings.catalogs_dir))
            await seed_municipios(session, Path(settings.catalogs_dir))
            await session.commit()
        await engine.dispose()

    asyncio.run(catalogs())


@pytest.fixture
async def client():
    async with AsyncClient(transport=ASGITransport(app=app), base_url="https://test") as c:
        yield c


@pytest.fixture
async def institucion():
    async with SessionLocal() as session:
        entidad = Entidad(
            nombre=f"Institución {uuid.uuid4().hex[:6]}",
            nivel=Alcance.nacional,
            origen=Origen.manual,
        )
        session.add(entidad)
        await session.commit()
        return entidad


@pytest.fixture
def make_user(institucion):
    async def _make(rol: Rol = Rol.analista, **extra) -> Usuario:
        async with SessionLocal() as session:
            user = Usuario(
                email=f"{rol.value}-{uuid.uuid4().hex[:8]}@sigc.test",
                nombre=f"Usuario {rol.value}",
                password_hash=hash_password(PASSWORD),
                rol=rol,
                **{"institucion_id": institucion.id, **extra},
            )
            session.add(user)
            await session.commit()
            return user

    return _make


async def login(client: AsyncClient, email: str, password: str = PASSWORD):
    return await client.post("/api/auth/login", json={"email": email, "password": password})


_codigos = itertools.count(1)


def codigo_caso() -> str:
    """A unique case code for test fixtures: the database lives for one session, and the "T" keeps
    it apart from the numbers the app takes from `caso_codigo_seq`."""
    return f"SIGC-2026-T{next(_codigos):05d}"


class SmtpFalso:
    """Stands in for smtplib.SMTP: records what would leave the server."""

    enviados: list = []

    def __init__(self, host, port, timeout=None):
        self.host, self.port = host, port

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def starttls(self, context=None):
        pass

    def login(self, user, password):
        pass

    def send_message(self, msg):
        SmtpFalso.enviados.append(msg)


@pytest.fixture
def sin_aplicacion_automatica(monkeypatch):
    """Proposals stay pending, as if their type were switched off: tests of the analyst's review."""
    from app.services import aprobacion_automatica

    async def nunca(session, p, *a, **k):
        return False

    monkeypatch.setattr(aprobacion_automatica, "intentar", nunca)


@pytest.fixture(autouse=True)
def cola_embeddings(monkeypatch):
    """Demand embeddings are queued after commit; tests record the ids instead of hitting Redis."""
    from app.workers import prisma_tasks

    cola: list[str] = []
    monkeypatch.setattr(prisma_tasks.embeber_demanda, "delay", cola.append)
    return cola


@pytest.fixture(autouse=True)
def cola_reiteracion(monkeypatch):
    """E20 marking is queued after commit; tests record the proposal ids, not Redis."""
    from app.agents.reiteracion import tasks

    cola: list[str] = []
    monkeypatch.setattr(tasks.marcar, "delay", cola.append)
    return cola


@pytest.fixture(autouse=True)
def cola_riesgo(monkeypatch):
    """Risk re-evaluations are queued after commit; tests record the ids, not Redis."""
    from app.agents.riesgo import tasks

    cola: list[str] = []
    monkeypatch.setattr(tasks.evaluar, "delay", cola.append)
    return cola


@pytest.fixture(autouse=True)
def sin_codice_v2_real(monkeypatch):
    """The dev .env points at the real CÓDICE v2 and MinIO: tests that need v2 set their own."""
    monkeypatch.setattr(settings, "codice_v2_db_host", None)
    monkeypatch.setattr(settings, "minio_access_key", None)


@pytest.fixture(autouse=True)
def escalamiento_desde(monkeypatch):
    """The ladder is live in tests unless a test unsets it; older deadlines still escalate."""
    from datetime import date

    monkeypatch.setattr(settings, "escalamiento_desde", date(2026, 1, 1))
    # One working day per rung keeps the 24 h steps of the tests (T0 is a Wednesday).
    monkeypatch.setattr(settings, "escalamiento_dias_habiles", 1)
    # Any day, any hour, and no holidays from the catalog: tests pin their own clock and dates.
    monkeypatch.setattr(settings, "escalamiento_solo_habil", False)
    from app.services import calendario

    monkeypatch.setattr(calendario, "_catalogo", (float("inf"), frozenset()))


@pytest.fixture(scope="module", autouse=True)
async def sin_avisos_pendientes():
    """Pending avisos a module leaves behind must not leak into the next module's counts."""
    yield
    from sqlalchemy import delete

    from app.models import Aviso
    from app.models.escalamiento import EstadoAviso

    async with SessionLocal() as s:
        await s.execute(delete(Aviso).where(Aviso.estado == EstadoAviso.pendiente))
        await s.commit()


@pytest.fixture
def simat_db():
    """Empty copy of the SIMAT schema in `prevmujerch_test` on the local `simat` service."""
    import pymysql

    from app.integrations.simat.escritura import connect_escritura, es_destino_local

    if not es_destino_local():
        pytest.fail(
            f"SIMAT_ESCRITURA_HOST={settings.simat_escritura_host!r}: los tests solo usan la "
            "copia local (simat, localhost o 127.0.0.1); nunca crean bases en otro servidor."
        )
    try:
        conn = connect_escritura()
    except pymysql.err.OperationalError as e:
        pytest.fail(
            f"No se pudo conectar al servicio 'simat' ({e}). Revisa host y credenciales "
            "(SIMAT_ESCRITURA_*) y que este levantado: "
            "docker compose -f infra/docker-compose.yml --env-file .env "
            "--profile simat-local up -d --wait simat"
        )
    ddl = (Path(__file__).parent / "fixtures" / "simat_schema.sql").read_text()
    with conn.cursor() as cur:
        cur.execute("DROP DATABASE IF EXISTS prevmujerch_test")
        cur.execute("CREATE DATABASE prevmujerch_test CHARACTER SET utf8mb4")
        cur.execute("USE prevmujerch_test")
        for stmt in filter(None, (s.strip() for s in ddl.split(";"))):
            cur.execute(stmt)
    conn.commit()
    yield conn
    conn.close()


@pytest.fixture
def codice_v2_crudo():
    """Unguarded psycopg connection to an empty CÓDICE v2 schema in the test database (tests
    only: it is how test data gets in, since the app's v2 connection can only SELECT)."""
    import psycopg

    conn = psycopg.connect(os.environ["DATABASE_URL"].replace("+asyncpg", ""), autocommit=True)
    ddl = (Path(__file__).parent / "fixtures" / "codice_v2_schema.sql").read_text()
    conn.execute(
        "DROP SCHEMA IF EXISTS codice_v2_test CASCADE; CREATE SCHEMA codice_v2_test; "
        "SET search_path TO codice_v2_test;"
    )
    conn.execute(ddl)
    yield conn
    conn.execute("DROP SCHEMA IF EXISTS codice_v2_test CASCADE")
    conn.close()


@pytest.fixture
def codice_v2_db(codice_v2_crudo, monkeypatch):
    """The app's guarded v2 connection, pointed at the `codice_v2_test` schema."""
    from urllib.parse import urlparse

    from app.integrations.codice import connect_codice_v2

    url = urlparse(os.environ["DATABASE_URL"].replace("+asyncpg", ""))
    monkeypatch.setattr(settings, "codice_v2_db_host", url.hostname)
    monkeypatch.setattr(settings, "codice_v2_db_port", url.port or 5432)
    monkeypatch.setattr(settings, "codice_v2_db_name", url.path.lstrip("/"))
    monkeypatch.setattr(settings, "codice_v2_db_user", url.username)
    monkeypatch.setattr(settings, "codice_v2_db_password", url.password)
    conn = connect_codice_v2(search_path="codice_v2_test")
    yield conn
    conn.close()


@pytest.fixture(autouse=True)
def sin_gasto_ia(request, monkeypatch):
    """Tests that mock litellm must not leave GastoIA rows (they would skew the budget tests)."""
    if request.module.__name__.endswith("test_gasto_ia"):
        return

    async def nada(*args, **kwargs):
        return None

    monkeypatch.setattr("app.services.gasto_ia.registrar", nada)


@pytest.fixture(autouse=True)
def _sin_grupo_whatsapp(monkeypatch):
    """The dev .env may point at the real "Reportes Sigc" group; tests never post there, nor
    reach the real Evolution API by forgetting to fake the send (a test that needs the
    integration sets its own URL)."""
    from app.core.config import settings

    monkeypatch.setattr(settings, "whatsapp_grupo_reportes", None)
    monkeypatch.setattr(settings, "evolution_api_url", "")


@pytest.fixture
async def grupos_limpios(monkeypatch):
    """grupo_whatsapp is seeded once: tests start without JIDs and leave it as found.
    Evolution is faked, so no test depends on (or reaches) the real server."""
    from sqlalchemy import select, update

    from app.core.config import settings
    from app.models.grupo_whatsapp import GrupoWhatsapp

    monkeypatch.setattr(settings, "evolution_api_url", "http://evo.test")
    monkeypatch.setattr(settings, "evolution_instance_name", "Bots")
    monkeypatch.setattr(settings, "evolution_api_key", "k")

    async with SessionLocal() as s:
        antes = dict((await s.execute(select(GrupoWhatsapp.clave, GrupoWhatsapp.jid))).all())
        await s.execute(update(GrupoWhatsapp).values(jid=None, activo=True))
        await s.commit()
    yield
    async with SessionLocal() as s:
        for clave, jid in antes.items():
            await s.execute(
                update(GrupoWhatsapp).where(GrupoWhatsapp.clave == clave).values(jid=jid)
            )
        await s.commit()


@pytest.fixture(autouse=True)
def _sin_evolution(monkeypatch):
    """Without a fake transport nothing may reach Evolution; grupos_limpios re-fakes it."""
    from app.core.config import settings

    for campo in ("evolution_api_url", "evolution_instance_name", "evolution_api_key"):
        monkeypatch.setattr(settings, campo, "")


@pytest.fixture
async def jids_de_grupos(grupos_limpios):
    """WhatsApp avisos are only created for groups that have a JID."""
    from sqlalchemy import update

    from app.models.grupo_whatsapp import GrupoWhatsapp

    async with SessionLocal() as s:
        await s.execute(update(GrupoWhatsapp).values(jid=GrupoWhatsapp.clave + "@g.us"))
        await s.commit()


@pytest.fixture(autouse=True)
def _sin_smtp_real(monkeypatch):
    """No test opens a real SMTP connection, whatever mail host the environment names: the
    class itself is the fake, also where a function took it as a default argument at import.
    A test about mail still passes `SmtpFalso` (or its own broken one) and reads `enviados`."""
    import smtplib

    from app.services import envio_avisos, invitaciones, notificaciones

    real = smtplib.SMTP
    for fn in (
        notificaciones.enviar_pendientes,
        invitaciones.crear_invitacion,
        envio_avisos.enviar_avisos,
    ):
        falsos = tuple(SmtpFalso if d is real else d for d in fn.__defaults__)
        monkeypatch.setattr(fn, "__defaults__", falsos)
    monkeypatch.setattr(smtplib, "SMTP", SmtpFalso)
