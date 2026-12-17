"""Historical pass over the 2026 CÓDICE pliegos (spec: Pasada histórica), by Anthropic's Message
Batches API under a hard spending cap.

Tranches newest first: detector over the documents that pass the keyword filter, then
competencia and riesgo over the cases of the detected pliegos. No classifier: a historical
classification can never be labelled (no CÓDICE points, never reviewed), so it is not paid for.
Each agent's own builders, schemas and post-processing are reused. Proposals are stored with
`historica = true`: only measured, never applied, reviewed or auto-approved. The spend is kept
in `configuracion` so a re-run continues it.

  make pasada-historica ARGS=--simular   # plan and estimate, no API call
  make pasada-historica                  # real run, approved by Álvaro first
"""

import argparse
import asyncio
import json
from collections import Counter
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime
from types import SimpleNamespace

from pydantic import BaseModel, ValidationError
from sqlalchemy import exists, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.agents import llm
from app.agents.competencia import agent as competencia
from app.agents.competencia.schema import Competencia
from app.agents.detector import agent as detector
from app.agents.detector.schema import DeteccionV3
from app.agents.normalizer.agent import load_context
from app.agents.riesgo import agent as riesgo
from app.agents.riesgo.schema import EvaluacionRiesgo
from app.core.config import settings
from app.core.dates import LA_PAZ
from app.core.db import engine
from app.models import Caso, Demanda, Propuesta, StagingCodiceDocumento
from app.models.aprendizaje import Configuracion
from app.services import etiquetas, gasto_ia, precision
from app.services.ejemplos import cargar, con_ejemplos
from app.services.filtro_detector import palabras_activas
from app.services.hdr import hdr_con_caso

TRAMOS = [("2026-08-01", "2026-11-01"), ("2026-05-01", "2026-08-01"), ("2026-01-01", "2026-05-01")]
MODELO = "claude-sonnet-5-5"
# JSON answers are short. The estimate takes SALIDA_ESTIMADA output tokens and chars/3 input
# tokens per request: a long answer adds at most (MAX_TOKENS - SALIDA_ESTIMADA) * $5/M = $0.01 per
# request, and denser input than chars/3 adds the rest. A batch that would pass the cap is cut
# to the headroom minus MARGEN, which absorbs that overshoot.
MAX_TOKENS = 4_000
PRECIO_ENTRADA, PRECIO_SALIDA = 1.0, 5.0  # USD per million tokens, batch rates
SALIDA_ESTIMADA = 2_000  # output tokens per request in the estimate
MARGEN = 1.0  # USD left free when a batch is cut to fit the cap
CLAVE_GASTO = "pasada_historica_gasto"  # spend (reservations included), only ever added to
CLAVE_EVALUADOS = "pasada_historica_evaluados"  # staging id -> detector verdict, so not re-sent
CLAVE_LOTES = "pasada_historica_lotes"  # submitted batches, so a crashed run collects them
ESPERA = 60  # seconds between polls
LOCK_KEY = 4_200_130  # advisory lock: one pass at a time, real or simulated
# The types a historical proposal can get a label for; the pass stops when each has MINIMO.
ETIQUETABLES = sorted(
    t for t in precision.REVERSIBLES if t[0] not in ("classifier", "asociador", "detector")
)
# To correct the stored spend by hand (e.g. after checking the invoice), edit
# configuracion.valor where clave = 'pasada_historica_gasto' with no pass running.


@dataclass
class Pedido:
    custom_id: str
    sistema: str
    usuario: str
    esquema: type[BaseModel]
    contexto: dict | None
    guardar: Callable[[llm.Resultado], Awaitable[None]]

    def params(self) -> dict:
        # No temperature/top_p/top_k, no thinking, no prefill: rejected or 400 on this model.
        return {
            "model": MODELO,
            "max_tokens": MAX_TOKENS,
            "system": self.sistema,
            "messages": [{"role": "user", "content": self.usuario}],
            "output_config": {"effort": "low"},
        }


def costo(entrada: float, salida: float) -> float:
    # shortcut: cache_creation/cache_read tokens are not costed; no cache_control is sent, so they
    # are 0. Add them at 1.25x / 0.1x of the input price if caching is ever turned on.
    return entrada / 1e6 * PRECIO_ENTRADA + salida / 1e6 * PRECIO_SALIDA


def estimar(pedidos: list[Pedido]) -> float:
    """chars/3 input tokens plus SALIDA_ESTIMADA output tokens per request."""
    return sum(costo((len(p.sistema) + len(p.usuario)) / 3, SALIDA_ESTIMADA) for p in pedidos)


def ajustar(pedidos: list, disponible: float) -> list:
    """All of them if they fit `disponible`; else the longest prefix within it minus MARGEN."""
    if estimar(pedidos) <= disponible:
        return pedidos
    n = 0
    while n < len(pedidos) and estimar(pedidos[: n + 1]) <= disponible - MARGEN:
        n += 1
    return pedidos[:n]


def validar(texto: str, esquema: type[BaseModel], contexto: dict | None):
    """The live path's parser (llm.parsear), without its repair call. Returns (datos, error)."""
    try:
        return llm.parsear(texto, esquema, contexto), None
    except ValidationError as e:
        return None, str(e)


async def _leer(session: AsyncSession, clave: str, defecto):
    valor = await session.scalar(select(Configuracion.valor).where(Configuracion.clave == clave))
    return json.loads(valor) if valor is not None else defecto


async def _escribir(session: AsyncSession, clave: str, valor) -> None:
    fila = await session.get(Configuracion, clave)
    if fila is None:
        session.add(Configuracion(clave=clave, valor=json.dumps(valor)))
    else:
        fila.valor = json.dumps(valor)


async def _hay_historica(session: AsyncSession, objeto_tipo: str, objeto_id) -> bool:
    return await session.scalar(
        select(
            exists().where(
                Propuesta.historica.is_(True),
                Propuesta.objeto_tipo == objeto_tipo,
                Propuesta.objeto_id == objeto_id,
            )
        )
    )


class Pasada:
    def __init__(self, session, cliente, tope, simular, lector, espera):
        self.s, self.cliente, self.tope = session, cliente, tope
        self.simular, self.lector, self.espera = simular, lector, espera
        self.estimado = 0.0  # what --simular would send
        self.evaluados: dict[str, str] = {}

    def _guardar_historica(self, p: Propuesta) -> None:
        p.historica = True
        self.s.add(p)

    async def gasto(self) -> float:
        """The stored spend, read fresh (the cap check runs under the advisory lock)."""
        return float(await _leer(self.s, CLAVE_GASTO, 0.0))

    async def sumar(self, delta: float) -> None:
        """Adds `delta` to the stored spend and commits; never overwrites it."""
        fila = await self.s.get(
            Configuracion, CLAVE_GASTO, with_for_update=True, populate_existing=True
        )
        if fila is None:
            self.s.add(Configuracion(clave=CLAVE_GASTO, valor=json.dumps(delta)))
        else:
            fila.valor = json.dumps(float(fila.valor) + delta)
        await self.s.commit()

    async def preparar(self) -> None:
        self.evaluados = await _leer(self.s, CLAVE_EVALUADOS, {})
        self.ctx = await load_context(self.s)
        self.destinos = await detector.destinos_del_detector(self.s)
        self.listas, self.contexto_det = await detector.listas_v3(self.s, self.destinos)
        self.pool = await cargar(self.s, detector.AGENTE, detector.OBJETO, cache={})
        self.palabras = await palabras_activas(self.s)
        self.cache: dict = {}
        self.textos: dict[tuple, str] = {}

    async def completos(self) -> bool:
        n = {
            (m.agente, m.objeto_tipo): m.etiquetadas
            for m in await precision.precision_por_tipo(self.s)
        }
        for agente, tipo in ETIQUETABLES:
            print(f"  {agente}/{tipo}: {n.get((agente, tipo), 0)} etiquetadas")
        return all(n.get(t, 0) >= precision.MINIMO for t in ETIQUETABLES)

    async def lote(self, pedidos: list[Pedido], tramo: int, nombre: str) -> bool:
        """Sends what fits under the cap (all, or cut to the headroom) and stores the results.
        False when not all of it was sent: the cap is reached and the run stops."""
        if not pedidos:
            return True
        if not self.simular and not await gasto_ia.presupuesto_disponible(self.s):
            print(f"Tramo {tramo}: {nombre} se omite: presupuesto mensual de IA agotado")
            return False  # the same monthly cap as the live agents (B3-20)
        gasto = await self.gasto() + self.estimado
        enviar = ajustar(pedidos, self.tope - gasto)
        if not enviar:
            print(
                f"Tramo {tramo}: {nombre} se omite ({len(pedidos)} pedidos, estimado "
                f"${estimar(pedidos):.2f}): acumulado ${gasto:.2f} de ${self.tope:g}"
            )
            return False
        if len(enviar) < len(pedidos):
            print(f"Tramo {tramo}: {nombre} recortado a {len(enviar)} de {len(pedidos)} pedidos")
        estimado = estimar(enviar)
        if self.simular:
            self.estimado += estimado
            print(f"  {nombre}: se enviarían {len(enviar)} pedidos, estimado ${estimado:.2f}")
            return len(enviar) == len(pedidos)
        await self.sumar(estimado)  # reserved: a crash after sending still counts
        try:
            lote = await self.cliente.messages.batches.create(
                requests=[{"custom_id": p.custom_id, "params": p.params()} for p in enviar]
            )
        except Exception:
            await self.sumar(-estimado)  # nothing was submitted
            raise
        registro = {
            "tramo": tramo, "nombre": nombre, "id": lote.id, "estimado": estimado,
            "estado": "pendiente",
        }  # fmt: skip
        await _escribir(self.s, CLAVE_LOTES, [*await _leer(self.s, CLAVE_LOTES, []), registro])
        await self.s.commit()
        print(f"Tramo {tramo}: {nombre} enviado, lote {lote.id} ({len(enviar)} pedidos)")
        await self.recoger(registro, enviar)
        return len(enviar) == len(pedidos)

    async def recoger(self, registro: dict, pedidos: list[Pedido]) -> None:
        """Waits for a submitted batch, stores its results and swaps its reservation for the
        actual cost. Results with no request in `pedidos` are costed but not stored."""
        lotes = self.cliente.messages.batches
        por_id = {p.custom_id: p for p in pedidos}
        while (await lotes.retrieve(registro["id"])).processing_status != "ended":  # noqa: ASYNC110
            await asyncio.sleep(self.espera)  # polling a remote job: no event to wait on
        gastado, fallos = 0.0, Counter()
        async for r in await lotes.results(registro["id"]):  # any order: keyed by custom_id
            if r.result.type != "succeeded":
                fallos[r.result.type] += 1  # errored, canceled, expired: not billed, re-sent later
                continue
            msg = r.result.message
            gastado += costo(msg.usage.input_tokens, msg.usage.output_tokens)
            p = por_id.get(r.custom_id)
            if p is None:
                continue
            texto = "".join(b.text for b in msg.content if b.type == "text")
            datos, error = validar(texto, p.esquema, p.contexto)
            tokens = msg.usage.input_tokens + msg.usage.output_tokens
            await p.guardar(llm.Resultado(datos, 1, tokens, error))
        await _escribir(self.s, CLAVE_EVALUADOS, self.evaluados)
        lista = await _leer(self.s, CLAVE_LOTES, [])
        for x in lista:
            if x["id"] == registro["id"]:
                x["estado"] = "terminado"
        await _escribir(self.s, CLAVE_LOTES, lista)
        await self.s.commit()
        await self.sumar(gastado - registro["estimado"])
        await etiquetas.etiquetar_todo(self.s)
        await self.s.commit()
        tramo = registro["tramo"]
        print(
            f"Tramo {tramo}: ${gastado:.2f} gastado, acumulado ${await self.gasto():.2f} "
            f"de ${self.tope:g}"
        )
        if fallos:
            sin = ", ".join(f"{k}={v}" for k, v in sorted(fallos.items()))
            print(f"Tramo {tramo}: sin respuesta {sin}")
        await self.completos()

    async def reanudar(self, tramos) -> None:
        """Collects the batches a crashed run submitted, without sending them again."""
        for registro in await _leer(self.s, CLAVE_LOTES, []):
            if registro["estado"] != "pendiente":
                continue
            print(f"Tramo {registro['tramo']}: se recoge el lote pendiente {registro['id']}")
            desde, hasta = tramos[registro["tramo"] - 1]
            await self.recoger(registro, await self.pedidos(registro["nombre"], desde, hasta))

    async def _documentos(self, desde: str, hasta: str) -> list[StagingCodiceDocumento]:
        S = StagingCodiceDocumento
        fecha = S.payload["fecha_creacion"].astext
        filas = await self.s.scalars(
            select(S).where(fecha >= desde, fecha < hasta).order_by(fecha.desc(), S.id)
        )
        return [
            f
            for f in filas
            if f.payload.get("nur")
            and detector.pasa_filtro(f.payload.get("referencia"), self.palabras)
        ]

    async def _texto_hdr(self, fila) -> str | None:
        clave = (fila.archivo, fila.payload["nur"])
        if clave not in self.textos:
            try:
                self.textos[clave] = await asyncio.to_thread(self.lector, *clave)
            except Exception as e:  # CÓDICE hiccup: the document waits for a re-run
                print(f"  sin texto de la HDR {clave[1]} ({type(e).__name__}), se omite")
                return None
        return self.textos[clave]

    async def pedidos_detector(self, filas) -> list[Pedido]:
        pedidos = []
        for f in filas:
            if str(f.id) in self.evaluados:
                continue
            texto = await self._texto_hdr(f)
            if texto is None:
                continue

            async def guardar(res, f=f, texto=texto):
                d = res.datos
                self.evaluados[str(f.id)] = d.tipo if d else "invalido"
                if d is not None and d.tipo == "otro":
                    return
                contenido, revisar = detector.armar_contenido(f, res, self.ctx, texto, self.pool)
                self._guardar_historica(
                    detector.nueva_propuesta(f, res, contenido, revisar, self.destinos)
                )

            pedidos.append(
                Pedido(
                    f"det-{f.id.hex}",
                    detector.PROMPT,
                    detector.armar_usuario(f, texto, self.listas, self.pool),
                    DeteccionV3,
                    self.contexto_det,
                    guardar,
                )
            )
        return pedidos

    async def pedidos_casos(self, caso_ids) -> list[Pedido]:
        """Riesgo and competencia per case, unless already proposed historically."""
        pedidos = []
        ahora = datetime.now(LA_PAZ)
        for caso_id in caso_ids:
            # RIESGO_ACTIVO off: no risk request, as for the live agent (B3-20).
            if settings.riesgo_activo and not await _hay_historica(self.s, riesgo.OBJETO, caso_id):
                caso = await self.s.get(Caso, caso_id)  # a precedent failure may roll back
                usuario, parecidos, ej = await riesgo.preparar(
                    self.s, caso, ahora, None, self.cache
                )

                async def guardar_rsg(res, caso_id=caso_id, u=usuario, par=parecidos, ej=ej):
                    p = riesgo.nueva_propuesta(caso_id, res, u, par, ej, ahora.date())
                    self._guardar_historica(p)

                pedidos.append(
                    Pedido(
                        f"rsg-{caso_id.hex}", riesgo.PROMPT, con_ejemplos(usuario, ej),
                        EvaluacionRiesgo, None, guardar_rsg,
                    )
                )  # fmt: skip
            caso = await self.s.get(Caso, caso_id)
            demandas = await self.s.scalars(
                select(Demanda).where(Demanda.caso_id == caso_id).order_by(Demanda.numero)
            )
            for d in list(demandas):
                if await _hay_historica(self.s, competencia.OBJETO, d.id):
                    continue
                preparado = await competencia.preparar(self.s, d, caso, self.cache)
                if preparado is None:
                    continue
                usuario, contexto, ej = preparado
                d = SimpleNamespace(id=d.id, caso_id=d.caso_id)  # outlives a rollback

                async def guardar_cmp(res, d=d, ej=ej):
                    self._guardar_historica(competencia.nueva_propuesta(d, res, ej))

                pedidos.append(
                    Pedido(
                        f"cmp-{d.id.hex}", competencia.PROMPT, usuario, Competencia, contexto,
                        guardar_cmp,
                    )
                )  # fmt: skip
        return pedidos

    async def pedidos(self, nombre: str, desde: str, hasta: str) -> list[Pedido]:
        """The requests of one batch of a tranche ("detector" or "casos")."""
        filas = await self._documentos(desde, hasta)
        if nombre == "detector":
            print(f"  {len(filas)} documentos pasan el filtro")
            return await self.pedidos_detector(filas)
        if self.simular:  # no verdicts without calling: every document with a case (upper bound)
            pliegos = filas
        else:
            pliegos = [f for f in filas if self.evaluados.get(str(f.id)) == "pliego"]
        caso_ids = []
        for f in pliegos:
            cid = await hdr_con_caso(self.s, f.archivo, f.payload["nur"])
            if cid is not None and cid not in caso_ids:
                caso_ids.append(cid)
        nota = " (cota superior: todo documento con caso)" if self.simular else ""
        print(f"  {len(caso_ids)} casos de pliegos detectados{nota}")
        return await self.pedidos_casos(caso_ids)

    async def tramo(self, n: int, desde: str, hasta: str) -> bool:
        """False when the cap stopped it."""
        print(f"Tramo {n} ({desde} a {hasta})")
        for nombre in ("detector", "casos"):
            if not await self.lote(await self.pedidos(nombre, desde, hasta), n, nombre):
                return False
        return True


async def correr(
    session: AsyncSession,
    cliente,
    *,
    tope: float,
    simular: bool = False,
    lector=None,
    tramos=TRAMOS,
    espera: float = ESPERA,
) -> float | None:
    """Runs (or, with `simular`, only plans) the pass; returns the stored spend, or None when
    another pass holds the lock."""
    # Session-level locks belong to one connection, so it gets its own, held for the whole run.
    async with engine.connect() as lock:
        if not await lock.scalar(text("SELECT pg_try_advisory_lock(:k)"), {"k": LOCK_KEY}):
            print("Otra corrida de la pasada histórica está en curso: no se hace nada.")
            return None
        await lock.commit()  # do not sit idle in a transaction for the whole run
        try:
            return await _correr(session, cliente, tope, simular, lector, tramos, espera)
        finally:
            await lock.scalar(text("SELECT pg_advisory_unlock(:k)"), {"k": LOCK_KEY})


async def _correr(session, cliente, tope, simular, lector, tramos, espera) -> float:
    propio = lector is None
    lector = lector or detector._LectorHdr()
    pasada = Pasada(session, cliente, tope, simular, lector, espera)
    try:
        await pasada.preparar()
        print(f"Acumulado de corridas anteriores: ${await pasada.gasto():.2f} de ${tope:g}")
        if not simular:
            await pasada.reanudar(tramos)
        for n, (desde, hasta) in enumerate(tramos, 1):
            if await pasada.completos():
                print(f"Cada tipo tiene al menos {precision.MINIMO} etiquetas: fin.")
                break
            if not await pasada.tramo(n, desde, hasta):
                print("Tope alcanzado: fin.")
                break
    finally:
        if propio:
            lector.cerrar()
    gasto = await pasada.gasto()
    if simular:
        print(
            f"Estimado total: ${pasada.estimado:.2f} (acumulado ${gasto:.2f}, "
            f"tope ${tope:g}). Simulación: no se llamó a la API."
        )
    return gasto


async def main(simular: bool, tope: float) -> None:
    from app.core.db import SessionLocal

    cliente = None
    if not simular:
        import anthropic  # noqa: PLC0415  (only the real run needs it)

        cliente = anthropic.AsyncAnthropic()  # reads ANTHROPIC_API_KEY from the environment
    try:
        async with SessionLocal() as session:
            await correr(session, cliente, tope=tope, simular=simular)
    finally:
        await engine.dispose()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--simular", action="store_true", help="plan and estimate, no API call")
    a = parser.parse_args()
    asyncio.run(main(a.simular, settings.pasada_tope_usd))  # PASADA_TOPE_USD, no CLI override
