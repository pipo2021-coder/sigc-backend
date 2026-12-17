"""Load the SIMAT MySQL into staging_simat_* untouched (SPEC §5). Read-only on the SIMAT side."""

import logging

from sqlalchemy import Text, all_, any_, bindparam, func, text, update
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.audit import audit_bulk
from app.integrations.staging import upsert_staging
from app.models import (
    StagingSimatCaso,
    StagingSimatPunto,
    StagingSimatPuntoSeguimiento,
    StagingSimatSeguimiento,
)

log = logging.getLogger("sigc.etl.simat")
CARGA_FALLIDA = "carga_fallida"  # auditoria.accion of a read that failed (the screen dates it)
PRINCIPAL = "simat:principal"
LOCK_KEY = 4_200_140  # advisory lock: one whole read at a time (Beat 04:00 + `make extract`)
READ_TIMEOUT = 120  # seconds a single SIMAT query may take before the read gives up


class LecturaVacia(Exception):
    """The SIMAT answered with no cases."""


# Read-only queries against the SIMAT MySQL (prevmujerch). Columns are renamed to the field
# names of the pivot exports (SPEC §5), which the normalizer reads. Like pivot/mpsseg.php,
# follow-ups and points join their case, so rows of deleted cases are left out. `demanda` (how a
# petition was filed) and `convenio` (the signed agreement) are 1:1 with a linked case, so they
# travel in the case row.
MYSQL = {
    "simat:principal": (
        StagingSimatCaso,
        "SELECT p.*, d.tipopresentacion, d.citehrfechadoc, d.fecharecepcion,"
        " d.ubicacion AS ubicacionpresentacion, cv.tipoconvenio, cv.fechafirma, cv.lugarfirma,"
        " cv.fechavencimiento"
        " FROM principal p LEFT JOIN demanda d USING (idprincipal)"
        " LEFT JOIN convenio cv USING (idprincipal)",
        {
            "idprincipal": "id",
            "fecha": "fechatipo",
            "Actor": "ActorDemandante",
            "Actor1": "ActorDemandado",
            "alarmstate": "alarma",
            "alarmfecha": "fechaAlarma",
        },
    ),
    "simat:seguimiento": (
        StagingSimatSeguimiento,
        "SELECT s.*, p.tipo, p.fecha AS fechatipo, p.descripcion AS tipodescripcion, p.activo"
        " FROM seguimiento s JOIN principal p USING (idprincipal)",
        {"idseguimiento": "id", "contactofuente": "contacto_fuente"},
    ),
    "simat:demandapunto": (
        StagingSimatPunto,
        "SELECT d.* FROM demandapunto d JOIN principal p USING (idprincipal)",
        {"iddemandapunto": "id"},
    ),
    # Points of a signed agreement: they become `compromiso` rows.
    "simat:conveniopunto": (
        StagingSimatPunto,
        "SELECT c.* FROM conveniopunto c JOIN principal p USING (idprincipal)",
        {"idconveniopunto": "id"},
    ),
    # Follow-ups of each point; `archivo` says whether `idpunto` is a demand or an agreement point.
    "simat:demandaseguimiento": (
        StagingSimatPuntoSeguimiento,
        "SELECT s.*, d.idprincipal FROM demandaseguimiento s"
        " JOIN demandapunto d ON d.iddemandapunto = s.iddemandapto"
        " JOIN principal p ON p.idprincipal = d.idprincipal",
        {"iddemandaseguimiento": "id", "iddemandapto": "idpunto"},
    ),
    "simat:convenioseguimiento": (
        StagingSimatPuntoSeguimiento,
        "SELECT s.*, c.idprincipal FROM convenioseguimiento s"
        " JOIN conveniopunto c USING (idconveniopunto)"
        " JOIN principal p ON p.idprincipal = c.idprincipal",
        {"idconvenioseguimiento": "id", "idconveniopunto": "idpunto"},
    ),
}


def rename(record: dict, columns: dict[str, str]) -> dict:
    return {columns.get(k, k): v for k, v in record.items()}


def conectar_simat():
    """A read-only connection to the SIMAT MySQL. It cannot hang: connecting and each read have
    a time limit."""
    import pymysql
    from pymysql.constants import FIELD_TYPE
    from pymysql.converters import conversions

    from app.core.config import settings

    # Dates stay as the raw strings the exports carry ("0000-00-00" included); the
    # normalizer parses and flags them.
    conv = conversions.copy()
    for t in (FIELD_TYPE.DATE, FIELD_TYPE.DATETIME, FIELD_TYPE.TIMESTAMP):
        conv[t] = str
    conn = pymysql.connect(
        host=settings.simat_db_host,
        port=settings.simat_db_port,
        user=settings.simat_db_user,
        password=settings.simat_db_password,
        database=settings.simat_db_name,
        charset="utf8mb4",
        conv=conv,
        cursorclass=pymysql.cursors.DictCursor,
        connect_timeout=10,
        read_timeout=READ_TIMEOUT,
    )
    with conn.cursor() as cur:
        cur.execute("SET SESSION TRANSACTION READ ONLY")  # the project rules rule 6
    return conn


def connect_mysql():
    """The connection for callers that read by themselves (scripts): measured as a SIMAT read.
    `extraer` measures its whole read instead."""
    from app.services import salud

    with salud.medir("simat_lectura"):
        return conectar_simat()


async def marcar_ausentes(session: AsyncSession, model, archivo: str, presentes: list[str]) -> int:
    """B5-17: after a whole read, rows of `archivo` the SIMAT no longer returns are dated (they
    stay for the history) and rows that came back lose the mark. Returns how many were dated."""
    if not presentes:  # an empty read is a broken source, never a mass deletion
        log.warning("%s: lectura vacía; no se marca nada como ausente", archivo)
        return 0
    ids = bindparam("ids", presentes, type_=ARRAY(Text))
    vuelven = await session.execute(
        update(model)
        .where(model.archivo == archivo, model.ausente_desde.is_not(None))
        .where(model.id_fuente == any_(ids))
        .values(ausente_desde=None)
    )
    faltan = await session.execute(
        update(model)
        .where(model.archivo == archivo, model.ausente_desde.is_(None))
        .where(model.id_fuente != all_(ids))
        .values(ausente_desde=func.now())
    )
    if vuelven.rowcount or faltan.rowcount:  # Core updates skip the audit hook (rule 5)
        detalle = {"archivo": archivo, "ausentes": faltan.rowcount, "vuelven": vuelven.rowcount}
        audit_bulk(session, model.__tablename__, detalle, accion="ausentes")
        log.info("%s", detalle)
    return faltan.rowcount


def leer_mysql(conn, completa: bool = False) -> dict[str, list[dict]]:
    """Every SIMAT table into memory (a few thousand rows), before anything is written: a read
    that breaks half way leaves the copy as it was."""
    leido = {}
    for archivo, (_, query, columns) in MYSQL.items():
        with conn.cursor() as cur:
            cur.execute(query)
            leido[archivo] = [rename(r, columns) for r in cur.fetchall()]
    if completa and leido.get(PRINCIPAL) == []:
        # A wrong, emptied or unreadable database answers without cases: never a good read.
        raise LecturaVacia("el SIMAT no devolvió ningún caso")
    return leido


async def guardar(
    session: AsyncSession, leido: dict[str, list[dict]], completa: bool = False
) -> dict[str, dict[str, int]]:
    result = {}
    for archivo, records in leido.items():
        model = MYSQL[archivo][0]
        result[archivo] = await upsert_staging(session, model, archivo, records)
        if completa:
            result[archivo]["ausentes"] = await marcar_ausentes(
                session, model, archivo, [str(r["id"]) for r in records]
            )
    await session.commit()
    return result


async def load_mysql(
    session: AsyncSession, conn, completa: bool = False
) -> dict[str, dict[str, int]]:
    """`completa`: `conn` answers with the whole SIMAT (the nightly read, `make extract`), so
    what it does not return was deleted there. A partial load marks nothing."""
    return await guardar(session, leer_mysql(conn, completa), completa)


async def extraer(session: AsyncSession, conectar=None) -> dict:
    """The whole read (ruling 7 of 12/11/2026): the nightly task and `make extract`. One at a
    time. Where the SIMAT cannot be read (the test server) nothing changes: the previous copy
    stays and the failure is dated in `auditoria`, with a plain reason, for the history to say
    «no se pudo leer el SIMAT el DD/MM»."""
    from app.core.config import settings
    from app.core.db import engine

    if conectar is None:
        if not settings.simat_db_host:
            return {"sin_configurar": 1}  # the screen says it (`extraccion.configurado`)
        conectar = conectar_simat
    # Session-level lock on its own connection, held for the whole run (as `sync_simat.encolar`).
    async with engine.connect() as lock:
        if not await lock.scalar(text("SELECT pg_try_advisory_lock(:k)"), {"k": LOCK_KEY}):
            log.info("simat: otra lectura en curso, se omite")
            return {"omitido": 1}
        await lock.commit()
        try:
            return await _extraer(session, conectar)
        finally:
            await lock.scalar(text("SELECT pg_advisory_unlock(:k)"), {"k": LOCK_KEY})


async def _extraer(session: AsyncSession, conectar) -> dict:
    from app.services import salud

    try:
        with salud.medir("simat_lectura"):  # the whole read, not only the connection
            conn = conectar()
            try:
                leido = leer_mysql(conn, completa=True)
            finally:
                conn.close()
    except Exception as e:  # noqa: BLE001 (any failure of the source: keep the copy, date it)
        log.exception("simat: no se pudo leer; se conserva la copia anterior")
        detalle = {
            "error": f"{type(e).__name__}: {e}"[:200],
            "motivo": str(e) if isinstance(e, LecturaVacia) else "el SIMAT no respondió",
        }
        audit_bulk(session, StagingSimatCaso.__tablename__, detalle, accion=CARGA_FALLIDA)
        await session.commit()
        return {"fallo": 1}
    try:
        return await guardar(session, leido, completa=True)
    except Exception:
        # The SIMAT answered: what broke is on the SIGC side. Not a failed SIMAT read; the
        # task fails loudly and nothing of this run stays.
        await session.rollback()
        raise
