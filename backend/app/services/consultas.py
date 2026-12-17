"""Query helpers shared by the API routers and services."""

from datetime import date, datetime, timedelta

from fastapi import HTTPException
from sqlalchemy import and_, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from app.api.deps import filtrar_casos
from app.models import Acuerdo, Alerta, Caso, Compromiso, Demanda, Escalamiento, Evento
from app.models.alerta import TipoAlerta
from app.models.cargo import TOPE, Cargo
from app.models.evento import EstadoEvento
from app.services.estados import (
    CASO_CERRADO,
    CASO_INACTIVO,
    COMPROMISO_VENCIBLE,
    DEMANDA_VENCIBLE,
)


def literal_like(texto: str) -> str:
    """LIKE pattern matching `texto` literally (escape char is backslash)."""
    return "%" + texto.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"


def sin_tildes(col):
    return func.unaccent(func.lower(col))


async def validar_catalogo(session: AsyncSession, nombre: str, col, valor: str) -> None:
    if not await session.scalar(select(col).where(col == valor).limit(1)):
        raise HTTPException(422, f"Valor de {nombre} desconocido.")


def caso_activo_sql(c=Caso):
    """An active case: neither closed nor under watch (case list, dashboard, actor ranking)."""
    return c.estado.not_in(CASO_INACTIVO)


def caso_no_cerrado_sql(c=Caso):
    """A case whose pending points and pressure measures still count as urgent (Hoy, the daily
    report, every «Vencidos», the room): any but a closed one. Unlike `caso_activo_sql`, a case
    under watch stays: its pendings are what is being watched (ruling of 12/11/2026, B4-01)."""
    return c.estado != CASO_CERRADO


def sin_caso_cerrado_sql(caso_id):
    """The same rule for rows whose case is optional (`caso_id`: a column, e.g. Evento.caso_id):
    true without a case, or with one that is not closed."""
    c = aliased(Caso)  # an alias: the outer query may join Caso itself (the liaison's scope)
    return ~select(c.id).where(c.id == caso_id, c.estado == CASO_CERRADO).exists()


# A pressure measure in course: started and not lifted (intermitente = lifted for some hours).
EVENTO_EN_CURSO = (EstadoEvento.activo, EstadoEvento.intermitente)


def bloqueo_activo_sql(e=Evento):
    """«Bloqueo activo», one definition for Hoy, the report, the tablero and the room (ruling of
    12/11/2026, B4-10): every pressure measure in course, of any type, with or without a case;
    never an announced or lifted one, never a merged duplicate, never one of a closed case.
    Works as a filter and as a boolean column (`.label(...)`)."""
    return and_(
        e.estado.in_(EVENTO_EN_CURSO),
        e.fusionado_en_id.is_(None),
        sin_caso_cerrado_sql(e.caso_id),
    )


# An announced measure counts from a week before its date to a week after it.
ANUNCIADA_VENTANA = timedelta(days=7)


def anunciada_sql(ahora: datetime, e=Evento):
    """«Medida anunciada», one definition for Hoy, the report and the tablero (12/11/2026): an
    announced pressure measure of any type whose date falls within a week ahead, or passed up to
    a week ago and nobody said whether it started («¿empezó?»). Never one without a date, a
    merged duplicate nor one of a closed case. Works as a filter and as a boolean column."""
    return and_(
        e.estado == EstadoEvento.anunciado,
        e.fusionado_en_id.is_(None),
        e.inicio.between(ahora - ANUNCIADA_VENTANA, ahora + ANUNCIADA_VENTANA),
        sin_caso_cerrado_sql(e.caso_id),
    )


async def anunciadas(session: AsyncSession, user, ahora: datetime) -> dict:
    """The «anunciadas» figure of every screen, within what the user may see (rule 8):
    `total`, and `pasadas`, how many of them have their date behind (the «¿empezó?» ones)."""
    from app.services import bloqueos  # noqa: PLC0415  local: bloqueos may import this module

    total, pasadas = (
        await session.execute(
            bloqueos.alcance(
                select(func.count(Evento.id), func.count(Evento.id).filter(Evento.inicio < ahora)),
                user,
            ).where(anunciada_sql(ahora))
        )
    ).one()
    return {"total": total, "pasadas": pasadas}


async def bloqueos_activos(session: AsyncSession, user) -> int:
    """The «bloqueos activos» figure of every screen: `bloqueo_activo_sql` within what the user
    may see (rule 8: `bloqueos.alcance`)."""
    from app.services import bloqueos  # noqa: PLC0415  local: bloqueos may import this module

    return await session.scalar(
        bloqueos.alcance(select(func.count(Evento.id)), user).where(bloqueo_activo_sql())
    )


def en_conflicto_sql(c=Caso):
    """An active case in conflict: estado conflicto, or a live conflict mark (case list,
    tablero, palancas, map, actor ranking)."""
    vivo = (
        select(Alerta.id)
        .where(Alerta.objeto_id == c.id, Alerta.tipo == TipoAlerta.alerta_conflicto)
        .exists()
    )
    return and_(caso_activo_sql(c), or_(c.estado == "conflicto", vivo))


def con_vencidos_sql(hoy: date, unidades=None, c=Caso):
    """A case with an overdue demanda or compromiso (same sets as compromisos.situacion);
    `unidades` (a subquery of entidad ids) keeps only the items assigned to them."""
    demanda = [
        Demanda.caso_id == c.id,
        Demanda.estado.in_(DEMANDA_VENCIBLE),
        func.coalesce(Demanda.plazo_interno, Demanda.plazo) < hoy,
    ]
    compromiso = [
        Acuerdo.caso_id == c.id,
        Compromiso.estado.in_(COMPROMISO_VENCIBLE),
        func.coalesce(Compromiso.plazo_interno, Compromiso.fecha_limite) < hoy,
    ]
    if unidades is not None:
        demanda.append(Demanda.entidad_responsable_id.in_(unidades))
        compromiso.append(Compromiso.entidad_responsable_id.in_(unidades))
    return or_(
        select(Demanda.id).where(*demanda).correlate(c).exists(),
        select(Compromiso.id)
        .join(Acuerdo, Acuerdo.id == Compromiso.acuerdo_id)
        .where(*compromiso)
        .correlate(c)
        .exists(),
    )


def en_gabinete(stmt):
    """`stmt` (a select over Escalamiento) kept to the open escalations at Jefatura de Gabinete:
    those that climbed there (`tope_desde`; `cargo_id` stays at the responsible cargo) or that
    start there (the default start, so every press-born one). Same rule as the tablero's bar."""
    return stmt.outerjoin(Cargo, Cargo.id == Escalamiento.cargo_id).where(
        Escalamiento.resuelto_at.is_(None),
        or_(Escalamiento.tope_desde.is_not(None), Cargo.nivel.in_(TOPE)),
    )


def en_gabinete_sql(c=Caso):
    """The case has an open escalation at Jefatura de Gabinete (`en_gabinete`)."""
    return (
        en_gabinete(select(Escalamiento.id))
        .where(Escalamiento.caso_id == c.id)
        .correlate(c)
        .exists()
    )


async def escalados_gabinete(session: AsyncSession, user) -> int:
    """«Escalados a Gabinete» on Hoy, the tablero and the report: cases, one each however many
    of their points sit there. Every case but a closed one: what a case under watch has pending
    stays (ruling 1 of 12/11/2026)."""
    return await session.scalar(
        filtrar_casos(
            select(func.count(Caso.id)).where(caso_no_cerrado_sql(), en_gabinete_sql()), user
        )
    )
