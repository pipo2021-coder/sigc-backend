"""Investigador: researches actors and cited norms/forms/systems on the web into the shared memory.

Privacy: the web-enabled call gets only vetted items (no petition text, phones, e-mails or ID
numbers) plus "Bolivia" and the destinations list. The filter is deterministic.
"""

import logging
from pathlib import Path

from pydantic import ValidationError
from sqlalchemy.ext.asyncio import AsyncSession

from app.agents import llm
from app.agents.investigador.schema import FichaIA, ItemInvestigar, Respuesta
from app.models.conocimiento import Conocimiento
from app.services import conocimiento as memoria
from app.services.derivacion import Derivacion, cargar_destinos
from app.services.gasto_ia import investigador_habilitado

log = logging.getLogger("sigc.agents.investigador")
PROMPT_VERSION = "prompt_v1"
PROMPT = (Path(__file__).parent / f"{PROMPT_VERSION}.md").read_text(encoding="utf-8")
MAX_BUSQUEDAS = 8
LOTE = 4  # items per web call: a long call that times out loses only its batch
TIMEOUT_SEGUNDOS = 300  # several web searches take longer than the default 60 s
_CARNET, _CARNET_SEP = llm._CARNET, llm._CARNET_SEP


def _limpio(texto: str) -> bool:
    if llm._CONTACTO.search(texto) or _CARNET.search(texto):
        return False
    return not any(sum(c.isdigit() for c in m[0]) >= 6 for m in _CARNET_SEP.finditer(texto))


def filtrar(items: list[ItemInvestigar]) -> tuple[list[ItemInvestigar], list[ItemInvestigar]]:
    """(accepted, rejected): rejects names/contexts with a phone, e-mail or 6+ digit run."""
    ok: list[ItemInvestigar] = []
    no: list[ItemInvestigar] = []
    for it in items:
        if all(_limpio(t) for t in (it.nombre, it.contexto, it.representa or "", it.cargo or "")):
            ok.append(it)
        else:
            no.append(it)
            log.info("investigador: no investigado (filtro)")  # never the text itself
    return ok, no


def _mensaje(items: list[ItemInvestigar], destinos_texto: str) -> str:
    lineas = "\n".join(
        f"- nombre: {i.nombre} | tipo: {i.tipo} | contexto: {i.contexto or '-'}"
        f" | representa: {i.representa or '-'} | cargo: {i.cargo or '-'}"
        for i in items
    )
    return f"PAIS: Bolivia\n\nITEMS:\n{lineas}\n\n{destinos_texto}"


def _es_bolivia(pais: str | None) -> bool:
    return pais is None or "bolivia" in memoria.clave(pais) or memoria.clave(pais) == "bo"


async def investigar(
    session: AsyncSession, items: list[ItemInvestigar], institucion_id
) -> dict[tuple[str, str], Conocimiento]:
    """key -> card. Fresh cards come from memory; the rest take one web-enabled model call."""
    conocidos: dict[tuple[str, str], Conocimiento] = {}
    faltan: list[ItemInvestigar] = []
    vistos: set[tuple[str, str]] = set()
    aceptados, _ = filtrar(items)
    for it in aceptados:
        k = (it.tipo, memoria.clave(it.nombre))
        if k in vistos:
            continue
        vistos.add(k)
        c = await memoria.buscar(session, it.tipo, it.nombre)
        if c is not None and memoria.vigente(c):
            conocidos[k] = c
        else:
            faltan.append(it)
    if not faltan or not await investigador_habilitado(session):
        return conocidos

    destinos = await cargar_destinos(session, institucion_id)
    for inicio in range(0, len(faltan), LOTE):
        lote = faltan[inicio : inicio + LOTE]
        await _investigar_lote(session, lote, destinos, conocidos)
    return conocidos


async def _investigar_lote(session, lote, destinos, conocidos) -> None:
    """One web-enabled call for up to LOTE items; its failure marks only these as pending."""
    try:
        res = await llm.completar_json(
            PROMPT,
            _mensaje(lote, destinos.texto()),
            Respuesta,
            contexto=destinos.contexto,
            agente="investigador",
            busqueda_web=True,
            max_busquedas=MAX_BUSQUEDAS,
            timeout_seconds=TIMEOUT_SEGUNDOS,
        )
    except Exception as e:  # provider/network error: this batch waits for rebuscar
        log.warning("investigador: lote fallido (%s)", type(e).__name__)
        res = llm.Resultado(None, 0, 0, type(e).__name__)
    fichas: dict[tuple[str, str], FichaIA] = {}
    if res.datos is not None:
        fichas = {(f.tipo, memoria.clave(f.nombre)): f for f in res.datos.fichas}
    for it in lote:
        k = (it.tipo, memoria.clave(it.nombre))
        f = fichas.get(k)
        if f is None:  # call failed, invalid output, or this item came back missing
            await memoria.marcar(session, it.tipo, it.nombre, "pendiente")
            continue
        # deterministic guard on every card (rule 3); person cards also lose ID numbers
        carnet = it.tipo == "persona"
        datos, resumen = llm.sin_contactos(f.datos, carnet), llm.sin_contactos(f.resumen, carnet)
        if f.administra is not None:
            try:
                adm = Derivacion.model_validate(f.administra, context=destinos.contexto)
                datos["administra"] = adm.model_dump(mode="json", exclude_none=True)
            except ValidationError:
                log.info("investigador: administra descartado (fuera de catálogo)")
        # shortcut: a foreign match is capped, not discarded; the analyst sees it low-confidence.
        confianza = f.confianza if _es_bolivia(f.pais) else min(f.confianza, 0.4)
        conocidos[k] = await memoria.guardar_investigacion(
            session, it.tipo, it.nombre, resumen=resumen, datos=datos, fuentes=f.fuentes,
            confianza=confianza, pais=f.pais, departamento=f.departamento, alias=f.alias,
        )  # fmt: skip
