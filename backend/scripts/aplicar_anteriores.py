"""One-off: applies the proposals left pending from before automatic mode (spec decision 6).

Usage: python -m scripts.aplicar_anteriores [--contar]   (make aplicar-anteriores ARGS=--contar)
Case creation is only marked `anterior` and stays for a person. `--contar` writes nothing.
"""

import argparse
import asyncio

from app.core.db import SessionLocal, engine
from app.core.logging import setup_logging
from app.services.aprobacion_automatica import aplicar_pendientes


async def main(contar: bool) -> None:
    setup_logging()
    try:
        async with SessionLocal() as session:
            print(await aplicar_pendientes(session, contar=contar))
    finally:
        await engine.dispose()


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--contar", action="store_true", help="count only, write nothing")
    asyncio.run(main(ap.parse_args().contar))
