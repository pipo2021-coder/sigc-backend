"""Read-only access to PRISMA (PostgreSQL). SIGC never writes there (project rule)."""

from datetime import date, datetime
from decimal import Decimal

import asyncpg

from app.core.config import settings
from app.services.salud import medir

# Named, not `*`: a column PRISMA adds later must not reach staging without review.
COLUMNAS = (
    "id", "integracion_id", "ejecucion_id", "fecha_captura", "fecha_actualizacion",
    "hash_origen", "viceministerio", "entidad_ejecutora", "programa", "sisin_web", "sector",
    "subsector", "obras_o_proyectos", "financimiento_fuente_bs", "inversion_mdprya_bs",
    "contraparte_bs", "entidad_financiadora", "fecha_inicio_orden_proceder", "fecha_conclusion",
    "plazo_ejecucion", "total_beneficiarios_personas", "departamento", "municipio", "comunidades",
    "estado_inicio", "estado_preinversion", "estado_licitacion", "estado_ejecucion",
    "estado_paralizado", "estado_recepcion_provisional", "estado_entrega_definitiva",
    "estado_conclusion", "estado_otros", "avance_fisico_porcentaje",
    "avance_financiero_porcentaje", "fecha_tentativa_inauguracion", "detalle_obra_proyecto",
    "hectareas_conexiones_atendidas", "empresa_constructora", "empresa_supervisora",
)  # fmt: skip
# The only query SIGC runs on PRISMA: never users, credentials, sessions or audit tables.
_LISTA = ", ".join(COLUMNAS)
SQL_PROYECTOS = f"SELECT {_LISTA} FROM consolidaciones.proyectos_inversion ORDER BY id"  # noqa: S608 constants only


def _jsonable(value):
    if isinstance(value, date | datetime):
        return value.isoformat()
    if isinstance(value, Decimal):
        return str(value)
    return value


async def leer_proyectos() -> list[dict]:
    """All rows, JSON-safe (dates ISO, decimals str) so they can be hashed and staged as-is."""
    async with medir("prisma"):
        conn = await asyncpg.connect(
            host=settings.prisma_db_host,
            port=settings.prisma_db_port,
            database=settings.prisma_db_name,
            user=settings.prisma_db_user,
            password=settings.prisma_db_password,
            server_settings={"default_transaction_read_only": "on"},
            timeout=15,
        )
        try:
            rows = await conn.fetch(SQL_PROYECTOS, timeout=300)
        finally:
            await conn.close()
    return [{k: _jsonable(v) for k, v in dict(r).items()} for r in rows]
