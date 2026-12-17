"""Calculated case risk: weighted factors in [0, 1], each one explained (plan 4c-4 ruling 9)."""

from dataclasses import dataclass
from datetime import date

from sqlalchemy import case, func, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.agents.riesgo import rubrica
from app.core.audit import audit_bulk
from app.core.config import settings
from app.core.dates import hoy_la_paz, plazo_efectivo
from app.models import Acuerdo, Caso, Compromiso, Demanda, RiesgoHistorial, Seguimiento
from app.models.demanda import EstadoCompromiso, EstadoDemanda
from app.services.estados import COMPROMISO_CERRADO, DEMANDA_SIN_RESPUESTA_PENDIENTE

# Risk from the conflict phase; an analyst's riesgo_manual always wins.
RIESGO_FASE = {
    "latente": 0.2,
    "manifiesta": 0.4,
    "confrontacion": 0.6,
    "violencia": 0.8,
    "crisis": 1.0,
}
TENDENCIA = {"crece": 1.0, "mantiene": 0.5, "decrece": 0.0}
PISO_ESCALADO = 0.4  # "medio" on the rubric's scale (nivel_de)


@dataclass
class Factores:
    fase: float | None
    tendencia: float | None
    reactivaciones: int
    incumplidos: int
    vencidos: int


def _componentes(f: Factores) -> list[tuple[str, float, float]]:
    """(factor, value in [0, 1], weight)."""
    return [
        ("fase", f.fase or 0.0, settings.riesgo_peso_fase),
        ("tendencia", f.tendencia or 0.0, settings.riesgo_peso_tendencia),
        ("reactivaciones", min(f.reactivaciones / 3, 1.0), settings.riesgo_peso_reactivaciones),
        ("incumplidos", min(f.incumplidos / 3, 1.0), settings.riesgo_peso_incumplidos),
        ("vencidos", min(f.vencidos / 3, 1.0), settings.riesgo_peso_vencidos),
    ]


def _suma(f: Factores) -> float:
    return min(1.0, sum(valor * peso for _, valor, peso in _componentes(f)))


def calcular(f: Factores) -> float | None:
    """The phase is a floor: follow-ups and items can raise the risk, never take it below it."""
    conteos = f.reactivaciones or f.incumplidos or f.vencidos
    if f.fase is None and f.tendencia is None and not conteos:
        return None
    return max(f.fase or 0.0, _suma(f))


def piso_fase(f: Factores) -> bool:
    """True when the phase floor, not the weighted sum, sets the risk."""
    return f.fase is not None and f.fase > _suma(f)


def explicar(f: Factores) -> list[dict]:
    return [
        {"factor": n, "valor": round(v, 3), "peso": p, "aporte": round(v * p, 3)}
        for n, v, p in _componentes(f)
    ]


async def factores(session: AsyncSession, caso: Caso) -> Factores:
    hoy = hoy_la_paz()
    demandas = await session.scalars(select(Demanda).where(Demanda.caso_id == caso.id))
    compromisos = await session.scalars(
        select(Compromiso)
        .join(Acuerdo, Acuerdo.id == Compromiso.acuerdo_id)
        .where(Acuerdo.caso_id == caso.id)
    )
    abiertos = [d for d in demandas if d.estado not in DEMANDA_SIN_RESPUESTA_PENDIENTE]
    abiertos_c = [c for c in compromisos if c.estado not in COMPROMISO_CERRADO]
    reactivaciones = await session.scalar(
        select(func.count()).where(Seguimiento.caso_id == caso.id, Seguimiento.reactiva)
    )
    return Factores(
        fase=RIESGO_FASE.get(caso.fase),
        tendencia=TENDENCIA.get(caso.tendencia),
        reactivaciones=reactivaciones or 0,
        incumplidos=sum(d.estado == EstadoDemanda.incumplida for d in abiertos)
        + sum(c.estado == EstadoCompromiso.incumplido for c in abiertos_c),
        vencidos=sum(
            1 for o in (*abiertos, *abiertos_c) if (p := plazo_efectivo(o)) is not None and p < hoy
        ),
    )


async def recalcular_riesgo(session: AsyncSession, caso: Caso) -> None:
    if caso.riesgo_estado != "formula":  # the agent's value is not overwritten by the formula
        return
    nuevo = calcular(await factores(session, caso))
    if caso.estado == "escalado":  # never below medio while escalated (Álvaro 2026-11-02)
        nuevo = max(nuevo or 0.0, PISO_ESCALADO)
    if nuevo is not None:
        nuevo = round(nuevo, 3)
    if nuevo != caso.riesgo_calculado:
        caso.riesgo_calculado = nuevo


def riesgo_vigente(caso: Caso) -> float | None:
    """Manual, else calculated, else from the phase."""
    for valor in (caso.riesgo_manual, caso.riesgo_calculado, RIESGO_FASE.get(caso.fase)):
        if valor is not None:
            return float(valor)
    return None


def nivel_de(valor: float | None) -> str | None:
    """The one number→level scale of the backend: the rubric's (25/50/75)."""
    return None if valor is None else rubrica.nivel_de(float(valor))


def nivel_vigente(caso: Caso) -> str | None:
    """The level in words the ficha and the list show: the rubric's level of the risk in force
    under manual priority or with no agent level, else the agent's."""
    vigente = riesgo_vigente(caso)
    if vigente is None:
        return None
    if caso.riesgo_manual is not None or not caso.riesgo_nivel:
        return rubrica.nivel_de(vigente)
    return caso.riesgo_nivel


# B3-17: it used to return None under manual priority or for formula-only cases, and every
# caller then applied its own 0.7/0.4 thresholds; kept as a name for the existing callers.
nivel_agente = nivel_vigente


def riesgo_vigente_sql(c=Caso):
    """SQL twin of `riesgo_vigente`; `c` is Caso or a subquery's `.c` with the same columns."""
    return func.coalesce(c.riesgo_manual, c.riesgo_calculado, case(RIESGO_FASE, value=c.fase))


async def guardar_historial(session: AsyncSession, hoy: date) -> int:
    """Upsert today's effective risk of every active case; returns the row count."""
    riesgo = riesgo_vigente_sql()
    filas = (
        await session.execute(
            select(Caso.id, riesgo).where(
                Caso.estado.not_in(("cerrado", "vigilancia")), riesgo.is_not(None)
            )
        )
    ).all()
    for i in range(0, len(filas), 5000):  # asyncpg caps bind parameters per statement
        ins = insert(RiesgoHistorial).values(
            [{"caso_id": c, "fecha": hoy, "riesgo": float(r)} for c, r in filas[i : i + 5000]]
        )
        await session.execute(
            ins.on_conflict_do_update(
                index_elements=["caso_id", "fecha"], set_={"riesgo": ins.excluded.riesgo}
            )
        )
    if filas:
        audit_bulk(session, "riesgo_historial", {"fecha": hoy.isoformat(), "filas": len(filas)})
    await session.commit()
    return len(filas)
