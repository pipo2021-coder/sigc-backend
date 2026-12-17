"""Internal documents (responses of the units) of the HDRs linked to cases; read-only."""

from datetime import date

from app.integrations.codice import con_corte, es_v2, v2
from app.integrations.codice.documentos import EXTERNO

LOTE_HDR = 200


def sql_internos(n: int) -> str:
    # only %s placeholders are interpolated
    return (
        "SELECT id, nur, codigo, id_tipo, referencia, id_oficina, fecha_creacion "  # noqa: S608
        f"FROM documentos WHERE nur IN ({', '.join(['%s'] * n)}) AND id_tipo <> %s ORDER BY id"
    )


SQL_INTERNOS = sql_internos(LOTE_HDR)


def leer_internos(conn, nurs: list[str]) -> list[dict]:
    if es_v2(conn):
        return v2.leer_internos(conn, nurs)
    if not nurs:
        return []
    with conn.cursor() as cur:
        cur.execute(*con_corte(sql_internos(len(nurs)), "fecha_creacion", (*nurs, EXTERNO)))
        return list(cur.fetchall())


def proxima_interna(conn, nurs: list[str], desde: date) -> str | None:
    """Dev simulation lookahead: date of the next internal document of these HDRs from `desde`
    on, with no simulated-day cut; the date only, never the content."""
    if es_v2(conn):
        return v2.proxima_interna(conn, nurs, desde)
    if not nurs:
        return None
    sql = (
        "SELECT MIN(fecha_creacion) AS fecha FROM documentos "  # noqa: S608
        f"WHERE nur IN ({', '.join(['%s'] * len(nurs))}) AND id_tipo <> %s "
        "AND fecha_creacion >= %s"
    )
    with conn.cursor() as cur:
        cur.execute(sql, (*nurs, EXTERNO, desde.isoformat()))
        fila = cur.fetchone()
    return str(fila["fecha"]) if fila and fila["fecha"] else None
