"""Short in-process memo for slow, read-mostly endpoints (per backend worker, not shared)."""

import time
from collections.abc import Awaitable, Callable, Hashable
from typing import Any

_MAX = 256
_DATOS: dict[Hashable, tuple[float, Any]] = {}


async def memo(clave: Hashable, ttl_s: float, calcular: Callable[[], Awaitable[Any]]) -> Any:
    ahora = time.monotonic()
    hit = _DATOS.get(clave)
    if hit and ahora - hit[0] < ttl_s:
        return hit[1]
    valor = await calcular()
    if len(_DATOS) >= _MAX:  # shortcut: drop all instead of LRU; entries are cheap to rebuild
        _DATOS.clear()
    _DATOS[clave] = (ahora, valor)
    return valor


def limpiar() -> None:
    _DATOS.clear()
