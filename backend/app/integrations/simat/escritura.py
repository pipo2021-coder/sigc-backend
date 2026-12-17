"""Write-side connection to the SIMAT; in development the local copy (project rule)."""

import pymysql.connections

TABLAS_SIMAT: tuple[str, ...] = (
    "principal",
    "demanda",
    "demandapunto",
    "demandaseguimiento",
    "seguimiento",
    "convenio",
    "conveniopunto",
    "convenioseguimiento",
)


LOCALES = ("simat", "localhost", "127.0.0.1")


def es_destino_local() -> bool:
    """True when SIMAT_ESCRITURA_HOST is the local copy and not the real SIMAT's host."""
    from app.core.config import settings

    host = settings.simat_escritura_host
    return host in LOCALES and host != settings.simat_db_host


def connect_escritura(database: str | None = None) -> pymysql.connections.Connection:
    import pymysql

    from app.core.config import settings
    from app.services.salud import medir

    with medir("simat_envio"):
        conn = pymysql.connect(
            host=settings.simat_escritura_host,
            port=settings.simat_escritura_port,
            user=settings.simat_escritura_user,
            password=settings.simat_escritura_password,
            database=database or settings.simat_escritura_name,
            charset="utf8mb4",
            cursorclass=pymysql.cursors.DictCursor,
            autocommit=False,
            connect_timeout=10,
            # A hung SIMAT must not block the worker; a timeout is retried (errno 2013).
            read_timeout=30,
            write_timeout=30,
        )
    with conn.cursor() as cur:
        # The server runs with sql_mode='' like production; our own writes must fail loudly.
        cur.execute("SET SESSION sql_mode='STRICT_TRANS_TABLES'")
    return conn
