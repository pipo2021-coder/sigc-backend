"""Full analysis of cases already in SIGC, as if they had just arrived. Usage: make analizar.

Without APLICAR it only counts what is pending. With APLICAR=1 it fills missing demand
embeddings, queues the competence and evaluator agents for every pending item, and runs the
asociador. The case classifier needs nothing: Beat runs it every 15 minutes on any case
missing sector or phase. Agents only propose: an analyst approves in the inbox.

--viejos writes etl/output/casos_viejos.csv: every open demand and commitment with its
deadline and whether it has a response, for a one-off review before ESCALAMIENTO_DESDE.
"""

import argparse
import asyncio
import csv
from pathlib import Path

from app.core.config import settings
from app.core.dates import hoy_la_paz
from app.core.db import SessionLocal, engine
from app.core.logging import setup_logging
from app.services.reanalisis import casos_viejos, pendientes

SALIDA = Path("/etl/output/casos_viejos.csv")


def _csv(filas: list[dict]) -> None:
    SALIDA.parent.mkdir(parents=True, exist_ok=True)
    with SALIDA.open("w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=list(filas[0]) if filas else ["caso"])
        w.writeheader()
        w.writerows(filas)


async def main(aplicar: bool, viejos: bool) -> None:
    setup_logging()
    try:
        async with SessionLocal() as session:
            if viejos:
                filas = await casos_viejos(session, hoy_la_paz())
                _csv(filas)
                sin = sum(not f["tiene_respuesta"] for f in filas)
                print(
                    f"{len(filas)} pendientes, {sin} sin respuesta -> etl/output/casos_viejos.csv"
                )
                return
            if aplicar and settings.embeddings_enabled:
                from app.agents.normalizer.__main__ import build_embedder
                from app.services.embeddings import embeber_demandas

                print("embeddings:", await embeber_demandas(session, build_embedder()))
                await session.commit()
            p = await pendientes(session)
        print(f"competencia: {len(p['competencia'])} demandas; "
              f"evaluador: {len(p['evaluador'])} respuestas")  # fmt: skip
        if not aplicar:
            print("Simulación: nada se encoló (APLICAR=1 para analizar).")
            return
        from app.agents.competencia.tasks import proponer_competencia
        from app.agents.evaluador.tasks import evaluar_respuesta

        for i in p["competencia"]:
            proponer_competencia.delay(str(i))
        for i in p["evaluador"]:
            evaluar_respuesta.delay(str(i))
        from app.agents.asociador.agent import run as asociar

        async with SessionLocal() as session:
            print("asociador:", await asociar(session))
        print("Encolado: el worker genera las propuestas; revíselas en la bandeja.")
    finally:
        await engine.dispose()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--aplicar", action="store_true")
    parser.add_argument("--viejos", action="store_true")
    a = parser.parse_args()
    asyncio.run(main(a.aplicar, a.viejos))
