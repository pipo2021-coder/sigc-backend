"""One-off, DEV ONLY - never run in production.

Escalations that reached Jefatura de Gabinete before `Escalamiento.tope_desde` existed are parked
with `cargo_id` at the TOPE cargo. This moves each back to the last responsible cargo
(`avisados[-2]`), one rung down, and records the arrival in `tope_desde`. Idempotent: a fixed row
no longer sits on a TOPE cargo, so a second run changes nothing.

  python -m scripts.fix_tope_dev [--dry-run]
"""

import argparse
import asyncio
import uuid

from sqlalchemy import select

from app.core.db import SessionLocal, engine
from app.models import Cargo, Escalamiento
from app.models.cargo import TOPE


async def fix(dry_run: bool) -> int:
    async with SessionLocal() as session:
        filas = (
            await session.execute(
                select(Escalamiento, Cargo)
                .join(Cargo, Cargo.id == Escalamiento.cargo_id)
                .where(
                    Escalamiento.resuelto_at.is_(None),
                    Escalamiento.escalon > 0,
                    Cargo.nivel.in_(TOPE),
                )
            )
        ).all()
        cambios = 0
        for esc, cargo in filas:
            if len(esc.avisados or []) < 2:
                print(f"skip {esc.id}: fewer than two avisados")
                continue
            previo = await session.get(Cargo, uuid.UUID(esc.avisados[-2]))
            if previo is None or previo.nivel in TOPE:
                print(f"skip {esc.id}: previous cargo is missing or also a TOPE cargo")
                continue
            print(
                f"{'would fix' if dry_run else 'fix'} {esc.id}: {cargo.nombre} -> {previo.nombre}, "
                f"escalon {esc.escalon} -> {esc.escalon - 1}"
            )
            cambios += 1
            if not dry_run:
                esc.tope_desde = esc.ultimo_aviso_at
                esc.cargo_id = previo.id
                esc.escalon -= 1
        if not dry_run:
            await session.commit()
        return cambios


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--dry-run", action="store_true", help="print the changes, write nothing")
    a = parser.parse_args()

    async def correr() -> int:
        try:
            return await fix(a.dry_run)
        finally:
            await engine.dispose()

    n = asyncio.run(correr())
    print(f"{n} escalation(s) {'would be ' if a.dry_run else ''}fixed.")


if __name__ == "__main__":
    main()
