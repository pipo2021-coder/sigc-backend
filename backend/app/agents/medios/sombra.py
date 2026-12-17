"""Shadow-triage report: where Haiku's verdict (`triaje_conflicto`) disagreed with Sonnet's.

`python -m app.agents.medios.sombra [--dias N]`: counts and the lost detections (id and title,
never the article). `activo` is switched on only after a week of `sombra` with none lost.
"""

import argparse
import asyncio
from datetime import timedelta

from sqlalchemy import func, select

from app.core.dates import ahora
from app.core.db import SessionLocal, engine
from app.models.medios import EstadoNoticia, Noticia

CONFLICTO = {EstadoNoticia.detectada, EstadoNoticia.otro_ministerio}  # Sonnet said "conflict"
LLEGARON_AL_MODELO = CONFLICTO | {EstadoNoticia.sin_conflicto, EstadoNoticia.error_ia}


async def discrepancias(session, dias: int = 7) -> dict:
    filas = (
        await session.execute(
            select(Noticia.id, Noticia.titulo, Noticia.estado, Noticia.triaje_conflicto)
            .where(
                Noticia.triaje_conflicto.is_not(None),
                Noticia.created_at >= ahora() - timedelta(days=dias),
            )
            .order_by(Noticia.created_at)
        )
    ).all()

    def lista(triaje: bool, estado: EstadoNoticia) -> list[dict]:
        return [
            {"id": str(i), "titulo": titulo, "estado": e.value}
            for i, titulo, e, t in filas
            if t is triaje and e == estado
        ]

    sin_veredicto = await session.scalar(
        select(func.count())
        .select_from(Noticia)
        .where(
            Noticia.triaje_conflicto.is_(None),
            Noticia.estado.in_(LLEGARON_AL_MODELO),
            Noticia.created_at >= ahora() - timedelta(days=dias),
        )
    )
    return {
        "sin_veredicto": sin_veredicto,
        "evaluadas": len(filas),
        "coinciden": sum(
            (e in CONFLICTO) if t else e == EstadoNoticia.sin_conflicto for _, _, e, t in filas
        ),
        "perdidas": lista(False, EstadoNoticia.detectada),
        "perdidas_otro": lista(False, EstadoNoticia.otro_ministerio),
        "sobrantes": lista(True, EstadoNoticia.sin_conflicto),
    }


async def main(dias: int) -> None:
    try:
        async with SessionLocal() as session:
            r = await discrepancias(session, dias)
    finally:
        await engine.dispose()
    print(f"Últimos {dias} días: {r['evaluadas']} evaluadas, {r['coinciden']} coinciden")
    print(f"Perdidas: {len(r['perdidas'])} detectadas, {len(r['perdidas_otro'])} otro ministerio")
    print(f"Sin veredicto de Haiku (nunca corrió): {r['sin_veredicto']}")
    print(f"Sobrantes (Haiku sí, Sonnet no): {len(r['sobrantes'])}")
    for p in r["perdidas"] + r["perdidas_otro"]:
        print(f"  {p['id']}  [{p['estado']}]  {p['titulo'] or '(sin título)'}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--dias", type=int, default=7)
    asyncio.run(main(parser.parse_args().dias))
