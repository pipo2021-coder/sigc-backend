"""Mirrors CÓDICE offices into the `entidad` tree. Read-only on the CÓDICE side."""

import logging
import uuid

from sqlalchemy import select, true
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.audit import audit_bulk
from app.core.config import settings
from app.integrations.codice import FUENTE_V2, es_v2, v2
from app.models.base import Alcance, Origen
from app.models.entidad import Entidad
from app.services import cargo_oficina
from app.services.tuicion import clave_sigla

log = logging.getLogger("sigc.codice")


def columna_oficina(modelo, fuente: str | None):
    """The office-id column of `modelo` (Entidad or Cargo) for a CÓDICE source."""
    return modelo.codice_v2_oficina_id if fuente == FUENTE_V2 else modelo.codice_oficina_id


def oficina_de(obj, fuente: str | None) -> int | None:
    return obj.codice_v2_oficina_id if fuente == FUENTE_V2 else obj.codice_oficina_id


def filtro_fuente(fuente: str | None):
    """v2 ids are unique on their own (a unit linked to v1 still carries one): no source filter."""
    return true() if fuente == FUENTE_V2 else Entidad.codice_fuente == fuente


def leer_oficinas(conn, id_entidad: int) -> tuple[dict, list[dict]]:
    if es_v2(conn):
        return v2.leer_oficinas(conn)  # v2 holds a single institution: id_entidad is moot
    with conn.cursor() as cur:
        cur.execute("SELECT id, entidad, sigla FROM entidades WHERE id = %s", (id_entidad,))
        entidad = cur.fetchone()
        if entidad is None:
            raise ValueError(f"Entidad CÓDICE {id_entidad} no existe")
        cur.execute(
            "SELECT id, padre, oficina, sigla FROM oficinas WHERE id_entidad = %s", (id_entidad,)
        )
        return entidad, list(cur.fetchall())


def _cuelga_de_raiz(oid: int, padres: dict[int, int]) -> bool:
    """True if the office has no usable parent: root (0), unknown parent or a cycle."""
    visto = {oid}
    actual = padres[oid]
    while actual in padres:
        if actual in visto:
            return True
        visto.add(actual)
        actual = padres[actual]
    # chain ended outside the list: only a direct unknown/0 parent matters here
    return padres[oid] not in padres


def _vigencias(oficinas: list[dict]) -> dict[int, bool]:
    """An office is in force only if neither it nor any ancestor is annulled or excluded."""
    excluidas = {s.strip().upper() for s in settings.codice_unidades_excluidas.split(",")}
    propia = {
        o["id"]: "ANULAD" not in f"{o['oficina']}{o['sigla'] or ''}".upper()
        and (o["sigla"] or "").upper() not in excluidas
        for o in oficinas
    }
    padres = {o["id"]: o["padre"] for o in oficinas}
    efectiva: dict[int, bool] = {}

    def _de(oid: int) -> bool:
        if oid not in efectiva:
            raiz = _cuelga_de_raiz(oid, padres)  # cycles count as roots, so recursion ends
            efectiva[oid] = propia[oid] and (raiz or _de(padres[oid]))
        return efectiva[oid]

    return {oid: _de(oid) for oid in propia}


async def sincronizar_unidades(
    session: AsyncSession,
    fuente: str,
    entidad_codice: dict,
    oficinas: list[dict],
    institucion_id: uuid.UUID,
    es_ministerio: bool,
) -> dict[str, int]:
    eid = entidad_codice["id"]
    conteo = {"nuevas": 0, "actualizadas": 0, "dadas_de_baja": 0}

    if es_ministerio:
        raiz_id = institucion_id
    else:
        nodo = await session.scalar(
            select(Entidad).where(
                Entidad.codice_fuente == fuente,
                Entidad.codice_entidad_id == eid,
                Entidad.codice_oficina_id.is_(None),
            )
        )
        if nodo is None and entidad_codice.get("sigla"):
            # An entity loaded from the tuición catalog: adopt it, so the tutor is not lost.
            clave = clave_sigla(entidad_codice["sigla"])
            for e in await session.scalars(
                select(Entidad).where(
                    Entidad.padre_id == institucion_id,
                    Entidad.codice_fuente.is_(None),
                    Entidad.sigla.is_not(None),
                )
            ):
                if clave_sigla(e.sigla) == clave:
                    nodo = e
                    nodo.codice_fuente, nodo.codice_entidad_id = fuente, eid
                    break
        if nodo is None:
            nodo = Entidad(
                codice_fuente=fuente, codice_entidad_id=eid, nivel=Alcance.nacional,
                origen=Origen.codice, padre_id=institucion_id,
            )  # fmt: skip
            session.add(nodo)
        nodo.nombre, nodo.sigla = entidad_codice["entidad"], entidad_codice["sigla"]
        nodo.vigente = True
        await session.flush()
        raiz_id = nodo.id

    previas = {
        e.codice_oficina_id: e
        for e in await session.scalars(
            select(Entidad).where(
                Entidad.codice_fuente == fuente,
                Entidad.codice_entidad_id == eid,
                Entidad.codice_oficina_id.is_not(None),
            )
        )
    }
    nodos: dict[int, Entidad] = {}
    cambiadas: set[int] = set()
    vigencias = _vigencias(oficinas)
    for o in oficinas:
        vigente = vigencias[o["id"]]
        e = previas.get(o["id"])
        if e is None:
            e = Entidad(
                codice_fuente=fuente, codice_entidad_id=eid, codice_oficina_id=o["id"],
                nivel=Alcance.nacional, origen=Origen.codice,
            )  # fmt: skip
            session.add(e)
            conteo["nuevas"] += 1
        elif (e.nombre, e.sigla, e.vigente) != (o["oficina"], o["sigla"], vigente):
            cambiadas.add(o["id"])
        e.nombre, e.sigla, e.vigente = o["oficina"], o["sigla"], vigente
        nodos[o["id"]] = e
    await session.flush()

    padres = {o["id"]: o["padre"] for o in oficinas}
    for oid, e in nodos.items():
        if _cuelga_de_raiz(oid, padres):
            nuevo = raiz_id
        else:
            nuevo = nodos[padres[oid]].id
        if e.padre_id != nuevo:
            if oid in previas:
                cambiadas.add(oid)
            e.padre_id = nuevo
    conteo["actualizadas"] = len(cambiadas)

    for oid, e in previas.items():
        if oid not in nodos and e.vigente:
            e.vigente = False
            conteo["dadas_de_baja"] += 1

    await session.flush()
    # New or renamed units: give every still-unlinked cargo its office in the same run.
    conteo["cargos_vinculados"] = await cargo_oficina.vincular(session)
    audit_bulk(session, "entidad", {"fuente": fuente, "entidad_codice": eid, **conteo})
    return conteo


def _profundidades(padres: dict[int, int]) -> dict[int, int]:
    """Depth of each office in the v2 tree; roots, unknown parents and cycles count as 0."""
    prof: dict[int, int] = {}
    for oid in padres:
        n, actual, visto = 0, oid, {oid}
        while padres[actual] in padres and padres[actual] not in visto:
            actual = padres[actual]
            visto.add(actual)
            n += 1
        prof[oid] = n
    return prof


async def sincronizar_unidades_v2(
    session: AsyncSession, oficinas: list[dict], institucion_id: uuid.UUID
) -> dict[str, int]:
    """Links v2 offices to existing units by normalised name, or creates the missing ones.

    Never touches vigente or the v1 pair of an existing unit; never retires anything."""
    conteo = {"vinculadas": 0, "nuevas": 0, "ambiguas": 0}
    entidades = {e.id: e for e in await session.scalars(select(Entidad))}

    def bajo_institucion(e: Entidad) -> bool:
        while e.padre_id in entidades:
            e = entidades[e.padre_id]
            if e.id == institucion_id:
                return True
        return False

    arbol = [e for e in entidades.values() if bajo_institucion(e)]
    por_v2 = {e.codice_v2_oficina_id: e for e in arbol if e.codice_v2_oficina_id is not None}

    def candidata(e: Entidad) -> bool:
        """A ministry unit: not from another v1 source, not inside an entity under tuition."""
        if e.codice_fuente not in (None, "codice2", FUENTE_V2):
            return False
        while e.id != institucion_id:
            if e.bajo_tuicion:
                return False
            e = entidades[e.padre_id]  # in the tree: bajo_institucion already walked it
        return True

    por_nombre: dict[str, list[Entidad]] = {}
    for e in arbol:
        if e.codice_v2_oficina_id is None and e.nombre.strip() and candidata(e):
            por_nombre.setdefault(cargo_oficina._norm(e.nombre), []).append(e)

    padres = {o["id"]: o["padre"] for o in oficinas}
    prof = _profundidades(padres)
    resueltas: dict[int, Entidad] = {}
    for o in sorted(oficinas, key=lambda o: prof[o["id"]]):
        oid = o["id"]
        if oid in por_v2:  # already linked on a previous run
            resueltas[oid] = por_v2[oid]
            continue
        candidatas = por_nombre.get(cargo_oficina._norm(o["oficina"]), [])
        vigentes = [c for c in candidatas if c.vigente]  # a dead homonym yields to the live one
        elegida = None
        if len(candidatas) == 1 or len(vigentes) == 1:
            elegida = candidatas[0] if len(candidatas) == 1 else vigentes[0]
        if elegida is None and candidatas:
            conteo["ambiguas"] += 1
            log.warning(
                "CÓDICE v2: oficina %r ambigua, candidatas %s",
                o["oficina"], [str(c.id) for c in candidatas],
            )  # fmt: skip
        elif elegida:
            e = elegida
            candidatas.remove(e)  # taken: a homonymous office must not steal it
            e.codice_v2_oficina_id = oid
            e.sigla = e.sigla or o["sigla"]
            resueltas[oid] = e
            conteo["vinculadas"] += 1
        else:
            padre = None if _cuelga_de_raiz(oid, padres) else resueltas.get(padres[oid])
            e = Entidad(
                nombre=o["oficina"], sigla=o["sigla"], nivel=Alcance.nacional,
                origen=Origen.codice, codice_fuente=FUENTE_V2, codice_v2_oficina_id=oid,
                vigente=True, padre_id=padre.id if padre else institucion_id,
            )  # fmt: skip
            session.add(e)
            await session.flush()
            resueltas[oid] = e
            conteo["nuevas"] += 1
    await session.flush()
    conteo["cargos_vinculados"] = await cargo_oficina.vincular(session)
    audit_bulk(session, "entidad", {"fuente": FUENTE_V2, **conteo})
    return conteo
