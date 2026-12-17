"""Writes an `auditoria` row for every ORM insert, update and delete."""

import enum
import re
import struct
import uuid
from datetime import date, datetime
from decimal import Decimal

from geoalchemy2.elements import WKBElement, WKTElement
from sqlalchemy import event, inspect
from sqlalchemy.orm import Session

from app.core.context import audit_rows_var, user_id_var
from app.models.auditoria import Auditoria

# Never copied into the audit trail: secrets and bulky binary columns.
_SKIP = {
    "password_hash", "token_hash", "embedding", "geom", "created_at", "updated_at",
    "visto_ultimo", "ausente_desde",  # reporte_abc presence, touched by the 15-min run
    "ultima_lectura", "notas_ultima_lectura",  # fuente_medio read telemetry, every 15 min
    "fallos_seguidos", "reintentar_at",  # same: the change of `ultimo_error` is what is audited
    # Login lockout counters: login_fallido / bloqueo / desbloquear rows say it (B6-09).
    "intentos_fallidos", "bloqueado_hasta",
}  # fmt: skip
# The exception to `geom` above: a blockade's point is a datum a person (or the ABC) gave, so
# moving it leaves before and after, and an undo can put it back (rule 5, B3-41).
_GEOM_AUDITADA = {"evento"}
_NUM = re.compile(r"-?\d+(?:\.\d+)?(?:[eE][-+]?\d+)?")


def punto_ewkt(value) -> str | None:
    """A POINT geometry (as assigned, WKT, or as loaded, EWKB) to one canonical EWKT text."""
    if value is None:
        return None
    try:
        if isinstance(value, WKBElement):
            crudo = bytes(value.data) if not isinstance(value.data, str) else bytes.fromhex(
                value.data
            )  # fmt: skip
            orden = "<" if crudo[0] == 1 else ">"
            (tipo,) = struct.unpack(orden + "I", crudo[1:5])
            inicio = 9 if tipo & 0x20000000 else 5  # EWKB carries the SRID before the point
            x, y = struct.unpack(orden + "dd", crudo[inicio : inicio + 16])
        elif isinstance(value, WKTElement | str):
            texto = value.data if isinstance(value, WKTElement) else value
            x, y = (float(n) for n in _NUM.findall(texto.split("POINT", 1)[1])[:2])
        else:
            return repr(value)
    except (IndexError, ValueError, struct.error):
        return repr(value)
    return f"SRID=4326;POINT({x!r} {y!r})"


def _omitido(obj, clave: str) -> bool:
    return clave in _SKIP and not (clave == "geom" and obj.__tablename__ in _GEOM_AUDITADA)


def _jsonable(value):
    if isinstance(value, WKBElement | WKTElement):
        return punto_ewkt(value)
    if value is None or isinstance(value, bool | int | float | str | list | dict):
        return value
    if isinstance(value, enum.Enum):
        return value.value
    if isinstance(value, datetime | date):
        return value.isoformat()
    if isinstance(value, uuid.UUID | Decimal):
        return str(value)
    return repr(value)


def _snapshot(obj, *, previous: bool = False) -> dict:
    state = inspect(obj)
    data = {}
    for attr in state.mapper.column_attrs:
        if _omitido(obj, attr.key):
            continue
        hist = state.attrs[attr.key].history
        if previous and hist.deleted:
            value = hist.deleted[0]
        elif previous and hist.unchanged:
            value = hist.unchanged[0]
        else:
            value = getattr(obj, attr.key)
        data[attr.key] = _jsonable(value)
    return data


def _changed(obj) -> bool:
    state = inspect(obj)
    return any(
        state.attrs[a.key].history.has_changes()
        for a in state.mapper.column_attrs
        if not _omitido(obj, a.key)
    )


def audit_bulk(session, objeto_tipo: str, detalle: dict, accion: str = "carga") -> None:
    """Core INSERT/UPDATE statements skip before_flush, so a bulk load leaves one summary row."""
    session.add(
        Auditoria(
            usuario_id=user_id_var.get(), accion=accion, objeto_tipo=objeto_tipo, despues=detalle
        )
    )


@event.listens_for(Session, "before_flush")
def _audit(session: Session, flush_context, instances) -> None:
    user_id = user_id_var.get()
    rows = []
    for obj in session.new:
        if isinstance(obj, Auditoria):
            continue
        if getattr(obj, "id", "") is None:
            obj.id = uuid.uuid4()  # assign now so the audit row can reference it
        rows.append(("crear", obj, None, _snapshot(obj)))
    for obj in session.dirty:
        if isinstance(obj, Auditoria) or not _changed(obj):
            continue
        rows.append(("actualizar", obj, _snapshot(obj, previous=True), _snapshot(obj)))
    for obj in session.deleted:
        if isinstance(obj, Auditoria):
            continue
        rows.append(("eliminar", obj, _snapshot(obj, previous=True), None))

    recolector = audit_rows_var.get()
    for accion, obj, antes, despues in rows:
        pk = inspect(obj).mapper.primary_key_from_instance(obj)
        fila = Auditoria(
            usuario_id=user_id,
            accion=accion,
            objeto_tipo=obj.__tablename__,
            objeto_id=str(pk[0]) if pk and pk[0] is not None else None,
            antes=antes,
            despues=despues,
        )
        session.add(fila)
        if recolector is not None:
            recolector.append(fila)
