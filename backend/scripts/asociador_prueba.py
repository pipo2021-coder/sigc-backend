"""Asociador self-test over CÓDICE cases whose true route sheet is already known.

Each such case is judged as if the link did not exist; the verdicts are stored as historical
proposals (never applied) labelled `codice`: correct when the proposed NUR is one of the case's
own CÓDICE HDRs. The labels feed the precision measure. Calls are synchronous, so each one is
costed at twice the batch price against the same cap and spend key as the historical pass.

  make asociador-prueba ARGS=--simular   # estimate only, no call and no write
  make asociador-prueba
"""

import argparse
import asyncio
import math
from datetime import timedelta

from sqlalchemy import exists, func, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.agents.asociador import agent
from app.agents.asociador.schema import UNEN
from app.core.config import settings
from app.core.dates import LA_PAZ
from app.core.db import engine
from app.models import Caso, CasoHdr, Propuesta, StagingCodiceDocumento
from app.models.aprendizaje import FuenteEtiqueta
from app.models.base import Origen
from app.models.propuesta import EstadoPropuesta
from app.services.etiquetas import _guardar
from scripts.pasada_historica import CLAVE_GASTO, LOCK_KEY, _escribir, _leer, costo

CLAVE_HECHOS = "asociador_prueba_hechos"  # JSON list of case ids already reserved/judged
SALIDA_ESTIMADA = 400  # output tokens per call in the estimate


def estimar(usuario: str) -> float:
    """Synchronous call: twice the batch price (chars/3 input tokens)."""
    return 2 * costo((len(agent.PROMPT) + len(usuario)) / 3, SALIDA_ESTIMADA)


async def main(session: AsyncSession, *, simular: bool = False) -> dict[str, int]:
    """Runs under the historical pass's advisory lock (they share the spend key)."""
    # Session-level locks belong to one connection, so it gets its own, held for the whole run.
    async with engine.connect() as lock:
        if not await lock.scalar(text("SELECT pg_try_advisory_lock(:k)"), {"k": LOCK_KEY}):
            print("Otra pasada en curso, se omite.")
            return {}
        await lock.commit()  # do not sit idle in a transaction for the whole run
        try:
            return await _main(session, simular)
        finally:
            await lock.scalar(text("SELECT pg_advisory_unlock(:k)"), {"k": LOCK_KEY})


async def _main(session: AsyncSession, simular: bool) -> dict[str, int]:
    S = StagingCodiceDocumento
    hecha = exists().where(
        Propuesta.agente == agent.AGENTE, Propuesta.historica.is_(True),
        Propuesta.objeto_id == Caso.id,
    )  # fmt: skip
    verdaderas_de = exists().where(CasoHdr.caso_id == Caso.id, CasoHdr.origen == "codice")
    casos = list(
        await session.scalars(
            select(Caso)
            .where(Caso.origen == Origen.codice, verdaderas_de, ~hecha)
            .order_by(Caso.created_at, Caso.id)
        )
    )
    hechos = set(await _leer(session, CLAVE_HECHOS, []))
    casos = [c for c in casos if str(c.id) not in hechos]  # also those judged with no proposal
    conteo = {"casos": 0, "propuestas": 0, "correctas": 0, "encontradas": 0}
    gastado = 0.0  # this run's spend (estimates)
    if casos:
        fechas = {c.id: c.fecha_inicio or c.created_at.astimezone(LA_PAZ).date() for c in casos}
        lo = min(fechas.values()) - timedelta(days=agent.DIAS_CERCANIA)
        hi = max(fechas.values()) + timedelta(days=agent.DIAS_CERCANIA)
        fecha_doc = func.left(S.payload["fecha_creacion"].astext, 10)  # ISO dates compare as text
        ventana = select(S).where(
            S.payload["nur"].astext.is_not(None),
            fecha_doc >= lo.isoformat(), fecha_doc <= hi.isoformat(),
        )  # fmt: skip
        docs = agent.docs_ordenados(
            [e for f in await session.scalars(ventana) if (e := agent.doc_entry(f))]
        )
        senas = await agent.senas_casos(session, casos)
        demandas, organizaciones, municipios = await agent.textos_casos(session, casos)
        verdaderas: dict = {c.id: set() for c in casos}
        for caso_id, fuente, nur in await session.execute(
            select(CasoHdr.caso_id, CasoHdr.fuente, CasoHdr.nur).where(
                CasoHdr.caso_id.in_(list(verdaderas)), CasoHdr.origen == "codice"
            )
        ):
            verdaderas[caso_id].add((fuente, nur))
    # Read once: the advisory lock is held, so nobody else moves the spend meanwhile.
    acumulado = float(await _leer(session, CLAVE_GASTO, 0.0)) if casos else 0.0
    errores = 0  # provider errors in a row
    for caso in casos:
        if errores >= agent.MAX_ERRORES_SEGUIDOS:
            print("Errores seguidos del modelo: se interrumpe la prueba.")
            conteo["interrumpido"] = 1
            break
        cands = agent.candidatos(
            caso, fechas[caso.id], senas[caso.id], agent.cercanos(docs, fechas[caso.id]), set()
        )
        pedidos = [
            (
                c,
                agent.armar_usuario(
                    caso, demandas[caso.id], organizaciones.get(caso.id),
                    municipios.get(caso.municipio_ine), c,
                ),
            )
            for c in cands
        ]  # fmt: skip
        costo_caso = sum(estimar(u) for _, u in pedidos)
        if simular:
            gastado += costo_caso
            conteo["casos"] += bool(pedidos)
            continue
        # The whole case is reserved up front: a case stopped halfway would count as done.
        if acumulado + costo_caso > settings.pasada_tope_usd:
            print("Tope de gasto alcanzado: se detiene la prueba.")
            break
        if not pedidos:
            continue
        hechos.add(str(caso.id))
        acumulado += costo_caso
        gastado += costo_caso
        await _escribir(session, CLAVE_GASTO, acumulado)
        await _escribir(session, CLAVE_HECHOS, sorted(hechos))  # same commit as the reservation
        await session.commit()
        conteo["casos"] += 1
        encontrada = False
        for c, _ in pedidos:
            res = await agent.juzgar(
                caso, demandas[caso.id], organizaciones.get(caso.id),
                municipios.get(caso.municipio_ine), c,
            )  # fmt: skip
            if agent.error_proveedor(res):  # no proposal, no label: the case is retried
                errores += 1
                hechos.discard(str(caso.id))
                if errores >= agent.MAX_ERRORES_SEGUIDOS:
                    break
                continue
            errores = 0
            if res.datos is not None and res.datos.relacion not in UNEN:
                continue
            p = agent.nueva_propuesta(caso, c, res, historica=True)
            session.add(p)
            await session.flush()
            # No usable proposal (review/error) counts as incorrect, like a wrong NUR.
            correcta = (
                p.estado == EstadoPropuesta.pendiente and (c.fuente, c.nur) in verdaderas[caso.id]
            )
            await _guardar(
                session, p, FuenteEtiqueta.codice, correcta,
                {"verdaderas": sorted(n for _, n in verdaderas[caso.id])},
            )  # fmt: skip
            conteo["propuestas"] += 1
            conteo["correctas"] += correcta
            encontrada |= correcta
        conteo["encontradas"] += encontrada
        await _escribir(session, CLAVE_HECHOS, sorted(hechos))  # after any provider error
        await session.commit()  # per case: a crashed run resumes
    conteo["gasto_usd_centavos"] = math.ceil(gastado * 100)
    print(
        f"Casos: {conteo['casos']}. Propuestas: {conteo['propuestas']}. "
        f"Correctas: {conteo['correctas']}. Hojas verdaderas encontradas: "
        f"{conteo['encontradas']}. Gasto: ${gastado:.2f}"
        + (" (estimado; simulación, no se llamó a la IA)." if simular else ".")
    )
    return conteo


async def _cli(simular: bool) -> None:
    from app.core.db import SessionLocal

    try:
        async with SessionLocal() as session:
            await main(session, simular=simular)
    finally:
        await engine.dispose()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--simular", action="store_true", help="estimate only, no call, no write")
    asyncio.run(_cli(parser.parse_args().simular))
