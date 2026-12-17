"""Daily PRISMA load: clean each project row and upsert it into `proyecto` (origen = prisma)."""

import logging
import re
from datetime import date, datetime
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation

from sqlalchemy import and_, case, func, literal, select, update
from sqlalchemy.dialects.postgresql import JSONB, insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.agents.normalizer.agent import load_context
from app.agents.normalizer.geo import GeoResolver
from app.agents.normalizer.rules import canon
from app.core.audit import audit_bulk
from app.core.config import settings
from app.core.dates import ahora
from app.integrations.staging import staging_rows, upsert_staging
from app.models import Proyecto, StagingPrismaProyecto
from app.models.auditoria import Auditoria
from app.models.base import Alcance, Calidad, Origen

log = logging.getLogger("sigc.prisma")

ARCHIVO = "prisma:proyectos_inversion"
# `proyecto.estado`, one per PRISMA `estado_<nombre>` column marked "X".
ESTADOS = (
    "inicio", "preinversion", "licitacion", "ejecucion", "paralizado",
    "recepcion_provisional", "entrega_definitiva", "conclusion", "otros",
)  # fmt: skip
CONCLUIDOS = ("conclusion", "entrega_definitiva")
EN_CURSO = ("inicio", "licitacion", "ejecucion", "paralizado", "recepcion_provisional")
PREINVERSION = "preinversion"


def presente():
    """Projects still in PRISMA; absent ones are kept but never listed or counted."""
    return func.coalesce(Proyecto.flags_calidad["ausente_en_prisma"].as_boolean(), False).is_(False)


def atrasado(hoy: date):
    """Past its end date, with a state that is neither concluded nor pre-investment. A work
    without a state (none or two marked in PRISMA) is bad data, not a late work: see
    `plazo_sin_estado` (ruling of 12/11/2026, B5-06)."""
    return and_(
        Proyecto.fecha_conclusion < hoy,
        Proyecto.estado.is_not(None),
        Proyecto.estado.not_in((*CONCLUIDOS, PREINVERSION)),
    )


def plazo_sin_estado(hoy: date):
    """Past its end date but PRISMA does not say its state: counted apart, never as late."""
    return and_(Proyecto.fecha_conclusion < hoy, Proyecto.estado.is_(None))


def atraso(hoy: date):
    """What a screen says about the end date: `fuera_de_plazo` and `recepcion_provisional` are
    late (the second with its own label), `sin_estado` is not, NULL when there is nothing to say."""
    return case(
        (plazo_sin_estado(hoy), "sin_estado"),
        (
            and_(atrasado(hoy), Proyecto.estado == "recepcion_provisional"),
            "recepcion_provisional",
        ),
        (atrasado(hoy), "fuera_de_plazo"),
        else_=None,
    )


def _clave_sector(col):
    return func.trim(func.unaccent(func.lower(col)))


def mismo_sector(valor: str):
    """PRISMA writes the same sector in several ways ("Agropecuario", "AGROPECUARIO "): filters
    compare without case, accents or outer spaces (B5-08)."""
    return _clave_sector(Proyecto.sector) == _clave_sector(literal(valor))


async def sectores(session: AsyncSession) -> list[str]:
    """One option per sector among the projects still in PRISMA: its most used spelling."""
    clave = _clave_sector(Proyecto.sector)
    filas = await session.execute(
        select(func.mode().within_group(func.trim(Proyecto.sector)))
        .where(Proyecto.sector.is_not(None), func.trim(Proyecto.sector) != "", presente())
        .group_by(clave)
        .order_by(clave)
    )
    return [s for (s,) in filas]


# Fixed keys of `proyecto.flags_calidad`; all but `municipios` (INE codes) are booleans.
FLAGS = (
    "municipio_sin_resolver", "alcance_departamental", "municipios",
    "avance_fisico_mayor_100", "avance_financiero_mayor_100", "avance_fisico_fraccion",
    "avance_financiero_fraccion", "fecha_inicio_1900", "fecha_conclusion_1900",
    "conclusion_antes_de_inicio", "sin_estado", "varios_estados", "ausente_en_prisma",
    "beneficiarios_invalido",
)  # fmt: skip
# PRISMA load metadata, rewritten on every consolidation: left out of `hash_registro`.
METADATOS = (
    "integracion_id",
    "ejecucion_id",
    "fecha_captura",
    "fecha_actualizacion",
    "hash_origen",
)
_SEPARADORES = re.compile(r"[;,]|\s+Y\s+", re.IGNORECASE)


def _txt(v) -> str | None:
    return (str(v).strip() or None) if v is not None else None


def _num(v) -> Decimal | None:
    try:
        return Decimal(str(v).strip()) if _txt(v) else None
    except InvalidOperation:
        return None


def _fecha(v) -> tuple[date | None, bool]:
    """(date, is_placeholder): years before 1901 are PRISMA's empty marker (1900-01-01)."""
    try:
        d = date.fromisoformat(str(v)[:10]) if _txt(v) else None
    except ValueError:
        return None, False
    return (None, True) if d and d.year < 1901 else (d, False)


def _avance(v) -> tuple[Decimal | None, bool, bool]:
    """(percent, was_fraction, over_100): 0.78 means 78%; 1 stays 1% (could be either)."""
    n = _num(v)
    fraccion = n is not None and 0 < n < 1
    if fraccion:
        n *= 100
    mayor = n is not None and n > 100
    # Garbage of 100000+ would overflow Numeric(7,2) and fail the whole load.
    return (None if mayor and n >= 100000 else n), fraccion, mayor


def _municipio_parte(geo: GeoResolver, dep: str | None, dep_txt, parte: str) -> str | None:
    if canon(parte) == "CERCADO" and dep:
        # "Cercado" names the capital's province; INE numbers every capital dd0101.
        return next((c for c in geo.by_dep[dep] if c.endswith("0101")), None)
    return geo.resolve(dep_txt, parte).municipio_ine


def _municipios(fila: dict, geo: GeoResolver) -> tuple[list[str], str | None, bool, bool]:
    """(INE codes, catalog department, departmental scope, some part unresolved).

    A text with separators is split first: the fuzzy resolver would score the whole text 100
    against any single municipality in it and drop the others.
    """
    dep_txt, mun_txt = _txt(fila.get("departamento")), _txt(fila.get("municipio"))
    m = geo.resolve(dep_txt, mun_txt)
    dep = m.departamento or geo.departamento(dep_txt)[0]
    separado = bool(mun_txt and _SEPARADORES.search(mun_txt))
    if not separado and m.alcance in (Alcance.departamental, Alcance.nacional):
        return [], dep, True, False
    codigos: list[str] = []
    fallidas = []
    for parte in _SEPARADORES.split(mun_txt) if separado else [mun_txt or ""]:
        if not canon(parte):
            continue
        codigo = _municipio_parte(geo, dep, dep_txt, parte)
        if codigo is None:
            fallidas.append(parte.strip())
        elif codigo not in codigos:
            codigos.append(codigo)
    if fallidas:
        log.info("prisma %s: municipios sin resolver %s", fila.get("id"), fallidas)
    return codigos, dep, False, bool(fallidas) or not codigos


def limpiar(fila: dict, geo: GeoResolver) -> dict:
    marcas = [e for e in ESTADOS if (_txt(fila.get(f"estado_{e}")) or "").upper() == "X"]
    fis, fis_fraccion, fis_mayor = _avance(fila.get("avance_fisico_porcentaje"))
    fin, fin_fraccion, fin_mayor = _avance(fila.get("avance_financiero_porcentaje"))
    inicio, inicio_1900 = _fecha(fila.get("fecha_inicio_orden_proceder"))
    conclusion, conclusion_1900 = _fecha(fila.get("fecha_conclusion"))
    mdprya, contraparte = _num(fila.get("inversion_mdprya_bs")), _num(fila.get("contraparte_bs"))
    beneficiarios = _num(fila.get("total_beneficiarios_personas"))
    if beneficiarios is not None:
        beneficiarios = int(beneficiarios.to_integral_value(ROUND_HALF_UP))
    # Negative or past the Integer column (2^31) is garbage; overflow would fail the whole load.
    beneficiarios_invalido = beneficiarios is not None and not 0 <= beneficiarios < 2**31
    try:
        actualizado = datetime.fromisoformat(str(fila["fecha_actualizacion"]))
    except (KeyError, TypeError, ValueError):
        actualizado = None
    municipios, departamento, departamental, sin_resolver = _municipios(fila, geo)
    return {
        "nombre": _txt(fila.get("obras_o_proyectos")) or "",
        "objeto": _txt(fila.get("detalle_obra_proyecto")),
        "sisin": _txt(fila.get("sisin_web")),
        "sector": _txt(fila.get("sector")),
        "subsector": _txt(fila.get("subsector")),
        "programa": _txt(fila.get("programa")),
        "departamento": departamento or _txt(fila.get("departamento")),
        "municipio_ine": municipios[0] if municipios else None,
        "comunidades": _txt(fila.get("comunidades")),
        "avance_fisico": fis,
        "avance_financiero": fin,
        "estado": marcas[0] if len(marcas) == 1 else None,
        "fecha_inicio": inicio,
        "fecha_conclusion": conclusion,
        "inversion_total": (
            None if mdprya is None and contraparte is None else (mdprya or 0) + (contraparte or 0)
        ),
        "entidad_ejecutora": _txt(fila.get("entidad_ejecutora")),
        "entidad_financiadora": _txt(fila.get("entidad_financiadora")),
        "viceministerio": _txt(fila.get("viceministerio")),
        "beneficiarios": None if beneficiarios_invalido else beneficiarios,
        "fecha_actualizacion_prisma": actualizado,
        "flags_calidad": {
            "municipio_sin_resolver": sin_resolver,
            "alcance_departamental": departamental,
            "municipios": municipios,
            "avance_fisico_mayor_100": fis_mayor,
            "avance_financiero_mayor_100": fin_mayor,
            "avance_fisico_fraccion": fis_fraccion,
            "avance_financiero_fraccion": fin_fraccion,
            "fecha_inicio_1900": inicio_1900,
            "fecha_conclusion_1900": conclusion_1900,
            "conclusion_antes_de_inicio": bool(inicio and conclusion and conclusion < inicio),
            "sin_estado": not marcas,
            "varios_estados": len(marcas) > 1,
            "ausente_en_prisma": False,
            "beneficiarios_invalido": beneficiarios_invalido,
        },
    }


def _marcar_ausente(ids: list[int], valor: bool):
    return (
        update(Proyecto)
        .where(Proyecto.prisma_id.in_(ids))
        .values(
            flags_calidad=Proyecto.flags_calidad.op("||")(
                literal({"ausente_en_prisma": valor}, JSONB)
            ),
            updated_at=ahora(),
        )
    )


ACEPTAR_CARGA = "aceptar_carga"  # audit action of the administrator's acceptance


async def ultima_carga(session: AsyncSession) -> dict | None:
    """The last PRISMA load as every screen tells it (Proyectos, Calidad de datos, Integraciones).

    `incompleta`: fewer rows than PRISMA_CARGA_MINIMA of the present projects arrived, so none of
    the `faltan` missing ones was marked absent and they are still listed. `aceptada`: the
    administrator accepted it and the reload that marks them has not landed yet."""
    es_carga = Auditoria.objeto_tipo == Proyecto.__tablename__
    carga = await session.scalar(
        select(Auditoria)
        .where(es_carga, Auditoria.accion == "carga")
        .order_by(Auditoria.fecha.desc())
        .limit(1)
    )
    if carga is None:
        return None
    d = carga.despues or {}
    incompleta = bool(d.get("incompleta", d.get("aviso")))  # loads before B5-04 only had `aviso`
    aceptada = incompleta and await session.scalar(
        select(func.count())
        .select_from(Auditoria)
        .where(es_carga, Auditoria.accion == ACEPTAR_CARGA, Auditoria.fecha > carga.fecha)
    )
    return {
        "fecha": carga.fecha.isoformat(),
        "leidos": d.get("leidos"),
        "vigentes": d.get("vigentes"),
        "faltan": d.get("faltan"),
        "ausentes": d.get("ausentes"),
        "incompleta": incompleta,
        "aceptada": bool(aceptada),
        "aviso": d.get("aviso"),
    }


async def importar(
    session: AsyncSession,
    filas: list[dict],
    forzar: bool = False,
    aceptar_desde: int | None = None,
) -> dict:
    """Upsert the rows read from PRISMA; the caller commits. Unchanged hash -> row untouched,
    unless `forzar` (cleaning rules changed): then every row is cleaned again.

    `aceptar_desde`: the administrator accepted a partial load of that many rows (PRISMA really
    purged the rest); this read is trusted if it brings about as many, and the missing projects
    are marked absent (B5-04)."""
    geo = (await load_context(session)).geo
    await upsert_staging(session, StagingPrismaProyecto, ARCHIVO, filas, METADATOS)
    unicas = {int(f["id"]): f for f in filas}
    hashes = {
        int(r["id_fuente"]): r["hash_registro"] for r in staging_rows(ARCHIVO, filas, METADATOS)
    }
    previos = {
        pid: (h, fl or {})
        for pid, h, fl in await session.execute(
            select(Proyecto.prisma_id, Proyecto.hash_registro, Proyecto.flags_calidad)
        )
    }

    nuevos = actualizados = sin_cambios = 0
    cambiados, reaparecen = [], []
    for pid, f in unicas.items():
        previo = previos.get(pid)
        if previo and previo[0] == hashes[pid] and not forzar:
            if previo[1].get("ausente_en_prisma"):
                reaparecen.append(pid)
                actualizados += 1
            else:
                sin_cambios += 1
            continue
        nuevos += previo is None
        actualizados += previo is not None
        fila = limpiar(f, geo)
        if previo and "texto_embebido_hash" in previo[1]:  # keep it: the embedding column survives
            fila["flags_calidad"]["texto_embebido_hash"] = previo[1]["texto_embebido_hash"]
        cambiados.append(
            {
                **fila,
                "prisma_id": pid,
                "hash_registro": hashes[pid],
                "origen": Origen.prisma,
                "calidad": Calidad.original,
            }
        )
    for i in range(0, len(cambiados), 500):
        stmt = insert(Proyecto).values(cambiados[i : i + 500])
        columnas = {k: stmt.excluded[k] for k in cambiados[0] if k != "prisma_id"}
        await session.execute(
            stmt.on_conflict_do_update(
                index_elements=["prisma_id"], set_={**columnas, "updated_at": ahora()}
            )
        )
    if reaparecen:
        await session.execute(_marcar_ausente(reaparecen, False))

    vigentes = [pid for pid, (_, fl) in previos.items() if not fl.get("ausente_en_prisma")]
    faltan = [pid for pid in vigentes if pid not in unicas]
    aviso, ausentes = None, 0
    # An accepted count of 0 is an empty read, never a purge: it keeps the full threshold.
    esperadas = min(aceptar_desde, len(vigentes)) if aceptar_desde else len(vigentes)
    incompleta = len(unicas) < settings.prisma_carga_minima * esperadas
    if incompleta:
        aviso = f"Carga incompleta: {len(unicas)} de {len(vigentes)}; no se marcó ningún ausente."
        log.warning(aviso)
    elif faltan:
        await session.execute(_marcar_ausente(faltan, True))
        ausentes = len(faltan)

    conteo = {
        "leidos": len(unicas),
        "nuevos": nuevos,
        "actualizados": actualizados,
        "sin_cambios": sin_cambios,
        "ausentes": ausentes,
        "aviso": aviso,
        "vigentes": len(vigentes),
        "faltan": len(faltan),
        "incompleta": incompleta,
        # set when this load was an accepted reload (screen or `make prisma ACEPTAR=n`)
        "aceptar_desde": aceptar_desde,
    }
    audit_bulk(session, Proyecto.__tablename__, conteo)
    log.info("prisma: %s", conteo)
    return conteo
