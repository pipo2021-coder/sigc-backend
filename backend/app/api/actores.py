import uuid
from datetime import date
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy import distinct, exists, func, null, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.agents.llm import contactos_para, sin_contactos
from app.api.deps import filtrar_casos, persona_visible, require_permission
from app.core.db import get_session
from app.core.permissions import puede
from app.models import (
    Acuerdo,
    Caso,
    CasoActor,
    Compromiso,
    Conocimiento,
    Contacto,
    Organizacion,
    Persona,
    Usuario,
)
from app.models.demanda import EstadoCompromiso
from app.services.consultas import caso_activo_sql, en_conflicto_sql

router = APIRouter(prefix="/actores", tags=["actores"])


@router.get("/ranking")
async def ranking(
    desde: date | None = None,
    hasta: date | None = None,
    tipo: Literal["organizacion", "persona"] = "organizacion",
    limite: int = Query(50, ge=1, le=200),
    session: AsyncSession = Depends(get_session),
    user: Usuario = Depends(require_permission("ver_actores")),
):
    """Organizations (or, with tipo=persona, persons) ranked by the cases they take part in."""
    persona = tipo == "persona"
    actor = Persona if persona else Organizacion
    stmt = (
        select(
            actor.id,
            Persona.nombre if persona else Organizacion.nombre_normalizado,
            null() if persona else Organizacion.sigla,
            func.count(distinct(Caso.id)),
            func.count(distinct(Caso.id)).filter(caso_activo_sql()),
            func.count(distinct(Caso.id)).filter(en_conflicto_sql()),
            # signed actas only: the fulfilment record is not an agreement of its own
            func.count(distinct(Acuerdo.id)).filter(Acuerdo.es_cumplimiento.is_(False)),
            func.count(distinct(Compromiso.id)).filter(
                Compromiso.estado == EstadoCompromiso.incumplido
            ),
        )
        .select_from(CasoActor)
        .join(Caso, Caso.id == CasoActor.caso_id)
        .join(actor, actor.id == (CasoActor.persona_id if persona else CasoActor.organizacion_id))
        .outerjoin(Acuerdo, Acuerdo.caso_id == Caso.id)
        .outerjoin(Compromiso, Compromiso.acuerdo_id == Acuerdo.id)
        .group_by(actor.id)
    )
    r_nombre = Persona.nombre if persona else Organizacion.nombre_normalizado
    stmt = filtrar_casos(stmt, user)
    if desde:
        stmt = stmt.where(Caso.fecha_inicio >= desde)
    if hasta:
        stmt = stmt.where(Caso.fecha_inicio <= hasta)
    # Fan-out join: acuerdos/compromisos are counted distinct per organization, not per case.
    stmt = stmt.order_by(func.count(distinct(Caso.id)).desc(),
                         func.count(distinct(Caso.id)).filter(caso_activo_sql()).desc(),
                         r_nombre).limit(limite)  # fmt: skip
    rows = (await session.execute(stmt)).all()
    return [
        {
            # `organizacion` kept for the callers that read it; `actor` covers both kinds
            "organizacion": {"id": str(r[0]), "nombre": r[1], "sigla": r[2]},
            "actor": {"id": str(r[0]), "nombre": r[1], "sigla": r[2], "tipo": tipo},
            "casos": r[3], "activos": r[4], "en_conflicto": r[5],
            "acuerdos": r[6], "compromisos_incumplidos": r[7],
        }
        for r in rows
    ]  # fmt: skip


DATOS_PERSONA = ("cargo", "representa", "rol")  # rule 3: nothing else about a person


def ficha_investigada(c: Conocimiento, es_persona: bool) -> dict:
    """The «Lo investigado» card of an actor record (also what PATCH /conocimiento returns)."""
    datos = c.datos or {}
    if es_persona:
        datos = {k: v for k, v in datos.items() if k in DATOS_PERSONA}
    return {
        "id": str(c.id),
        # cards stored before the investigador's scrub (rule 3) are scrubbed again on every read
        "resumen": sin_contactos(c.resumen, es_persona),
        "datos": sin_contactos(datos, es_persona),
        "fuentes": c.fuentes,
        "confianza": c.confianza,
        "investigado_at": c.investigado_at.isoformat() if c.investigado_at else None,
        "estado": c.estado,
        "campos_corregidos": c.campos_corregidos or [],
    }


@router.get("/{actor_id}")
async def ficha(
    actor_id: uuid.UUID,
    session: AsyncSession = Depends(get_session),
    user: Usuario = Depends(require_permission("ver_actores")),
):
    """An organization's or a person's record; only through the cases the user can see (rule 8)."""
    org = await session.get(Organizacion, actor_id)
    persona = None if org else await session.get(Persona, actor_id)
    if org is None and persona is None:
        raise HTTPException(404, "Actor no encontrado.")
    columna = CasoActor.organizacion_id if org else CasoActor.persona_id
    casos = (
        await session.execute(
            filtrar_casos(
                select(Caso.id, Caso.codigo, Caso.titulo, Caso.estado, CasoActor.rol,
                       CasoActor.por_confirmar)
                .join(CasoActor, CasoActor.caso_id == Caso.id)
                .where(columna == actor_id)
                .order_by(Caso.created_at.desc(), Caso.codigo.desc()),
                user,
            )
        )
    ).all()  # fmt: skip
    # an actor of another institution's cases does not exist for this user (rule 8); a person
    # may also be known only as a contact of a visible case
    visible = bool(casos) if org else await session.scalar(select(persona_visible(actor_id, user)))
    if not visible:
        raise HTTPException(404, "Actor no encontrado.")
    fk = Conocimiento.organizacion_id if org else Conocimiento.persona_id
    c = await session.scalar(
        select(Conocimiento)
        .where(fk == actor_id)
        .order_by(Conocimiento.investigado_at.desc().nulls_last(), Conocimiento.created_at.desc())
        .limit(1)
    )
    contactos = None
    if puede(user.rol, "ver_contactos"):
        fk = Contacto.organizacion_id if org else Contacto.persona_id
        contactos = [
            {"nombre": n, "cargo": cargo, "telefonos": tel, "caso_codigo": codigo}
            for n, cargo, tel, codigo in await session.execute(
                filtrar_casos(
                    select(Contacto.nombre, Contacto.cargo, Contacto.telefonos, Caso.codigo)
                    .join(Caso, Caso.id == Contacto.caso_id)
                    .where(fk == actor_id)
                    .order_by(Caso.created_at.desc(), Contacto.nombre),
                    user,
                )
            )
        ]
    if org:
        cabecera = {
            "tipo": "organizacion", "id": str(org.id), "nombre": org.nombre_normalizado,
            "sigla": org.sigla, "organizacion_tipo": org.tipo,
            "alcance": org.alcance.value if org.alcance else None,
        }  # fmt: skip
        referentes = [
            {"id": str(p.id), "nombre": p.nombre, "cargo": p.cargo}
            for p in await session.scalars(
                select(Persona)
                .where(Persona.organizacion_id == org.id, persona_visible(Persona.id, user))
                .order_by(Persona.nombre)
            )
        ]
    else:
        rep = persona.organizacion_id and await session.get(Organizacion, persona.organizacion_id)
        # linkable only when its own record would not 404 (rule 8)
        rep_visible = rep and await session.scalar(select(exists(filtrar_casos(
            select(Caso.id).join(CasoActor, CasoActor.caso_id == Caso.id)
            .where(CasoActor.organizacion_id == rep.id), user,
        ))))  # fmt: skip
        cabecera = {
            "tipo": "persona", "id": str(persona.id), "nombre": persona.nombre,
            "cargo": persona.cargo,
            "representa": {"id": str(rep.id), "nombre": rep.nombre_normalizado,
                           "visible": bool(rep_visible)} if rep else None,
        }  # fmt: skip
        referentes = []
    out = {
        **cabecera,
        "casos": [
            {
                "id": str(i),
                "codigo": cod,
                "titulo": t,
                "estado": e,
                "rol": r.value,
                "por_confirmar": dudoso,
            }
            for i, cod, t, e, r, dudoso in casos
        ],  # fmt: skip
        "ficha": ficha_investigada(c, persona is not None) if c else None,
        "referentes": referentes,
        "contactos": contactos,
    }
    return contactos_para(user.rol, out)  # rule 3: free texts such as case titles (B2-01)
