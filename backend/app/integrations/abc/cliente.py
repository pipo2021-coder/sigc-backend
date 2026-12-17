"""Read-only client for the ABC transitabilidad service. Never logs or echoes the token."""

import asyncio
import time
from dataclasses import dataclass

import httpx

from app.core.config import settings
from app.services.salud import medir, registrar

ESTADO_CONFLICTO = "E"  # "NO TRANSITABLE POR CONFLICTOS SOCIALES"


class AbcError(Exception):
    pass


@dataclass
class EstadoAbc:
    sesion_valida: bool
    antiguedad_s: int | None
    error: str | None


def abrir(timeout: float = 60) -> httpx.AsyncClient:
    try:
        return httpx.AsyncClient(
            base_url=settings.abc_api_url,
            headers={"Authorization": f"Bearer {settings.abc_api_token}"},
            timeout=timeout,
        )
    except httpx.InvalidURL:
        # no call leaves: without this row the reading would fail every time unseen (B5-41)
        registrar("abc", False, 0, "ABC_API_URL no es una URL válida")
        raise AbcError("ABC_API_URL no es una URL válida") from None


async def _pedir(http: httpx.AsyncClient, path: str, **params):
    try:
        r = await http.get(path, params=params or None)
        r.raise_for_status()
        return r.json()
    except httpx.HTTPStatusError as e:
        raise AbcError(f"ABC respondió {e.response.status_code} en {path}") from None
    except (httpx.HTTPError, httpx.InvalidURL) as e:
        raise AbcError(f"ABC no disponible en {path}: {type(e).__name__}") from None
    except ValueError:
        raise AbcError(f"ABC devolvió JSON inválido en {path}") from None


class Lectura:
    """One reading of the ABC (its status and its events) is one row of Integraciones, good only
    if the SIGC could use it (B5-32): a 200 whose answer is thrown away is not «Arriba», and it
    must not count as a good call followed by a failed one."""

    def __init__(self):
        self.t0 = time.perf_counter()

    async def cerrar(self, error: str | None = None) -> None:
        ms = int((time.perf_counter() - self.t0) * 1000)
        await asyncio.to_thread(registrar, "abc", error is None, ms, error)


async def estado(http: httpx.AsyncClient) -> EstadoAbc:
    d = await _pedir(http, "/api/status")  # measured by the reading it belongs to (`Lectura`)
    data, sesion = (d.get("data") or {}, d.get("session") or {}) if isinstance(d, dict) else (0, 0)
    if not (isinstance(data, dict) and isinstance(sesion, dict)):
        raise AbcError("ABC devolvió un estado inesperado")
    return EstadoAbc(
        sesion_valida=bool(sesion.get("valid")),
        antiguedad_s=data.get("ageSeconds"),
        error=data.get("lastError"),
    )


async def eventos_conflicto(http: httpx.AsyncClient) -> list[dict]:
    d = await _pedir(http, "/api/eventos", codigo_estado=ESTADO_CONFLICTO)
    if not isinstance(d, list):
        raise AbcError("ABC devolvió eventos con forma inesperada")
    return [e for e in d if (e.get("estado") or {}).get("codigo_estado") == ESTADO_CONFLICTO]


async def geojson(http: httpx.AsyncClient, ruta: str) -> dict:
    # under its own key: the daily layers are not a reading of the blockades (`Lectura`)
    async with medir("abc_capas"):
        d = await _pedir(http, f"/api/{ruta}")
    if not isinstance(d, dict):
        raise AbcError(f"ABC devolvió {ruta} con forma inesperada")
    return d
