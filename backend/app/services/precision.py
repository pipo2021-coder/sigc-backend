"""Measured precision per (agent, proposal type) from the labels (auto-approval, eval gate)."""

import asyncio
import json
import sys
import uuid
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path

from sqlalchemy import and_, func, not_, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.dates import hoy_la_paz
from app.models import Etiqueta, Propuesta

# Measurement only: the system applies every type (aprobacion_automatica) whatever these say.
REVERSIBLES = {
    ("classifier", "clasificacion_caso_existente"),
    ("competencia", "competencia_demanda"),
    ("riesgo", "riesgo_caso"),
    ("asociador", "asociacion_hdr"),
    ("detector", "caso_codice"),  # undone by deleting the case it opened (reversion.py)
}
# Historical riesgo read the case as it is today, outcome included: measured, never trusted.
SOLO_VIVAS = {("riesgo", "riesgo_caso")}
# One case is right only if all its labelled proposals are (a case = several proposals).
TODAS_POR_OBJETO = {("asociador", "asociacion_hdr")}
# Extra floor of live labels, on top of MINIMO, for types whose history is a weak proxy.
MINIMO_VIVAS: dict[tuple[str, str], int] = {
    ("asociador", "asociacion_hdr"): 30,
    ("detector", "caso_codice"): 30,
}
# Out of the asociador measure: the rule-based generations (retired) and the SIMAT-cited links
# (no AI judgement, so they say nothing about the judge that auto-approval would trust).
LEGADO_ASOCIADOR = ("reglas_v1", "reglas_v2")
CITADA = "citada_en_simat"
UMBRAL = 0.95
MINIMO = 100
TENDENCIA_DIAS = 30  # B5-70: the last 30 days of labels against the 30 before
RAIZ = Path(__file__).resolve().parents[3]


@dataclass
class Medida:
    agente: str
    objeto_tipo: str
    n: int = 0  # for SOLO_VIVAS types, live labels only
    aciertos: int = 0
    n_historico: int = 0  # historical-pass labels: inside n, except for SOLO_VIVAS types
    aciertos_historico: int = 0
    n_vivas: int = 0  # live labels, for every type
    aciertos_vivas: int = 0
    ultimos_errores: list[uuid.UUID] = field(default_factory=list)
    por_fuente: dict[str, int] = field(default_factory=dict)  # B5-65: what `etiquetadas` is
    reciente: tuple[int, int] = (0, 0)  # (n, right) labelled in the last TENDENCIA_DIAS
    anterior: tuple[int, int] = (0, 0)  # and in the TENDENCIA_DIAS before those

    @property
    def precision(self) -> float | None:
        return self.aciertos / self.n if self.n else None

    @property
    def precision_vivas(self) -> float | None:
        return self.aciertos_vivas / self.n_vivas if self.n_vivas else None

    @property
    def etiquetadas(self) -> int:
        """Labelled objects, live and historical."""
        solo_vivas = (self.agente, self.objeto_tipo) in SOLO_VIVAS
        return self.n + (self.n_historico if solo_vivas else 0)

    @property
    def motivo_no_elegible(self) -> str | None:
        """Why the system may not approve this type alone, in plain Spanish; None if it may."""
        if self.n < MINIMO:
            return f"Faltan {MINIMO - self.n} casos para llegar a {MINIMO}"
        if self.precision < UMBRAL:
            return f"Acierta menos de {round(UMBRAL * 100)} de cada 100"
        minimo_vivas = MINIMO_VIVAS.get((self.agente, self.objeto_tipo))
        if minimo_vivas is not None:
            if self.n_vivas < minimo_vivas:
                faltan = minimo_vivas - self.n_vivas
                return f"Faltan {faltan} decisiones reales para llegar a {minimo_vivas}"
            if self.precision_vivas < UMBRAL:
                return f"Con casos reales acierta menos de {round(UMBRAL * 100)} de cada 100"
        return None

    @property
    def elegible(self) -> bool:
        return self.motivo_no_elegible is None


async def precision_por_tipo(session: AsyncSession) -> list[Medida]:
    """One label per objeto_id: the newest proposal wins, historical or live. For SOLO_VIVAS
    types the newest live one wins and historical labels are counted apart (Ruling O). For
    TODAS_POR_OBJETO types each (object, live|historical) group is one case, right only if
    all its labelled proposals are."""
    filas = await session.execute(
        select(
            Propuesta.id,
            Propuesta.agente,
            Propuesta.objeto_tipo,
            Propuesta.objeto_id,
            Etiqueta.correcta,
            Propuesta.historica,
            Propuesta.created_at,
            Etiqueta.fuente,
            Etiqueta.created_at.label("etiquetada"),
        )
        .join(Etiqueta, Etiqueta.propuesta_id == Propuesta.id)
        .where(
            Propuesta.objeto_id.is_not(None),
            # B5-65: "nobody corrected it in 7 days" labels (written until 12/11/2026) are not read
            func.coalesce(Etiqueta.detalle["implicita"].astext, "") != "true",
            not_(
                and_(
                    Propuesta.agente == "asociador",
                    Propuesta.objeto_tipo == "asociacion_hdr",
                    or_(
                        func.coalesce(Propuesta.version_prompt, "").in_(LEGADO_ASOCIADOR),
                        func.coalesce(Propuesta.contenido["relacion"].astext, "") == CITADA,
                    ),
                )
            ),
        )
        .order_by(Propuesta.created_at.desc(), Propuesta.id)  # newest first
    )
    por_objeto: dict[tuple, list] = {}
    for fila in filas:
        por_objeto.setdefault(tuple(fila[1:4]), []).append(fila)
    medidas: dict[tuple[str, str], Medida] = {}
    hoy = datetime.now(UTC)
    for (agente, tipo, _), filas_ in por_objeto.items():
        m = medidas.setdefault((agente, tipo), Medida(agente, tipo))
        # (the row that stands for the unit, correct) per counted unit
        if (agente, tipo) in TODAS_POR_OBJETO:
            contadas = []
            for historica in (False, True):
                grupo = [f for f in filas_ if f.historica == historica]
                if grupo:
                    malas = [f for f in grupo if not f.correcta]
                    contadas.append((malas[0] if malas else grupo[0], not malas))
        else:
            nuevas = {}  # newest of each kind (live, historical)
            for f in filas_:
                nuevas.setdefault(f.historica, f)
            if (agente, tipo) in SOLO_VIVAS:
                for f in nuevas.values():
                    if f.historica:
                        m.n_historico += 1
                        m.aciertos_historico += f.correcta
                nuevas = {h: f for h, f in nuevas.items() if not h}
            else:
                nuevas = {None: max(nuevas.values(), key=lambda f: f.created_at)}
            contadas = [(f, f.correcta) for f in nuevas.values()]
        for f, correcta in contadas:
            m.n += 1
            m.aciertos += correcta
            if f.historica:
                m.n_historico += 1
                m.aciertos_historico += correcta
            else:
                m.n_vivas += 1
                m.aciertos_vivas += correcta
            if not correcta:
                m.ultimos_errores = [*m.ultimos_errores, f.id][-5:]
            m.por_fuente[f.fuente.value] = m.por_fuente.get(f.fuente.value, 0) + 1
            edad = (hoy - f.etiquetada).days
            if edad < TENDENCIA_DIAS:
                m.reciente = (m.reciente[0] + 1, m.reciente[1] + correcta)
            elif edad < 2 * TENDENCIA_DIAS:
                m.anterior = (m.anterior[0] + 1, m.anterior[1] + correcta)
    return list(medidas.values())


async def registrar_real(
    session: AsyncSession, agente: str, ruta: Path = RAIZ / "evals/resultados"
) -> dict:
    """Appends a metrics-only `real` record to the agent's results file (the gate's baseline)."""
    medidas = [m for m in await precision_por_tipo(session) if m.agente == agente]
    n = sum(m.n for m in medidas)
    if not n:
        raise ValueError(f"{agente}: no hay propuestas etiquetadas.")
    version = await session.scalar(
        select(Propuesta.version_prompt)
        .where(Propuesta.agente == agente, Propuesta.version_prompt.is_not(None))
        .order_by(Propuesta.created_at.desc())
        .limit(1)
    )
    registro = {
        "set": "real",
        "prompt_version": version,
        "modelo": settings.llm_model,
        "fecha": hoy_la_paz().isoformat(),
        "n": n,
        "precision": round(sum(m.aciertos for m in medidas) / n, 4),
    }
    destino = ruta / f"{agente}.json"
    # B5-71: an agent never measured (normalizer, asociador) starts its file here
    datos = (
        json.loads(destino.read_text()) if destino.exists() else {"agente": agente, "registros": []}
    )
    datos["registros"].append(registro)
    destino.write_text(json.dumps(datos, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
    return registro


async def _main(agente: str) -> None:
    from app.core.db import SessionLocal

    async with SessionLocal() as s:
        print(await registrar_real(s, agente))


if __name__ == "__main__":
    asyncio.run(_main(sys.argv[1]))
