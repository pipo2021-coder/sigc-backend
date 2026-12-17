"""Read-only access to the HR database mdpyep-core. SIGC never writes there (project rule).

Only the organisational units and cargo names are read, plus, from `funcionarios`, the full
name of whoever holds a cargo (Álvaro 2026-10-29: shown next to each destination). Never their
carnet, e-mail or phone, nor `usuarios`, tokens or audit tables (project rule).
"""

import asyncio

import asyncpg

from app.core.config import settings
from app.services.salud import medir, registrar

SQL_UNIDADES = (
    "SELECT id, padre_id, abreviatura, nombre FROM estructura_organizacional "
    "WHERE _estado_registro = 1 ORDER BY id"
)
SQL_CARGOS = (
    "SELECT nombre, estructura_organizacional_id FROM cargos "
    "WHERE _estado_registro = 1 ORDER BY id"
)


SQL_TITULARES = (
    "SELECT c.estructura_organizacional_id AS unidad_id, c.nombre AS cargo, "
    "concat_ws(' ', f.titulo, f.nombres, f.primer_apellido, f.segundo_apellido) AS titular "
    "FROM funcionarios f JOIN cargos c ON c.id = f.id_cargo "
    "WHERE f.estado = 1 AND f.estado_registro = 1 AND c._estado_registro = 1 ORDER BY f.id"
)


async def _conectar():
    async with medir("core_rrhh"):
        return await asyncpg.connect(
            host=settings.core_db_host,
            port=settings.core_db_port,
            database=settings.core_db_name,
            user=settings.core_db_user,
            password=settings.core_db_password,
            server_settings={"default_transaction_read_only": "on"},
            timeout=15,
        )


async def _consultar(conn, sql: str) -> list:
    """A query that fails after a good connection leaves its failure too (B5-35)."""
    try:
        return await conn.fetch(sql, timeout=60)
    except Exception as e:
        # the class and the server's code, never its text (as in the CÓDICE cursors)
        codigo = f": sqlstate {e.sqlstate}" if getattr(e, "sqlstate", None) else ""
        await asyncio.to_thread(registrar, "core_rrhh", False, 0, f"{type(e).__name__}{codigo}")
        raise


async def leer_titulares() -> list[dict]:
    """Active holders: unit, cargo name and full name only (SQL_TITULARES)."""
    conn = await _conectar()
    try:
        return [dict(r) for r in await _consultar(conn, SQL_TITULARES)]
    finally:
        await conn.close()


async def leer_estructura() -> tuple[list[dict], list[dict]]:
    """(active units, active cargo names with their unit)."""
    conn = await _conectar()
    try:
        unidades = await _consultar(conn, SQL_UNIDADES)
        cargos = await _consultar(conn, SQL_CARGOS)
    finally:
        await conn.close()
    return [dict(r) for r in unidades], [dict(r) for r in cargos]
