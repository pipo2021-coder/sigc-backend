"""Cases that look like a new petition: the one service plan 5 widens (Precisión 6).

"Similar" = same demanding organization, or same municipality and (when both have one) sector."""

import re
import uuid

from sqlalchemy import and_, case, exists, false, func, literal, or_, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.agents.normalizer.config import STOPWORDS
from app.agents.normalizer.orgs import sigla_explicit
from app.models import Caso, CasoActor, Organizacion
from app.models.caso import RolActor
from app.services.consultas import sin_tildes

_SIGLA_SQL = r"\(([A-Za-z.]{2,12})\)"  # same pattern as normalizer.orgs._PAREN_SIGLA
_VACIAS_SQL = r"\m(" + "|".join(sorted(w.lower() for w in STOPWORDS)) + r")\M"
_LARGO_ENTRE_PARENTESIS = re.compile(r"^\s*(\S+)\s*\((.+\s.+)\)\s*$")  # "CRT (Central ...)"


def _sin_vacias(expr):
    """Lowercase, no accents, no stopwords, single spaces: "Central de Regantes" = "Central
    Regantes" (E19)."""
    sin = func.regexp_replace(func.unaccent(func.lower(expr)), _VACIAS_SQL, " ", "g")
    return func.trim(func.regexp_replace(sin, r"\s+", " ", "g"))


def _coincide(nombre: str):
    """Exact after trim/case/accents (not fuzzy); by name, sigla or alias; a name of two or more
    words also without stopwords. A sigla written in parentheses ("Central ... (CECIBAP)")
    counts as the sigla on either side, and so does "SIGLA (long name)"."""
    buscado = func.unaccent(nombre.lower())
    por_nombre = sin_tildes(func.trim(Organizacion.nombre_normalizado)) == buscado
    por_sigla = sin_tildes(func.trim(Organizacion.sigla)) == buscado
    en_nombre = func.substring(Organizacion.nombre_normalizado, _SIGLA_SQL)
    por_sigla_en_nombre = sin_tildes(func.replace(en_nombre, ".", "")) == buscado
    por_alias = text(
        "exists (select 1 from unnest(organizacion.alias) a"
        " where unaccent(lower(trim(a))) = unaccent(lower(:nombre)))"
    ).bindparams(nombre=nombre)
    resultado = por_nombre | por_sigla | por_sigla_en_nombre | por_alias
    if len([w for w in nombre.upper().split() if w not in STOPWORDS]) >= 2:
        resultado = resultado | (
            _sin_vacias(Organizacion.nombre_normalizado) == _sin_vacias(literal(nombre))
        )
    if m := _LARGO_ENTRE_PARENTESIS.match(nombre):  # "SIGLA (long name)": either side
        return resultado | _coincide(m.group(1)) | _coincide(m.group(2))
    if (sigla := sigla_explicit(nombre)) and sigla.lower() != nombre.strip().lower():
        resultado = resultado | _coincide(sigla)
    return resultado


async def organizacion_parecida(session: AsyncSession, nombre: str | None) -> Organizacion | None:
    nombre = nombre.strip() if nombre else ""
    if not nombre:
        return None
    # shortcut: two organizations sharing a name/alias pick the first by name; upgrade if seen.
    return await session.scalar(
        select(Organizacion)
        .where(_coincide(nombre))
        .order_by(Organizacion.nombre_normalizado, Organizacion.id)
        .limit(1)
    )


def _en(estados: tuple[str, ...] | None):
    return Caso.estado != "cerrado" if estados is None else Caso.estado.in_(estados)


async def casos_parecidos(
    session: AsyncSession,
    institucion_id: uuid.UUID,
    organizacion: str | None,
    municipio_ine: str | None,
    sector: str | None = None,
    estados: tuple[str, ...] | None = ("vigilancia",),
    estados_por_municipio: tuple[str, ...] | None = ("vigilancia",),
) -> list[Caso]:
    """Organization matches first, then municipality; in each, standby first, then newest.

    `estados` bounds the organization matches, `estados_por_municipio` the municipality-only ones
    (the weaker signal); `None` means every state but `cerrado`. Only `institucion_id` (rule 8)."""
    condiciones = []
    nombre = organizacion.strip() if organizacion else ""
    por_org = false()
    if nombre:
        por_org = exists().where(
            CasoActor.caso_id == Caso.id,
            CasoActor.rol == RolActor.demandante,
            CasoActor.organizacion_id.in_(select(Organizacion.id).where(_coincide(nombre))),
        )
        condiciones.append(and_(por_org, _en(estados)))
    if municipio_ine:
        mismo = Caso.municipio_ine == municipio_ine
        if sector:
            mismo = and_(mismo, or_(Caso.sector_id.is_(None), Caso.sector_id == sector))
        condiciones.append(and_(mismo, _en(estados_por_municipio)))
    if not condiciones:
        return []
    return list(
        await session.scalars(
            select(Caso)
            .where(Caso.institucion_propietaria_id == institucion_id, or_(*condiciones))
            .order_by(
                case((por_org, 0), else_=1),
                case((Caso.estado == "vigilancia", 0), else_=1),
                Caso.created_at.desc(),
                Caso.id,
            )
        )
    )


async def antecedentes(session: AsyncSession, caso: Caso, usuario, limite: int = 5) -> list[dict]:
    """E17: the other cases its demanding organizations also demand, in any state (a closed case
    is never reopened, so a new claim needs its history in sight), newest first. Only cases the
    user may see (rule 8)."""
    from app.api.deps import filtrar_casos  # noqa: PLC0415 (api imports services)

    suyas = select(CasoActor.organizacion_id).where(
        CasoActor.caso_id == caso.id,
        CasoActor.rol == RolActor.demandante,
        CasoActor.organizacion_id.is_not(None),
    )
    q = (
        select(Caso, Organizacion.nombre_normalizado)
        .join(CasoActor, CasoActor.caso_id == Caso.id)
        .join(Organizacion, Organizacion.id == CasoActor.organizacion_id)
        .where(
            Caso.id != caso.id,
            CasoActor.rol == RolActor.demandante,
            CasoActor.organizacion_id.in_(suyas),
        )
        .order_by(Caso.created_at.desc())
    )
    vistos, salida = set(), []
    for otro, org in (await session.execute(filtrar_casos(q, usuario))).all():
        if otro.id in vistos:  # two shared organizations: one row per case
            continue
        vistos.add(otro.id)
        anio = otro.fecha_inicio.year if otro.fecha_inicio else otro.created_at.year
        salida.append({
            "id": str(otro.id), "codigo": otro.codigo, "titulo": otro.titulo,
            "estado": otro.estado, "anio": anio, "organizacion": org,
        })  # fmt: skip
        if len(salida) == limite:
            break
    return salida
