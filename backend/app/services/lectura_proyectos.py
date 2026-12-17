"""Deterministic inputs of the political reading of PRISMA projects: the candidates the agent
sees and the fingerprint that decides when to read again. No LLM here."""

import hashlib
import json
import uuid
from datetime import date

from sqlalchemy import or_, select
from sqlalchemy.dialects.postgresql import array
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import defer

from app.core.config import settings
from app.core.dates import hoy_la_paz
from app.models import Caso, Demanda, Evento, Proyecto, Seguimiento
from app.models.analisis import AnalisisProyectos
from app.services.estados import DEMANDA_VENCIBLE
from app.services.panorama import trabas, zona
from app.services.prisma import CONCLUIDOS, presente

MAX_CANDIDATOS = 40
MAX_PROPIOS = 25
MAX_OBJETO = 300
MAX_TEXTO = 1000  # of the case's descripcion and of its detalle: what the agent sends


def _firma(p: Proyecto) -> str:
    """What the huella keeps of a project: stored data only (state, the trabas that do not
    depend on the day, end date). A work passing its end date at midnight is not a change; a
    PRISMA load that moves the date is."""
    t = trabas(p, date.min, settings.prisma_desembolso_puntos)  # date.min: never out of term
    return f"{p.estado or ''}|{','.join(t)}|{p.fecha_conclusion or ''}"


def ubicar(p: Proyecto, z: dict, municipio_ine: str) -> tuple[str, float, bool]:
    """Closest of the project's municipios inside the zone: (name, km, in the case's municipio)."""
    codigos = {p.municipio_ine, *(p.flags_calidad or {}).get("municipios", [])} & z.keys()
    nombre, km = min((z[c] for c in codigos), key=lambda nd: (nd[1], nd[0]))
    return nombre, km, municipio_ine in codigos


async def zona_de(session: AsyncSession, municipio_ine: str) -> dict:
    return {c: (n, d) for c, n, d in await zona(session, municipio_ine, settings.prisma_radio_km)}


async def _en_zona(session: AsyncSession, z: dict) -> list[Proyecto]:
    """Every project still in PRISMA with a municipio inside the zone."""
    if not z:  # no municipio, or one without geometry: nothing to query
        return []
    return list(
        await session.scalars(
            select(Proyecto)
            .options(defer(Proyecto.embedding))
            .where(
                or_(
                    Proyecto.municipio_ine.in_(z),
                    Proyecto.flags_calidad["municipios"].has_any(array(list(z))),
                ),
                presente(),
            )
        )
    )


async def candidatos(session: AsyncSession, caso: Caso) -> list[dict]:
    if not caso.municipio_ine:
        return []
    z = await zona_de(session, caso.municipio_ine)
    proyectos = await _en_zona(session, z)
    # Same project loaded twice under different prisma_id: keep the latest update.
    unicos: dict[tuple, Proyecto] = {}
    for p in proyectos:
        k = ((p.nombre or "").strip().lower(), p.municipio_ine)
        actual = unicos.get(k)
        if (
            actual is None
            or (p.fecha_actualizacion_prisma is not None)
            and (
                actual.fecha_actualizacion_prisma is None
                or p.fecha_actualizacion_prisma > actual.fecha_actualizacion_prisma
            )
        ):
            unicos[k] = p
    filas = []
    for p in unicos.values():
        filas.append((p, *ubicar(p, z, caso.municipio_ine)))
    hoy, puntos = hoy_la_paz(), settings.prisma_desembolso_puntos

    def orden(f):
        return (f[0].estado in CONCLUIDOS, f[2], f[0].nombre or "", str(f[0].id))

    propios = sorted((f for f in filas if f[3]), key=orden)[:MAX_PROPIOS]
    vecinos = sorted((f for f in filas if not f[3]), key=orden)
    return [
        {
            "id": str(p.id),
            "nombre": p.nombre,
            "municipio": nombre,
            "municipio_ine": p.municipio_ine,
            "distancia_km": 0.0 if propio else km,
            "estado": p.estado,
            "sector": p.sector,
            "avance_fisico": p.avance_fisico,
            "avance_financiero": p.avance_financiero,
            "inversion_total": p.inversion_total,
            "fecha_conclusion": p.fecha_conclusion,
            "comunidades": p.comunidades,
            "objeto": (p.objeto or "")[:MAX_OBJETO],
            "trabas": trabas(p, hoy, puntos),
        }
        for p, nombre, km, propio in (propios + vecinos)[:MAX_CANDIDATOS]
    ]


async def sugeridos(session: AsyncSession, caso_id) -> dict[str, str]:
    """Project id -> the role the case's political reading gave it (its first point wins)."""
    fila = await session.get(AnalisisProyectos, caso_id)
    papeles: dict[str, str] = {}
    for punto in ((fila and fila.lectura) or {}).get("puntos", []):
        for s in punto.get("proyectos", []):
            papeles.setdefault(s["proyecto_id"], s["papel"])
    return papeles


def foto_de(candidatos: list[dict], ids: set[str]) -> dict[str, str]:
    return {
        c["id"]: f"{c['estado'] or ''}|{','.join(c['trabas'])}"
        for c in candidatos
        if c["id"] in ids
    }


async def huella(session: AsyncSession, caso: Caso, foto: dict | None) -> str:
    demandas = (
        await session.execute(
            select(Demanda.numero, Demanda.texto, Demanda.estado).where(Demanda.caso_id == caso.id)
        )
    ).all()
    medidas = await session.scalars(
        select(Seguimiento.medida_presion_id).where(
            Seguimiento.caso_id == caso.id, Seguimiento.medida_presion_id.is_not(None)
        )
    )
    eventos = (
        await session.execute(
            select(Evento.tipo_evento_id, Evento.estado).where(Evento.caso_id == caso.id)
        )
    ).all()
    foto = foto or {}
    z = await zona_de(session, caso.municipio_ine) if caso.municipio_ine else {}
    en_zona = await _en_zona(session, z)
    actuales = {
        str(p.id): _firma(p)
        for p in await session.scalars(
            select(Proyecto)
            .options(defer(Proyecto.embedding))
            .where(Proyecto.id.in_([uuid.UUID(i) for i in foto]), presente())
        )
    }
    partes = {
        # an attended point stops being a live request: the reading drops it (B5-02)
        "demandas": sorted((n, t, e in DEMANDA_VENCIBLE) for n, t, e in demandas),
        "fase": str(caso.fase),
        "municipio": caso.municipio_ine,
        "medidas": sorted(medidas),
        "eventos": sorted((t, str(e)) for t, e in eventos),
        "proyectos": {i: actuales.get(i, "ausente") for i in sorted(foto)},
        # B5-11: a new work in the zone asks for a new reading; with nothing suggested, so does
        # any change of state or trabas in the zone (the next PRISMA load may bring the answer).
        "zona": (
            sorted(str(p.id) for p in en_zona) if foto else {str(p.id): _firma(p) for p in en_zona}
        ),
        "texto": [(t or "")[:MAX_TEXTO] for t in (caso.descripcion, caso.detalle)],
    }
    return hashlib.sha256(json.dumps(partes, sort_keys=True, default=str).encode()).hexdigest()
