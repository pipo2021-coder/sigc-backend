import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar

request_id_var: ContextVar[str | None] = ContextVar("request_id", default=None)
user_id_var: ContextVar[uuid.UUID | None] = ContextVar("user_id", default=None)
propuesta_id_var: ContextVar[uuid.UUID | None] = ContextVar("propuesta_id", default=None)
# When set, the audit hook appends every row it writes (to tie a system approval to its changes).
audit_rows_var: ContextVar[list | None] = ContextVar("audit_rows", default=None)


@contextmanager
def con_propuesta(propuesta_id: uuid.UUID) -> Iterator[None]:
    """Every log line inside the block carries `propuesta_id`; it is restored after."""
    token = propuesta_id_var.set(propuesta_id)
    try:
        yield
    finally:
        propuesta_id_var.reset(token)
