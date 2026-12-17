"""Derivation labels: was the AI's derivation right, judged by the route the HDR really took?"""

import uuid

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.integrations.codice import FUENTE_V2, fuente_de_codigo, recorrido
from app.models import Cargo, Caso, CasoHdr, Demanda, Entidad, Etiqueta, Propuesta
from app.models.aprendizaje import FuenteEtiqueta
from app.services.codice_unidades import oficina_de


def puntos(contenido: dict) -> list[dict]:
    """The derivations to judge; competencia_demanda keeps its one derivation at the top level."""
    if contenido.get("cargo_id"):
        return [contenido]
    return contenido.get("puntos") or (contenido.get("clasificacion") or {}).get("puntos") or []


async def caso_id_de(session: AsyncSession, p: Propuesta):
    """The case a proposal is about: stored in the content, the demand's case, or the object."""
    caso_id = p.contenido.get("caso_id")  # evaluacion_respuesta, competencia_demanda
    if caso_id is None and p.objeto_tipo == "competencia_demanda" and p.objeto_id:
        caso_id = await session.scalar(select(Demanda.caso_id).where(Demanda.id == p.objeto_id))
    if caso_id is None and p.objeto_id:
        caso_id = await session.scalar(select(Caso.id).where(Caso.id == p.objeto_id))
    return caso_id


async def _nur(session: AsyncSession, p: Propuesta) -> str | None:
    """The nur in the content, else the first HDR of the proposal's case (or the demand's case)."""
    if p.contenido.get("nur"):
        return p.contenido["nur"]
    caso_id = await caso_id_de(session, p)
    if caso_id is None:
        return None
    return await session.scalar(
        select(CasoHdr.nur).where(CasoHdr.caso_id == caso_id).order_by(CasoHdr.id).limit(1)
    )


async def cargar_entidades(session: AsyncSession) -> dict[uuid.UUID, Entidad]:
    return {e.id: e for e in await session.scalars(select(Entidad))}


async def _con_descendientes(
    session: AsyncSession,
    oficinas: set[int],
    entidades: dict | None = None,
    fuente: str | None = None,
) -> dict[int, set[int]]:
    """For each kept office, itself plus the ancestor offices up the Entidad tree."""
    if entidades is None:
        entidades = await cargar_entidades(session)
    out: dict[int, set[int]] = {}
    for e in entidades.values():
        if oficina_de(e, fuente) not in oficinas:
            continue
        visto, actual = set(), e
        while actual is not None and actual.id not in visto:
            visto.add(actual.id)
            if oficina_de(actual, fuente) is not None:
                out.setdefault(oficina_de(e, fuente), set()).add(oficina_de(actual, fuente))
            actual = entidades.get(actual.padre_id)
    return out


async def etiquetar_derivacion(
    session: AsyncSession, conn, propuesta: Propuesta, entidades: dict | None = None
) -> Etiqueta | None:
    """None when there is no nur, no route yet, or no point whose cargo has a mapped office.

    Replaces an `analista` label; any other existing label is returned as is.

    `entidades` is the preloaded Entidad map (loaded here when omitted).

    Points with `cargo_id` are judged by the cargo's office, points with `entidad_sigla` by the
    office of the Entidad with that sigla; a point without an office is listed in `omitidos`.
    """
    nur = await _nur(session, propuesta)
    if not nur:
        return None
    fuente = getattr(conn, "fuente", None)
    propia = propuesta.contenido.get("fuente")
    if propia == "manual":
        propia = fuente_de_codigo(nur)
    # without its own source (e.g. a nur taken from the case's HDR) only v1 vs v2 can be told
    if propia is not None and propia != fuente:
        return None
    if propia is None and (fuente_de_codigo(nur) == FUENTE_V2) != (fuente == FUENTE_V2):
        return None
    previa = await session.scalar(select(Etiqueta).where(Etiqueta.propuesta_id == propuesta.id))
    if previa is not None and previa.fuente != FuenteEtiqueta.analista:
        return previa  # codice/desenlace/carga stay; only the analyst's decision yields to codice
    pasos = recorrido.leer(conn, nur)
    area, atendidas = recorrido.area_atendida(pasos), recorrido.areas_atendidas(pasos)
    if area is None:
        return None
    if entidades is None:
        entidades = await cargar_entidades(session)
    # a kept office counts for its own cargo and for every ancestor office's cargo
    cubiertas = {
        a
        for anc in (await _con_descendientes(session, atendidas, entidades, fuente)).values()
        for a in anc
    }
    cubiertas |= atendidas
    por_sigla: dict[str, int | None] = {}
    for e in entidades.values():
        if e.sigla and por_sigla.get(e.sigla) is None:  # a mapped homonym wins
            por_sigla[e.sigla] = oficina_de(e, fuente)
    detalle, omitidos = [], []
    for p in puntos(propuesta.contenido):
        sigla = p.get("entidad_sigla")
        if sigla and not p.get("cargo_id"):
            oficina = por_sigla.get(sigla)
            if oficina is None:
                omitidos.append(sigla)
            else:
                detalle.append(
                    {"entidad_sigla": sigla, "oficina": oficina, "correcta": oficina in cubiertas}
                )
            continue
        if not p.get("cargo_id"):
            continue
        cargo = await session.get(Cargo, uuid.UUID(str(p["cargo_id"])))
        if cargo is None or oficina_de(cargo, fuente) is None:
            omitidos.append(str(p["cargo_id"]))
            continue
        detalle.append(
            {
                "cargo_id": str(cargo.id),
                "oficina": oficina_de(cargo, fuente),
                "correcta": oficina_de(cargo, fuente) in cubiertas,
            }
        )
    if not detalle:
        return None
    etiqueta = previa or Etiqueta(propuesta_id=propuesta.id)
    etiqueta.fuente = FuenteEtiqueta.codice
    etiqueta.correcta = all(d["correcta"] for d in detalle)
    etiqueta.detalle = {
        "area_atendida": area,
        "fuente": fuente,  # the office-id space of area_atendida
        "areas": sorted(atendidas),
        "puntos": detalle,
        "omitidos": omitidos,
    }
    session.add(etiqueta)
    await session.flush()
    return etiqueta
