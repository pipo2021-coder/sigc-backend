"""Route a hoja de ruta took in CÓDICE (table `seguimiento`); read-only."""

import re
import unicodedata
from dataclasses import dataclass
from datetime import datetime

from app.core.config import settings
from app.integrations.codice import FUENTE_V2, con_corte, es_v2

# Only 9 ("Devolucion/Automatica") is a return. Estado 3 ("No recibido/Devolucion") is in
# practice "sent, not yet received": since Aug 2026 18,709 such rows carry forward proveídos
# ("favor su atención", "para su consideración"); APIA's Despacho→SENASAG stayed 3 from 10/08
# until SENASAG accepted it on 12/08. A return is also `accion == 9`.
DEVOLUCION_ESTADOS = {9}
DEVOLUCION_ACCION = 9
# Regexes over the normalized text: a return asking only to complete the file.
COMPLEMENTAR = (
    r"\bcomplement",
    r"\bsubsan",
    r"\badjuntar",
    r"\bcorreg",
    r"\bcorrij",
    r"\bfaltan?\b.*\b(documento|firma|requisito|adjunto)",
)
NO_COMPLEMENTAR = ("competencia", "no corresponde")  # a wrong-office return, whatever else it says
# Accepting in the system has no own estado/accion code (APIA: estado 2, accion 1, as a plain
# derivation), so it is told apart by the phrase anywhere in its normalized proveído.
ACEPTACION = "aceptar en sistema"

SQL_RECORRIDO = (
    "SELECT id, id_de_oficina, id_a_oficina, estado, accion, fecha_emision, observacion, proveido "
    "FROM seguimiento WHERE nur = %s ORDER BY id"
)


def sql_recorridos(n: int) -> str:
    # only %s placeholders are interpolated
    return (
        "SELECT id, nur, id_de_oficina, id_a_oficina, estado, accion, fecha_emision, "  # noqa: S608
        f"observacion, proveido FROM seguimiento WHERE nur IN ({', '.join(['%s'] * n)}) ORDER BY id"
    )


@dataclass
class Paso:
    id: int
    de_oficina: int | None
    a_oficina: int | None
    estado: int
    accion: int
    fecha: datetime
    texto: str
    proveido: str = ""
    fuente: str | None = None  # FUENTE_V2 for v2 steps; None for v1


def _normalizar(texto: str) -> str:
    return unicodedata.normalize("NFKD", texto).encode("ascii", "ignore").decode().lower()


def _paso(f: dict) -> Paso:
    return Paso(
        id=f["id"],
        de_oficina=f["id_de_oficina"],
        a_oficina=f["id_a_oficina"],
        estado=f["estado"],
        accion=f["accion"],
        fecha=f["fecha_emision"],
        texto=f"{f['observacion'] or ''} {f['proveido'] or ''}".strip(),
        proveido=f["proveido"] or "",
    )


def leer(conn, nur: str) -> list[Paso]:
    if es_v2(conn):
        from app.integrations.codice import v2  # lazy: v2 imports this module

        return v2.leer_recorrido(conn, nur)
    with conn.cursor() as cur:
        cur.execute(*con_corte(SQL_RECORRIDO, "fecha_emision", (nur,)))
        return [_paso(f) for f in cur.fetchall()]


def leer_varios(conn, nurs: list[str]) -> dict[str, list[Paso]]:
    """The routes of several HDRs in one query, by nur."""
    if es_v2(conn):
        from app.integrations.codice import v2  # lazy: v2 imports this module

        return v2.leer_recorridos(conn, nurs)
    out: dict[str, list[Paso]] = {}
    if not nurs:
        return out
    with conn.cursor() as cur:
        cur.execute(*con_corte(sql_recorridos(len(nurs)), "fecha_emision", tuple(nurs)))
        for f in cur.fetchall():
            out.setdefault(str(f["nur"]), []).append(_paso(f))
    return out


def es_aceptacion(paso: Paso) -> bool:
    return ACEPTACION in " ".join(_normalizar(paso.proveido).split())


def es_devolucion(paso: Paso) -> bool:
    return paso.estado in DEVOLUCION_ESTADOS or paso.accion == DEVOLUCION_ACCION


def es_complementar(paso: Paso) -> bool:
    texto = _normalizar(paso.texto)
    if any(k in texto for k in NO_COMPLEMENTAR):
        return False
    return any(re.search(k, texto) for k in COMPLEMENTAR)


def pasos_vigentes(pasos: list[Paso]) -> list[Paso]:
    """Steps whose destination kept the document, in order, mesa de entrada excluded.

    A step is discarded when its destination later returns the document. A return asking only to
    complete the file (`es_complementar`) is not a miss: the office was the right one.
    """
    ingreso = {int(x) for x in settings.codice_oficinas_ingreso.split(",") if x.strip()}
    out = []
    for i, p in enumerate(pasos):
        # codice_oficinas_ingreso holds v1 office ids
        if (
            es_devolucion(p)
            or p.a_oficina is None
            or (p.a_oficina in ingreso and p.fuente != FUENTE_V2)
        ):
            continue
        devuelto = any(
            es_devolucion(q) and not es_complementar(q) and q.de_oficina == p.a_oficina
            for q in pasos[i + 1 :]
        )
        if not devuelto:
            out.append(p)
    return out


def areas_atendidas(pasos: list[Paso]) -> set[int]:
    return {p.a_oficina for p in pasos_vigentes(pasos)}


def area_atendida(pasos: list[Paso]) -> int | None:
    """The last office that kept the document (for display), or None if the route says nothing."""
    vigentes = pasos_vigentes(pasos)
    return vigentes[-1].a_oficina if vigentes else None


def leer_siglas(conn, oficinas: list[int]) -> dict[int, str]:
    """CÓDICE sigla of each office (names unmapped offices in the case timeline)."""
    if es_v2(conn):
        from app.integrations.codice import v2  # lazy: v2 imports this module

        return v2.leer_siglas(conn, oficinas)
    if not oficinas:
        return {}
    marcas = ", ".join(["%s"] * len(oficinas))  # only %s placeholders are interpolated
    sql = f"SELECT id, sigla FROM oficinas WHERE id IN ({marcas})"  # noqa: S608
    with conn.cursor() as cur:
        cur.execute(sql, tuple(oficinas))
        return {f["id"]: f["sigla"] for f in cur.fetchall() if f["sigla"]}
