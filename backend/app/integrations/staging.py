"""Shared staging upsert: one row per (archivo, id_fuente), edits replace the payload."""

import hashlib
import json
import logging

from sqlalchemy import literal_column, null
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.audit import audit_bulk

log = logging.getLogger("sigc.etl.staging")


def staging_rows(archivo: str, records: list[dict], ignorar: tuple[str, ...] = ()) -> list[dict]:
    """`ignorar`: source load metadata left out of the hash, so it alone is not an edit."""
    rows = []
    for record in records:
        hashed = {k: v for k, v in record.items() if k not in ignorar}
        body = json.dumps(hashed, sort_keys=True, ensure_ascii=False)
        rows.append(
            {
                "archivo": archivo,
                "id_fuente": str(record["id"]),
                "payload": record,
                "hash_registro": hashlib.sha256(body.encode()).hexdigest(),
            }
        )
    return rows


async def upsert_staging(
    session: AsyncSession, model, archivo: str, records: list[dict], ignorar: tuple[str, ...] = ()
) -> dict[str, int]:
    """One staging row per source id: a record edited at the source replaces its payload."""
    rows = staging_rows(archivo, records, ignorar)
    # The LEFT JOINs to demanda/convenio are 1:1 today; if the SIMAT ever breaks that, keep one
    # row per id instead of failing the whole load (ON CONFLICT cannot touch a row twice).
    unicos = {r["id_fuente"]: r for r in rows}
    if len(unicos) < len(rows):
        repetidas = len(rows) - len(unicos)
        log.warning("%s: %d filas con id repetido; se conserva una por id", archivo, repetidas)
        rows = list(unicos.values())
    nuevos = actualizados = 0
    for i in range(0, len(rows), 500):
        stmt = insert(model).values(rows[i : i + 500])
        set_ = {"payload": stmt.excluded.payload, "hash_registro": stmt.excluded.hash_registro}
        if hasattr(model, "evaluacion"):
            set_["evaluacion"] = null()  # SQL NULL, not JSON null: re-evaluate edits
        stmt = stmt.on_conflict_do_update(
            index_elements=["archivo", "id_fuente"],
            set_=set_,
            where=model.hash_registro != stmt.excluded.hash_registro,
        ).returning(literal_column("xmax = 0"))  # true when inserted, false when updated
        for (insertado,) in await session.execute(stmt):
            nuevos += insertado
            actualizados += not insertado
    conteo = {"leidos": len(rows), "nuevos": nuevos, "actualizados": actualizados}
    audit_bulk(session, model.__tablename__, {"archivo": archivo, **conteo})
    log.info("%s: %s", archivo, conteo)
    return conteo
