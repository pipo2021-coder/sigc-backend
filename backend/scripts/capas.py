"""Downloads the map reference layers at the manifest's pinned commit and simplifies them.

Usage: make capas [FORZAR=1] [SIMULAR=1]. SIMULAR reloads the network, lists the moved blockades
and rolls back, writing no files. Writes data/capas/<id>.geojson (not versioned); a layer already
there is kept unless FORZAR is set. Downloaded files are data only: parsed as JSON, never run.
"""

import argparse
import asyncio
import json
from pathlib import Path
from urllib.parse import quote

import httpx
from sqlalchemy import exists, select, text

from app.core.config import settings
from app.core.context import user_id_var
from app.core.db import SessionLocal, engine
from app.integrations.abc import cliente
from app.models import TramoVial
from app.services.abc import LOCK_ABC
from app.services.aprobacion_automatica import usuario_sistema
from app.services.bloqueos import reubicar_bloqueos
from app.services.capas import archivo_capa, cargar_manifiesto, simplificar
from app.services.red_vial import cargar_red_vial
from app.services.servicios import cargar_servicios

RAW = "https://raw.githubusercontent.com/YoViajo/geodatos/{commit}/{archivo}"
# Layers the ABC service serves (fresher than the pinned YoViajo commit): id -> its route.
ABC = {
    "red_vial_fundamental": "capas/red-vial",
    "pavimentadas": "capas/pavimentada",
    "en_construccion": "capas/pavimento-construccion",
    "tierra_ripio": "capas/ripio",
    "retenes": "retenes.geojson",
    "estaciones_servicio": "gasolineras.geojson",
}
RED = "red_vial_fundamental"


async def _descargar(c: dict, m: dict, yoviajo: httpx.AsyncClient, abc) -> tuple[dict, int]:
    if abc is not None and c["id"] in ABC:
        fc = await cliente.geojson(abc, ABC[c["id"]])
        return fc, len(json.dumps(fc))
    r = await yoviajo.get(RAW.format(commit=m["commit"], archivo=quote(c["archivo"])))
    r.raise_for_status()
    return json.loads(r.content), len(r.content)


async def recargar_red(red: dict, salida: str, simular: bool) -> list[dict]:
    """Reloads the network and re-snaps the blockades as the system user, waiting for any ABC
    read in progress (it snaps against the network too). Commits unless simulating."""
    async with engine.connect() as lock:
        await lock.scalar(text("SELECT pg_advisory_lock(:k)"), {"k": LOCK_ABC})
        try:
            async with SessionLocal() as s:
                token = user_id_var.set((await usuario_sistema(s)).id)
                try:
                    print(f"red vial: {await cargar_red_vial(s, red, Path(salida))} tramos")
                    movidos = await reubicar_bloqueos(s)
                    await (s.rollback() if simular else s.commit())
                finally:
                    user_id_var.reset(token)
        finally:
            await lock.scalar(text("SELECT pg_advisory_unlock(:k)"), {"k": LOCK_ABC})
    return movidos


def _escribir(destino: Path, out: dict, n: int) -> None:
    Path(destino).write_text(json.dumps(out, ensure_ascii=False, separators=(",", ":")))
    mb = lambda n: f"{n / 1e6:.1f} MB"  # noqa: E731
    print(f"{destino.stem}: {mb(n)} -> {mb(destino.stat().st_size)}")


async def main(salida: str, forzar: bool, simular: bool) -> None:
    m = cargar_manifiesto(settings.capas_dir)
    red = None  # full-resolution network, in memory: only the map file is simplified
    mapa_red = None  # its map file waits for the DB commit: a failed reload changes no file
    abc = cliente.abrir() if settings.abc_api_url else None
    async with SessionLocal() as s:  # an empty network (fresh or reset DB) must load without FORZAR
        sin_red = not await s.scalar(select(exists().where(TramoVial.id.is_not(None))))
    try:
        async with httpx.AsyncClient(timeout=300, follow_redirects=True) as http:
            for c in m["capas"]:
                if simular and c["id"] != RED:
                    continue
                destino = archivo_capa(salida, c["id"])
                cargar = forzar or simular or (sin_red and c["id"] == RED)
                if destino.exists() and not cargar:
                    print(f"{c['id']}: ya estaba")
                    continue
                fc, n = await _descargar(c, m, http, abc)
                if c["id"] == RED:
                    red = fc
                if simular:
                    continue
                async with SessionLocal() as s:
                    out = await simplificar(s, fc, c["tipo"])
                if c["id"] == RED:
                    mapa_red = (destino, out, n)
                else:
                    _escribir(destino, out, n)
    finally:
        if abc is not None:
            await abc.aclose()
    if red is None:
        print("red vial: sin cambios (FORZAR=1 para recargarla)")
    else:
        movidos = await recargar_red(red, salida, simular)
        for b in movidos:
            print(
                f"bloqueo {b['id']} ruta {b['ruta']}: km {b['km_antes']} -> {b['km_despues']}"
                + (" FUERA DE LA RED" if b["fuera_de_red"] else "")
            )
        print(f"{len(movidos)} bloqueos movidos o fuera de la red")
        if simular:
            print("simulación: no se guardó nada")
        elif mapa_red:
            _escribir(*mapa_red)
    await engine.dispose()


async def _servicios() -> None:
    async with SessionLocal() as s:
        padron = Path(settings.catalogs_dir) / "unidades_educativas.json"
        cuenta = await cargar_servicios(
            s, settings.capas_dir, str(padron) if padron.exists() else None
        )
        await s.commit()
    print(", ".join(f"{t}: {n}" for t, n in cuenta.items()))
    await engine.dispose()


if __name__ == "__main__":
    p = argparse.ArgumentParser()
    p.add_argument("--salida", default=settings.capas_dir)
    p.add_argument("--forzar", action="store_true")
    p.add_argument("--simular", action="store_true")
    p.add_argument("--servicios", action="store_true", help="only load schools and health centres")
    a = p.parse_args()
    if a.servicios:
        asyncio.run(_servicios())
        raise SystemExit
    asyncio.run(main(a.salida, a.forzar, a.simular))
