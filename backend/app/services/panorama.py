"""Investment panorama of a case: PRISMA projects in its zone. Read-only, nothing is linked."""

import hashlib
import logging
import uuid
from collections import Counter, defaultdict
from datetime import date
from decimal import Decimal

from geoalchemy2 import Geography
from sqlalchemy import cast, delete, func, insert, literal, or_, select
from sqlalchemy.dialects.postgresql import array
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased, defer

from app.core.audit import audit_bulk
from app.core.config import settings
from app.core.dates import hoy_la_paz
from app.models import Alerta, Caso, Demanda, Municipio, Palanca, Proyecto, Usuario
from app.models.alerta import NivelAlerta, TipoAlerta
from app.models.base import Rol
from app.services.consultas import caso_activo_sql, sin_tildes
from app.services.prisma import CONCLUIDOS, EN_CURSO, PREINVERSION, presente

log = logging.getLogger(__name__)
SIN_MUNICIPIO = "El caso no tiene municipio."
SIN_LIMITES = "El municipio no tiene límites cargados en el catálogo."


def trabas(p: Proyecto, hoy: date, puntos: int) -> list[str]:
    """Why a project is stuck (Precisión 4); concluded and pre-investment ones never are."""
    if p.estado in CONCLUIDOS or p.estado == PREINVERSION:
        return []
    flags = p.flags_calidad or {}
    motivos = []
    if (
        p.avance_fisico is not None
        and p.avance_financiero is not None
        and not flags.get("avance_fisico_mayor_100")
        and not flags.get("avance_financiero_mayor_100")
        and p.avance_fisico >= p.avance_financiero + puntos
    ):
        motivos.append("desembolso")
    if p.estado in ("licitacion", "paralizado"):
        motivos.append(p.estado)
    # Without a state it is bad data, not a late work (prisma.atrasado, B5-06).
    if p.estado is not None and p.fecha_conclusion and p.fecha_conclusion < hoy:
        motivos.append("fuera_de_plazo")
    return motivos


async def zona(
    session: AsyncSession, municipio_ine: str, radio_km: float
) -> list[tuple[str, str, float]]:
    """(codigo_ine, nombre, distancia_km) of the municipio and those within the radius."""
    centro = aliased(Municipio)
    a, b = cast(Municipio.geom, Geography), cast(centro.geom, Geography)
    dist = func.ST_Distance(a, b)
    rows = await session.execute(
        select(Municipio.codigo_ine, Municipio.nombre, dist)
        .join(centro, centro.codigo_ine == municipio_ine)
        .where(
            # Bounding-box prefilter on the GiST index; x2 covers longitude degrees shrinking
            # with latitude (cos 60° = 0.5), the exact test is the geography ST_DWithin.
            Municipio.geom.op("&&")(func.ST_Expand(centro.geom, radio_km / 111.32 * 2)),
            func.ST_DWithin(a, b, radio_km * 1000),
        )
        .order_by(dist, Municipio.nombre)
    )
    return [(c, n, 0.0 if c == municipio_ine else round(d / 1000, 1)) for c, n, d in rows.all()]


def _totales(proyectos: list[Proyecto], campo: str) -> list[dict]:
    acc: dict = defaultdict(lambda: [0, Decimal(0)])
    for p in proyectos:
        t = acc[getattr(p, campo)]
        t[0] += 1
        t[1] += p.inversion_total or 0
    orden = sorted(acc.items(), key=lambda kv: (-kv[1][1], kv[0] or ""))
    return [{campo: k, "n": n, "inversion": inv} for k, (n, inv) in orden]


def _motivo_sin_estado(p: Proyecto) -> str:
    if p.estado == "otros":
        return "Estado otros"
    if (p.flags_calidad or {}).get("varios_estados"):
        return "Dos estados marcados en PRISMA"
    return "Sin estado en PRISMA"


async def panorama(session: AsyncSession, caso: Caso, zonas: dict | None = None) -> dict:
    """`zonas`: a per-run cache of `zona()` by municipio (same radius for the whole run)."""
    radio = settings.prisma_radio_km
    vacio = {
        "sin_panorama": None,
        "radio_km": radio,
        "zona": [],
        "totales": {"por_sector": [], "por_estado": []},
        "concluidos": [],
        "en_curso": [],
        "preinversion": [],
        "sin_estado": [],
        "departamentales": {"n": 0, "inversion": Decimal(0)},
    }
    if not caso.municipio_ine:
        return {**vacio, "sin_panorama": SIN_MUNICIPIO}
    municipio = await session.get(Municipio, caso.municipio_ine)
    if municipio is None or municipio.geom is None:
        return {**vacio, "sin_panorama": SIN_LIMITES}

    zonas = {} if zonas is None else zonas
    if caso.municipio_ine not in zonas:
        zonas[caso.municipio_ine] = await zona(session, caso.municipio_ine, radio)
    z = {c: (n, d) for c, n, d in zonas[caso.municipio_ine]}
    en_zona = (
        or_(
            Proyecto.municipio_ine.in_(z),
            Proyecto.flags_calidad["municipios"].has_any(array(list(z))),
        ),
        presente(),
    )
    proyectos = list(
        await session.scalars(select(Proyecto).options(defer(Proyecto.embedding)).where(*en_zona))
    )
    similitud = 1 - Proyecto.embedding.cosine_distance(Demanda.embedding)
    afines = {
        pid: {"demanda_numero": numero, "similitud": round(float(s), 3)}
        for pid, numero, s in await session.execute(
            select(Proyecto.id, Demanda.numero, similitud)
            .join(Demanda, Demanda.caso_id == caso.id)
            .where(
                *en_zona,
                Proyecto.embedding.is_not(None),
                Demanda.embedding.is_not(None),
                similitud >= settings.prisma_afinidad_umbral,
            )
            .distinct(Proyecto.id)
            .order_by(Proyecto.id, similitud.desc(), Demanda.numero)
        )
    }
    n_dep, inv_dep = (
        await session.execute(
            select(func.count(), func.coalesce(func.sum(Proyecto.inversion_total), 0)).where(
                Proyecto.municipio_ine.is_(None),
                # PRISMA's raw department text when the resolver could not canonicalise it.
                func.trim(sin_tildes(Proyecto.departamento))
                == func.trim(sin_tildes(literal(municipio.departamento))),
                presente(),
            )
        )
    ).one()

    hoy, puntos = hoy_la_paz(), settings.prisma_desembolso_puntos
    bloques: dict[str, list[dict]] = {
        "concluidos": [], "en_curso": [], "preinversion": [], "sin_estado": [],
    }  # fmt: skip
    for p in proyectos:
        if p.estado in CONCLUIDOS:
            bloque = "concluidos"
        elif p.estado in EN_CURSO:
            bloque = "en_curso"
        elif p.estado == PREINVERSION:
            bloque = "preinversion"
        else:
            bloque = "sin_estado"
        flags = p.flags_calidad or {}
        # Closest of the project's municipios that falls in the zone.
        nombre, distancia = min(
            (z[c] for c in {p.municipio_ine, *flags.get("municipios", [])} if c in z),
            key=lambda nd: (nd[1], nd[0]),
        )
        extra = {"motivo": _motivo_sin_estado(p)} if bloque == "sin_estado" else {}
        bloques[bloque].append(
            {
                **extra,
                "id": str(p.id),
                "nombre": p.nombre,
                "municipio": nombre,
                "distancia_km": distancia,
                "estado": p.estado,
                "sector": p.sector,
                "avance_fisico": p.avance_fisico,
                "avance_financiero": p.avance_financiero,
                "inversion_total": p.inversion_total,
                "beneficiarios": p.beneficiarios,
                "fecha_conclusion": p.fecha_conclusion,
                "trabas": trabas(p, hoy, puntos),
                "afin": afines.get(p.id),
            }
        )
    for items in bloques.values():
        items.sort(
            key=lambda i: (not i["trabas"], i["afin"] is None, i["distancia_km"], i["nombre"])
        )
    return {
        **vacio,
        "zona": [{"codigo": c, "nombre": n, "distancia_km": d} for c, (n, d) in z.items()],
        "totales": {
            "por_sector": _totales(proyectos, "sector"),
            "por_estado": _totales(proyectos, "estado"),
        },
        **bloques,
        "departamentales": {"n": n_dep, "inversion": inv_dep},
    }


async def recalcular_alertas(session: AsyncSession) -> dict:
    """Preventive alert per active case with stalled works in its zone (one per case, replaced
    when the set of works changes). A case under watch gets none, as in Palancas (B5-09).
    Read-only on cases; one commit per case; a failing case is counted in `errores` and skipped."""
    r = {"creadas": 0, "reemplazadas": 0, "sin_cambios": 0, "retiradas": 0, "errores": 0}
    abiertos = select(Caso.id).where(caso_activo_sql(), Caso.municipio_ine.is_not(None))
    # Cases closed, under watch or left without municipio since they were alerted.
    viejas = await session.execute(
        delete(Alerta).where(
            Alerta.tipo == TipoAlerta.inversion_trabada, Alerta.objeto_id.not_in(abiertos)
        )
    )
    sin_palancas = await session.execute(delete(Palanca).where(Palanca.caso_id.not_in(abiertos)))
    if sin_palancas.rowcount:
        audit_bulk(session, "palanca", {"retiradas": sin_palancas.rowcount})
    await session.commit()
    r["retiradas"] += viejas.rowcount
    zonas: dict = {}
    for caso_id in list(await session.scalars(abiertos)):
        try:
            # Re-read: a rollback after a failed case expires every loaded object.
            await _alertar(session, await session.get(Caso, caso_id), zonas, r)
        except Exception:
            await session.rollback()
            r["errores"] += 1
            log.warning("alerta de inversión falló para el caso %s", caso_id, exc_info=True)
    return r


async def _alertar(session: AsyncSession, caso: Caso, zonas: dict, r: dict) -> None:
    p = await panorama(session, caso, zonas)
    trabadas = [
        i
        for b in ("concluidos", "en_curso", "preinversion", "sin_estado")
        for i in p[b]
        if i["trabas"]
    ]
    previas = set(
        await session.scalars(select(Palanca.proyecto_id).where(Palanca.caso_id == caso.id))
    )
    ahora = {uuid.UUID(i["id"]) for i in trabadas}
    await session.execute(delete(Palanca).where(Palanca.caso_id == caso.id))
    if trabadas:  # Core insert: the ORM would audit every lever on every daily run
        await session.execute(
            insert(Palanca),
            [
                {
                    "caso_id": caso.id,
                    "proyecto_id": uuid.UUID(i["id"]),
                    "distancia_km": i["distancia_km"],
                    "trabas": i["trabas"],
                    "demanda_numero": (i["afin"] or {}).get("demanda_numero"),
                    "similitud": (i["afin"] or {}).get("similitud"),
                }
                for i in trabadas
            ],
        )
    if previas != ahora:
        audit_bulk(session, "palanca", {"caso_id": str(caso.id), "filas": len(ahora)})
    await session.commit()  # before the alert early returns below
    previa = await session.scalar(
        select(Alerta).where(
            Alerta.objeto_id == caso.id, Alerta.tipo == TipoAlerta.inversion_trabada
        )
    )
    if not trabadas:
        if previa:
            await session.delete(previa)
            await session.commit()
            r["retiradas"] += 1
        return
    huella = hashlib.sha256(",".join(sorted(i["id"] for i in trabadas)).encode()).hexdigest()
    if previa and any(d.get("huella") == huella for d in previa.destinatarios):
        r["sin_cambios"] += 1
        return
    analistas = list(
        await session.scalars(
            select(Usuario).where(
                Usuario.activo,
                Usuario.rol == Rol.analista,
                Usuario.institucion_id == caso.institucion_propietaria_id,
            )
        )
    )
    if not analistas:
        return
    motivos = dict(Counter(m for i in trabadas for m in i["trabas"]))
    if previa:
        await session.delete(previa)
        await session.flush()
    session.add(
        Alerta(
            tipo=TipoAlerta.inversion_trabada,
            nivel=NivelAlerta.advertencia,
            objeto_tipo="caso",
            objeto_id=caso.id,
            destinatarios=[
                {
                    "usuario_id": str(u.id),
                    "email": u.email,
                    "nombre": u.nombre,
                    "huella": huella,
                    "n_trabadas": len(trabadas),
                    "motivos": motivos,
                }
                for u in analistas
            ],  # fmt: skip
        )
    )
    await session.commit()
    r["reemplazadas" if previa else "creadas"] += 1
