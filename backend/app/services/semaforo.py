"""Municipal risk traffic light: highest level among a municipio's active cases (one row per
owning institution, rule 8). The map endpoint recomputes the live view; this feeds the trend."""

from datetime import date

from sqlalchemy import delete, func, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.agents.riesgo.rubrica import nivel_de
from app.models import Caso, SemaforoMunicipio
from app.services.mapa import ACTIVO
from app.services.riesgo import riesgo_vigente_sql


async def calcular(session: AsyncSession, fecha: date) -> int:
    """Rewrites the snapshot of `fecha` (idempotent); returns the number of rows."""
    filas = (
        await session.execute(
            select(
                Caso.institucion_propietaria_id,
                Caso.municipio_ine,
                func.max(riesgo_vigente_sql()),
                func.count(),
            )
            .where(ACTIVO, Caso.municipio_ine.is_not(None))
            .group_by(Caso.institucion_propietaria_id, Caso.municipio_ine)
        )
    ).all()
    valores = [
        {
            "fecha": fecha,
            "institucion_id": inst,
            "codigo_ine": ine,
            "nivel": nivel_de(float(r)),
            "casos": n,
        }
        for inst, ine, r, n in filas
        if r is not None  # no scored case: no level to store (nivel is NOT NULL, absent = no data)
    ]
    await session.execute(delete(SemaforoMunicipio).where(SemaforoMunicipio.fecha == fecha))
    for i in range(0, len(valores), 2000):  # asyncpg caps bind parameters per statement
        await session.execute(insert(SemaforoMunicipio).values(valores[i : i + 2000]))
    await session.commit()
    return len(valores)
