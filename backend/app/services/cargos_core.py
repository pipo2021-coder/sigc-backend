"""Builds the escalation ladder (cargo) from the HR unit tree of mdpyep-core.

Only the dirección general and above become cargos. The cargo name is derived from the unit,
not copied from core, and every import leaves rows inactive until an admin activates them.
Whatever core gets wrong (duplicates, orphans, missing heads) is reported, never guessed.
"""

import re
import unicodedata
import uuid

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import Cargo
from app.models.cargo import NivelCargo

_RANGO = {
    NivelCargo.direccion: 1,
    NivelCargo.viceministerio: 2,
    NivelCargo.gabinete: 3,
    NivelCargo.ministro: 4,
}
# Prefix of the unit name (normalized) → level, and of the head cargo name in that unit.
_PREFIJOS = (
    ("DESPACHO MINISTERIAL", NivelCargo.ministro, ("MINISTRO",)),
    ("JEFATURA DE GABINETE", NivelCargo.gabinete, ("JEFE DE GABINETE", "JEFE A DE GABINETE")),
    ("VICEMINISTERIO", NivelCargo.viceministerio, ("VICEMINISTRO",)),
    ("DIRECCION GENERAL", NivelCargo.direccion, ("DIRECTOR GENERAL", "DIRECTOR A GENERAL")),
)
# Still in core but not in the structure of D.S. 5675 (13/08/2026): dropped with all they hold.
EXCLUIDAS = {"VICEMINISTERIO DE TURISMO", "VICEMINISTERIO DE LA MICRO PEQUENA EMPRESA Y ARTESANIA"}
_MENORES = {"de", "del", "la", "las", "los", "y", "e", "en", "a", "al", "para", "por", "con"}


def _norm(texto: str) -> str:
    sin_tildes = unicodedata.normalize("NFKD", texto).encode("ascii", "ignore").decode()
    return re.sub(r"[^A-Z0-9]+", " ", sin_tildes.upper()).strip()


def _limpio(texto: str) -> str:
    return re.sub(r"\s+", " ", texto).strip()


def _nivel(nombre: str):
    n = _norm(nombre)
    for prefijo, nivel, titulares in _PREFIJOS:
        if n == prefijo or n.startswith(prefijo + " "):
            return nivel, n[len(prefijo) :].strip(), titulares
    return None, None, None


def _titulo(texto: str) -> str:
    palabras = texto.lower().split()
    return " ".join(p if p in _MENORES else p[:1].upper() + p[1:] for p in palabras)


def _nombre_cargo(unidad: str, nivel: NivelCargo) -> str:
    if nivel == NivelCargo.ministro:
        return "Ministro(a)"
    if nivel == NivelCargo.gabinete:
        return "Jefe(a) de Gabinete"
    resto = unidad.split(" ", 2 if nivel == NivelCargo.direccion else 1)[-1]
    cabeza = "Director(a) General" if nivel == NivelCargo.direccion else "Viceministro(a)"
    return f"{cabeza} {_titulo(resto)}"


def construir_arbol(unidades: list[dict], cargos: list[dict]) -> tuple[list[dict], list[dict]]:
    """(tree, doubtful). Tree nodes come parents first; raises ValueError on a cycle or no root."""
    por_id = {u["id"]: u for u in unidades}

    def excluida(i) -> bool:
        vistos = set()
        while i in por_id and i not in vistos:  # cycles are reported further down
            if _norm(por_id[i]["nombre"]) in EXCLUIDAS:
                return True
            vistos.add(i)
            i = por_id[i].get("padre_id")
        return False

    por_id = {i: u for i, u in por_id.items() if not excluida(i)}
    nodos = {}
    for u in por_id.values():
        nivel, resto, titulares = _nivel(u["nombre"])
        if nivel is not None:
            nodos[u["id"]] = {"u": u, "nivel": nivel, "resto": resto, "titulares": titulares}
    raices = sorted(i for i, n in nodos.items() if n["nivel"] == NivelCargo.ministro)
    if not raices:
        raise ValueError("Falta el DESPACHO MINISTERIAL en la estructura de core")
    # The exact name wins over variants such as "DESPACHO MINISTERIAL (ANTIGUO)".
    raiz = min(raices, key=lambda i: (_norm(por_id[i]["nombre"]) != "DESPACHO MINISTERIAL", i))
    dudosos: list[dict] = []

    def dudoso(core_id, motivo):
        dudosos.append(
            {"core_id": core_id, "unidad": _limpio(por_id[core_id]["nombre"]), "motivo": motivo}
        )

    for i in raices:
        if i != raiz:
            del nodos[i]
            dudoso(i, f"otro despacho ministerial además de {raiz}; descartado")

    # 1. Nearest ancestor of a higher level, walking through areas and units.
    ancestro = {}
    for i, n in nodos.items():
        if i == raiz or n["nivel"] == NivelCargo.ministro:
            continue
        vistos, actual = {i}, por_id[i].get("padre_id")
        while True:
            if actual in vistos:
                raise ValueError(f"Ciclo en la estructura de core en la unidad {i}")
            if actual not in por_id:
                ancestro[i] = None
                break
            vistos.add(actual)
            sup = nodos.get(actual)
            if sup and _RANGO[sup["nivel"]] > _RANGO[n["nivel"]]:
                ancestro[i] = actual
                break
            if actual in raices:  # a discarded despacho: hang from the kept one
                ancestro[i] = raiz
                break
            actual = por_id[actual].get("padre_id")
    for i, sup in list(ancestro.items()):
        if sup is not None:
            continue
        if nodos[i]["nivel"] == NivelCargo.viceministerio:
            ancestro[i] = raiz
            dudoso(i, "sin unidad superior en core; se colgó del Ministro(a)")
        else:
            del nodos[i], ancestro[i]
            dudoso(i, "sin unidad superior en core; descartada")

    # The Jefatura de Gabinete is a sibling of the viceministerios under the Despacho, yet it is
    # the top of the ladder: whatever would climb to the ministro climbs to it instead.
    gabinete = min(
        (
            i
            for i, n in nodos.items()
            if n["nivel"] == NivelCargo.gabinete and ancestro.get(i) == raiz
        ),
        default=None,
    )
    if gabinete is not None:
        for i, sup in ancestro.items():
            if sup == raiz and i != gabinete:
                ancestro[i] = gabinete

    # 2. Duplicates (same level and name up to punctuation): keep the best-placed copy.
    hijos = {}
    for u in unidades:
        hijos[u.get("padre_id")] = hijos.get(u.get("padre_id"), 0) + 1
    canon = {i: i for i in nodos}
    grupos: dict[tuple, list[int]] = {}
    for i, n in nodos.items():
        if i != raiz:
            grupos.setdefault((n["nivel"], n["resto"]), []).append(i)

    def calidad(i):
        sup = ancestro[i]
        directo = _RANGO[nodos[sup]["nivel"]] - _RANGO[nodos[i]["nivel"]] == 1
        return (not directo, -hijos.get(i, 0), i)

    for ids in grupos.values():
        if len(ids) < 2:
            continue
        mejor, *resto = sorted(ids, key=calidad)
        for i in resto:
            canon[i] = mejor
            dudoso(i, f"unidad duplicada de {mejor}; se unió a ella")

    # 3. Head cargo in core: missing or belonging to another unit is worth a look.
    cargos_por_unidad: dict[int, list[str]] = {}
    for c in cargos:
        cargos_por_unidad.setdefault(c["estructura_organizacional_id"], []).append(c["nombre"])
    for i, n in nodos.items():
        if canon[i] != i:
            continue
        titulares = [
            _norm(c)
            for j in nodos
            if canon[j] == i
            for c in cargos_por_unidad.get(j, [])
            if any(_norm(c).startswith(t + " ") or _norm(c) == t for t in n["titulares"])
        ]
        if not titulares:
            dudoso(i, "no hay cargo titular en core para esta unidad")
        elif n["nivel"] not in (NivelCargo.ministro, NivelCargo.gabinete) and not any(
            t.endswith(" " + n["resto"]) for t in titulares
        ):
            dudoso(i, f"el cargo titular en core no coincide con la unidad: {titulares[0]}")

    unidad = {i: _limpio(por_id[i]["nombre"]) for i in nodos}
    arbol = [
        {
            "core_id": i,
            "unidad": unidad[i],
            "nombre": _nombre_cargo(unidad[i], n["nivel"]),
            "nivel": n["nivel"].value,
            "superior": unidad[canon[ancestro[i]]] if i in ancestro else None,
        }
        for i, n in nodos.items()
        if canon[i] == i and (i == raiz or n["nivel"] != NivelCargo.ministro)
    ]
    arbol.sort(key=lambda x: (-_RANGO[NivelCargo(x["nivel"])], x["unidad"]))
    return arbol, dudosos


async def cargar(session: AsyncSession, arbol: list[dict], institucion_id: uuid.UUID) -> dict:
    """Upsert by (institución, nombre, unidad). Only nivel and superior are ever updated:
    contact data, funciones, por_defecto and activo belong to the admin. Cargos missing from
    the import (e.g. a unit renamed in core) are listed in `sobrantes`, never touched."""
    existentes = {
        (c.nombre, c.unidad): c
        for c in await session.scalars(select(Cargo).where(Cargo.institucion_id == institucion_id))
    }
    vistas = set()
    for nodo in arbol:
        if nodo["superior"] and nodo["superior"] not in vistas:
            raise ValueError(f"{nodo['unidad']}: su superior {nodo['superior']!r} no está antes")
        vistas.add(nodo["unidad"])
    ids: dict[str, uuid.UUID] = {}
    r = {"creados": 0, "actualizados": 0, "sin_cambios": 0, "sobrantes": []}
    for nodo in arbol:
        superior_id = ids[nodo["superior"]] if nodo["superior"] else None
        nivel = NivelCargo(nodo["nivel"])
        cargo = existentes.get((nodo["nombre"], nodo["unidad"]))
        if cargo is None:
            cargo = Cargo(
                nombre=nodo["nombre"],
                unidad=nodo["unidad"],
                nivel=nivel,
                superior_id=superior_id,
                institucion_id=institucion_id,
                activo=False,
            )
            session.add(cargo)
            await session.flush()
            r["creados"] += 1
        elif (cargo.nivel, cargo.superior_id) != (nivel, superior_id):
            cargo.nivel, cargo.superior_id = nivel, superior_id
            r["actualizados"] += 1
        else:
            r["sin_cambios"] += 1
        ids[nodo["unidad"]] = cargo.id
    importados = {(n["nombre"], n["unidad"]) for n in arbol}
    r["sobrantes"] = sorted(c.nombre for k, c in existentes.items() if k not in importados)
    await session.flush()
    return r


_CORREO = re.compile(r"[^@\s]+@[^@\s]+")  # same rule as CargoEdit.email


async def aplicar_correos(session: AsyncSession, filas: list[dict], institucion_id: uuid.UUID):
    """Sets the e-mail of each cargo by id from a reviewed CSV. Only `email` changes; an empty
    cell leaves the cargo as it is, and an id outside the institution is counted, not applied."""
    for f in filas:
        correo = f["correo"].strip()
        if correo and not _CORREO.fullmatch(correo):
            raise ValueError(f"{correo!r} no es un correo (cargo {f['cargo_id']})")
    cargos = {
        str(c.id): c
        for c in await session.scalars(select(Cargo).where(Cargo.institucion_id == institucion_id))
    }
    r = {"actualizados": 0, "sin_cambios": 0, "desconocidos": 0}
    for f in filas:
        cargo, correo = cargos.get(f["cargo_id"]), f["correo"].strip()
        if cargo is None:
            r["desconocidos"] += 1
        elif correo and cargo.email != correo:
            cargo.email = correo
            r["actualizados"] += 1
        else:
            r["sin_cambios"] += 1
    await session.flush()
    return r


def titulares(unidades: list[dict], filas: list[dict]) -> dict[int, str]:
    """Core unit id -> full name of whoever holds its head cargo (VICEMINISTRO, DIRECTOR
    GENERAL...). `filas` carry only unit, cargo name and full name (core_rrhh.leer_titulares)."""
    por_unidad: dict[int, list[dict]] = {}
    for f in filas:
        por_unidad.setdefault(f["unidad_id"], []).append(f)
    out: dict[int, str] = {}
    for u in unidades:
        nivel, _, prefijos = _nivel(u["nombre"])
        if nivel is None:
            continue
        for f in por_unidad.get(u["id"], []):
            c = _norm(f["cargo"])
            if any(c == t or c.startswith(t + " ") for t in prefijos) and f["titular"].strip():
                out[u["id"]] = _limpio(f["titular"])
                break
    return out


def titulares_csv(arbol: list[dict], mapa: dict[int, str], cargos: list[Cargo]) -> list[dict]:
    """Rows for etl/output/cargos_titulares.csv, one per SIGC cargo, for a human to review."""
    por_clave = {(n["nombre"], n["unidad"]): n["core_id"] for n in arbol}
    return [
        {
            "cargo_id": str(c.id),
            "cargo": c.nombre,
            "titular": mapa.get(por_clave.get((c.nombre, c.unidad)), ""),
            "fuente": "mdpyep-core",
        }
        for c in cargos
    ]


async def aplicar_titulares(session: AsyncSession, filas: list[dict], institucion_id: uuid.UUID):
    """Sets the titular's name of each cargo by id from the reviewed CSV. Only `titular_nombre`
    changes; an empty cell leaves it as it is; an id outside the institution is counted."""
    cargos = {
        str(c.id): c
        for c in await session.scalars(select(Cargo).where(Cargo.institucion_id == institucion_id))
    }
    r = {"actualizados": 0, "sin_cambios": 0, "desconocidos": 0}
    for f in filas:
        cargo, titular = cargos.get(f["cargo_id"]), _limpio(f.get("titular") or "")
        if cargo is None:
            r["desconocidos"] += 1
        elif titular and cargo.titular_nombre != titular:
            cargo.titular_nombre = titular
            r["actualizados"] += 1
        else:
            r["sin_cambios"] += 1
    await session.flush()
    return r
