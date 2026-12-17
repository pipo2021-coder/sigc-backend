"""Incremental load of external CÓDICE documents into staging, plus the HDR text reader."""

from datetime import date
from html.parser import HTMLParser

from sqlalchemy import BigInteger, cast, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.integrations.codice import con_corte, es_v2
from app.integrations.staging import upsert_staging
from app.models import StagingCodiceDocumento as Staging

EXTERNO = 6  # tipos.id "Doc. Externo", the same in codice2 and codice_emapa
LOTE = 2000
MAX_TEXTO = 20_000
# Person names (nombre_remitente...) are deliberately not selected: only organizations.
SQL_DOCUMENTOS = (
    "SELECT id, nur, codigo, id_tipo, referencia, cargo_remitente, institucion_remitente, "
    "fecha_creacion, id_oficina FROM documentos "
    "WHERE id_entidad = %s AND id_tipo = %s AND id > %s AND fecha_creacion >= %s "
    "ORDER BY id LIMIT %s"
)
SQL_HDR_DOCS = (
    "SELECT id_tipo, codigo, referencia, contenido, fecha_creacion FROM documentos "
    "WHERE nur = %s AND contenido IS NOT NULL ORDER BY fecha_creacion"
)
SQL_HDR_SEGUIMIENTO = (
    "SELECT fecha_emision, proveido FROM seguimiento WHERE nur = %s ORDER BY fecha_emision"
)
SQL_ADJUNTOS = (
    "SELECT id, sub_directorio, nombre_archivo, extension FROM archivos "
    "WHERE id_documento = %s ORDER BY id"
)
SQL_DESTINOS = "SELECT id_a_oficina FROM seguimiento WHERE nur = %s ORDER BY id DESC LIMIT %s"


def leer_destinos(conn, nur: str, limite: int = 20) -> list[int]:
    """Destination offices of the latest proveídos of one NUR, most recent first."""
    if es_v2(conn):
        from app.integrations.codice import v2  # lazy: v2 imports this module

        return v2.leer_destinos(conn, nur, limite)
    with conn.cursor() as cur:
        cur.execute(*con_corte(SQL_DESTINOS, "fecha_emision", (nur, limite)))
        return [r["id_a_oficina"] for r in cur.fetchall() if r["id_a_oficina"] is not None]


def leer_documentos(
    conn, id_entidad: int, desde_id: int, desde_fecha: date, limite: int = LOTE
) -> list[dict]:
    if es_v2(conn):
        from app.integrations.codice import v2  # lazy: v2 imports this module

        return v2.leer_documentos(conn, desde_id, desde_fecha, limite)
    with conn.cursor() as cur:
        cur.execute(SQL_DOCUMENTOS, (id_entidad, EXTERNO, desde_id, desde_fecha, limite))
        return list(cur.fetchall())


async def marca(session: AsyncSession, fuente: str) -> int:
    """Highest source id already staged for this source (id_fuente is text)."""
    stmt = select(func.max(cast(Staging.id_fuente, BigInteger))).where(Staging.archivo == fuente)
    return await session.scalar(stmt) or 0


async def marca_v2(session: AsyncSession, fuente: str) -> int:
    """Highest v2 route-sheet id already staged (see v2.SQL_DOCUMENTOS)."""
    stmt = select(func.max(cast(Staging.payload["hr_id"].astext, BigInteger)))
    return await session.scalar(stmt.where(Staging.archivo == fuente)) or 0


async def cargar_documentos(
    session: AsyncSession, fuente: str, id_entidad: int, conn
) -> dict[str, int]:
    total = {"leidos": 0, "nuevos": 0, "actualizados": 0}
    desde = settings.codice_v2_desde if es_v2(conn) else settings.codice_desde
    marcar = marca_v2 if es_v2(conn) else marca
    while True:
        lote = leer_documentos(conn, id_entidad, await marcar(session, fuente), desde)
        if lote:
            for k, v in (await upsert_staging(session, Staging, fuente, lote)).items():
                total[k] += v
            await session.commit()  # per batch: if CÓDICE drops, what loaded stays
        if len(lote) < LOTE:
            return total


class _Texto(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.partes: list[str] = []
        self.omitir = 0  # depth inside <style>/<script>

    def handle_starttag(self, tag, attrs):
        self.omitir += tag in ("style", "script")

    def handle_endtag(self, tag):
        self.omitir -= tag in ("style", "script") and self.omitir > 0

    def handle_data(self, data):
        if not self.omitir:
            self.partes.append(data)


def _limpiar(html: str | None) -> str:
    p = _Texto()
    p.feed(html or "")
    p.close()  # flushes a trailing bare "&..." held back by convert_charrefs
    return " ".join(" ".join(p.partes).split())


def leer_texto_hdr(conn, nur: str) -> str:
    """Documents and proveídos of one NUR as plain text in date order (used on the fly)."""
    if es_v2(conn):
        from app.integrations.codice import v2  # lazy: v2 imports this module

        return v2.leer_texto_hdr(conn, nur)
    piezas: list[tuple[str, str]] = []
    with conn.cursor() as cur:
        cur.execute(*con_corte(SQL_HDR_DOCS, "fecha_creacion", (nur,)))
        for d in cur.fetchall():
            cabecera = f"[{d['fecha_creacion']}] {d['codigo'] or ''} {d['referencia'] or ''}"
            piezas.append(
                (str(d["fecha_creacion"]), f"{cabecera.strip()}\n{_limpiar(d['contenido'])}")
            )
        cur.execute(*con_corte(SQL_HDR_SEGUIMIENTO, "fecha_emision", (nur,)))
        for s in cur.fetchall():
            piezas.append(
                (
                    str(s["fecha_emision"]),
                    f"[{s['fecha_emision']}] Proveído\n{_limpiar(s['proveido'])}",
                )
            )
    piezas.sort(key=lambda p: p[0])
    # shortcut: hard cut, no summarizing; upgrade if long HDRs lose the ask
    return "\n\n".join(t for _, t in piezas)[:MAX_TEXTO]


def leer_adjuntos(conn, id_documento: int, interno: bool = False) -> list[dict]:
    """Scan metadata (sub_directorio + nombre_archivo locate the file on the scans server).
    `interno` only matters in v2 (internal PDFs live in another table)."""
    if es_v2(conn):
        from app.integrations.codice import v2  # lazy: v2 imports this module

        return v2.leer_adjuntos(conn, id_documento, interno)
    with conn.cursor() as cur:
        # archivos.fecha is when the scan was attached: a later scan is not seen yet in the sim
        cur.execute(*con_corte(SQL_ADJUNTOS, "fecha", (id_documento,)))
        return list(cur.fetchall())


SQL_NUR = "SELECT nur FROM nurs WHERE nur = %s"


def existe_nur(conn, nur: str) -> bool:
    if es_v2(conn):
        from app.integrations.codice import v2  # lazy: v2 imports this module

        return v2.existe_nur(conn, nur)
    with conn.cursor() as cur:
        cur.execute(SQL_NUR, (nur,))
        return cur.fetchone() is not None
