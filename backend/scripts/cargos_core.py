"""Loads the cargo ladder from mdpyep-core. Usage: make cargos [APLICAR=1].

--correos loads the reviewed etl/output/cargos_correos.csv instead (make cargos-correos).
--titulares writes etl/output/cargos_titulares.csv; with --aplicar loads it (make cargos-titulares).

Without APLICAR it only writes the tree and the doubtful units to etl/output/ for review.
Cargos are created inactive: an admin activates them (PATCH /cargos) after loading phones.
"""

import argparse
import asyncio
import csv
from pathlib import Path

from sqlalchemy import select

from app.core.config import settings
from app.core.db import SessionLocal, engine
from app.core.logging import setup_logging
from app.integrations.core_rrhh import leer_estructura, leer_titulares
from app.models import Cargo, Entidad
from app.services.cargos_core import (
    aplicar_correos,
    aplicar_titulares,
    cargar,
    construir_arbol,
    titulares,
    titulares_csv,
)

SALIDA = Path("/etl/output")


def _csv(ruta: Path, filas: list[dict]) -> None:
    if not filas:
        ruta.unlink(missing_ok=True)
        return
    with ruta.open("w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=list(filas[0]))
        w.writeheader()
        w.writerows(filas)


async def _institucion(session):
    institucion_id = await session.scalar(
        select(Entidad.id).where(
            Entidad.nombre == settings.admin_institucion, Entidad.padre_id.is_(None)
        )
    )
    if institucion_id is None:
        raise SystemExit(f"No existe la entidad {settings.admin_institucion!r}: make seed")
    return institucion_id


async def correos() -> None:
    setup_logging()
    with (SALIDA / "cargos_correos.csv").open(encoding="utf-8") as f:
        filas = list(csv.DictReader(f))
    try:
        async with SessionLocal() as session:
            print(await aplicar_correos(session, filas, await _institucion(session)))
            await session.commit()
    finally:
        await engine.dispose()


async def titulares_cmd(aplicar: bool) -> None:
    """Without --aplicar: writes etl/output/cargos_titulares.csv for review (names stay in the
    file, never printed). With it: loads that reviewed CSV."""
    setup_logging()
    ruta = SALIDA / "cargos_titulares.csv"
    try:
        async with SessionLocal() as session:
            inst = await _institucion(session)
            if aplicar:
                with ruta.open(encoding="utf-8") as f:
                    print(await aplicar_titulares(session, list(csv.DictReader(f)), inst))
                await session.commit()
                return
            unidades, cargos_core = await leer_estructura()
            arbol, _ = construir_arbol(unidades, cargos_core)
            mapa = titulares(unidades, await leer_titulares())
            cargos = list(await session.scalars(select(Cargo).where(Cargo.institucion_id == inst)))
            filas = titulares_csv(arbol, mapa, cargos)
            SALIDA.mkdir(parents=True, exist_ok=True)
            _csv(ruta, filas)
            con = sum(1 for f in filas if f["titular"])
            print(f"{len(filas)} cargos, {con} con titular -> {ruta.name}; revisar y APLICAR=1")
    finally:
        await engine.dispose()


async def main(aplicar: bool) -> None:
    setup_logging()
    unidades, cargos = await leer_estructura()
    arbol, dudosos = construir_arbol(unidades, cargos)
    SALIDA.mkdir(parents=True, exist_ok=True)
    _csv(SALIDA / "cargos_core_arbol.csv", arbol)
    _csv(SALIDA / "cargos_core_dudosos.csv", dudosos)
    print(f"{len(arbol)} cargos, {len(dudosos)} dudosos -> etl/output/cargos_core_*.csv")
    if not aplicar:
        print("Simulación: nada se escribió en SIGC (APLICAR=1 para cargar).")
        return
    try:
        async with SessionLocal() as session:
            print(await cargar(session, arbol, await _institucion(session)))
            await session.commit()
    finally:
        await engine.dispose()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--aplicar", action="store_true")
    parser.add_argument("--correos", action="store_true")
    parser.add_argument("--titulares", action="store_true")
    a = parser.parse_args()
    if a.titulares:
        asyncio.run(titulares_cmd(a.aplicar))
    else:
        asyncio.run(correos() if a.correos else main(a.aplicar))
