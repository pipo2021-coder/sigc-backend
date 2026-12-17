"""Research cards: cited items (norms, forms, systems...), corrections, re-research (B2-43)."""

import logging
import uuid
from datetime import timedelta
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, ConfigDict, StringConstraints, model_validator
from sqlalchemy import Text, cast, distinct, exists, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.agents.investigador import tasks
from app.agents.llm import contactos_para, sin_contactos
from app.api.actores import DATOS_PERSONA, ficha_investigada
from app.api.deps import filtrar_casos, persona_visible, require_permission
from app.core.dates import ahora
from app.core.db import get_session
from app.models import Cargo, Caso, CasoActor, Conocimiento, Demanda, Entidad, Usuario
from app.services import conocimiento as memoria
from app.services.gasto_ia import investigador_habilitado
from app.services.tuicion import clave_sigla

router = APIRouter(prefix="/conocimiento", tags=["conocimiento"])
log = logging.getLogger("sigc.api.conocimiento")

ACTORES = ("organizacion", "persona")  # these have their own record under /actores
NO_ENCONTRADA = "Ficha no encontrada."
EN_COLA_VIGENTE = timedelta(minutes=15)  # older than this, a queued card was lost by the worker


def _puntos(conocimiento_id: uuid.UUID, user: Usuario):
    """Points of visible cases (rule 8) that cite the card."""
    return filtrar_casos(
        select(Caso.id, Caso.codigo, Caso.titulo, Demanda.numero, Demanda.texto, Demanda.por_que)
        .join(Demanda, Demanda.caso_id == Caso.id)
        .where(Demanda.citas.contains([str(conocimiento_id)]))
        .order_by(Caso.created_at.desc(), Caso.codigo.desc(), Demanda.numero),
        user,
    )


async def _visible(
    session: AsyncSession, id: uuid.UUID, user: Usuario, bloquear: bool = False
) -> Conocimiento:
    c = await session.get(Conocimiento, id, with_for_update=bloquear)
    if c is None:
        raise HTTPException(404, NO_ENCONTRADA)
    condiciones = [exists(_puntos(c.id, user))]
    if c.organizacion_id:
        actor = select(Caso.id).join(CasoActor, CasoActor.caso_id == Caso.id)
        condiciones.append(
            exists(filtrar_casos(actor.where(CasoActor.organizacion_id == c.organizacion_id), user))
        )
    if c.persona_id:
        condiciones.append(persona_visible(c.persona_id, user))
    if not await session.scalar(select(or_(*condiciones))):
        raise HTTPException(404, NO_ENCONTRADA)
    return c


async def _citado(session: AsyncSession, c: Conocimiento, user: Usuario) -> dict:
    puntos = (await session.execute(_puntos(c.id, user))).all()
    if not puntos:
        raise HTTPException(404, NO_ENCONTRADA)
    datos = sin_contactos(c.datos or {})  # rule 3, as on the actor record
    administra = datos.pop("administra", None)
    if isinstance(administra, dict):  # the authority cannot read /api/cargos: name it here
        cargo_id = administra.get("cargo_id")
        nombre = cargo_id and await session.scalar(
            select(Cargo.nombre).where(
                cast(Cargo.id, Text) == str(cargo_id),  # a malformed id simply matches nothing
                Cargo.institucion_id == user.institucion_id,  # rule 8
            )
        )
        sigla, entidad = administra.get("entidad_sigla"), None
        if isinstance(sigla, str):  # the unit under the user's institution, as in derivation
            entidades = await session.execute(
                select(Entidad.sigla, Entidad.nombre).where(
                    Entidad.padre_id == user.institucion_id,  # rule 8
                    Entidad.bajo_tuicion.is_(True),
                    Entidad.sigla.is_not(None),
                )
            )
            entidad = next((n for s, n in entidades if clave_sigla(s) == clave_sigla(sigla)), None)
        administra = {**administra, "cargo_nombre": nombre or None, "entidad_nombre": entidad}
    return contactos_para(user.rol, {
        "id": str(c.id), "nombre": c.nombre, "tipo": c.tipo,
        "resumen": sin_contactos(c.resumen), "datos": datos, "administra": administra,
        "fuentes": c.fuentes, "confianza": c.confianza,
        "investigado_at": c.investigado_at.isoformat() if c.investigado_at else None,
        "estado": c.estado, "campos_corregidos": c.campos_corregidos or [],
        "puntos": [
            {"caso": {"id": str(i), "codigo": cod, "titulo": t}, "numero": n, "texto": tx,
             "por_que": pq}
            for i, cod, t, n, tx, pq in puntos
        ],
    })  # fmt: skip


@router.get("/citados")
async def citados(
    session: AsyncSession = Depends(get_session),
    user: Usuario = Depends(require_permission("ver_actores")),
):
    """What the points of visible cases cite, by number of cases and of points."""
    cita = filtrar_casos(
        select(Demanda.caso_id, Demanda.id.label("demanda_id"),
               func.jsonb_array_elements_text(Demanda.citas).label("cid"))
        .join(Caso, Caso.id == Demanda.caso_id)
        .where(func.jsonb_typeof(Demanda.citas) == "array"),
        user,
    ).subquery()  # fmt: skip
    casos, puntos = func.count(distinct(cita.c.caso_id)), func.count(distinct(cita.c.demanda_id))
    rows = await session.execute(
        select(Conocimiento.id, Conocimiento.nombre, Conocimiento.tipo, casos, puntos)
        .join(cita, cita.c.cid == cast(Conocimiento.id, Text))
        .where(Conocimiento.tipo.not_in(ACTORES))
        .group_by(Conocimiento.id)
        .order_by(casos.desc(), puntos.desc(), Conocimiento.nombre)
    )
    return contactos_para(user.rol, [
        {"id": str(i), "nombre": n, "tipo": t, "casos": nc, "puntos": np}
        for i, n, t, nc, np in rows
    ])  # fmt: skip


@router.get("/{conocimiento_id}")
async def ficha(
    conocimiento_id: uuid.UUID,
    session: AsyncSession = Depends(get_session),
    user: Usuario = Depends(require_permission("ver_actores")),
):
    """A cited item's record; only with points of cases the user can see (rule 8)."""
    c = await session.get(Conocimiento, conocimiento_id)
    if c is None or c.tipo in ACTORES:
        raise HTTPException(404, NO_ENCONTRADA)
    return await _citado(session, c, user)


Texto = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=500)]
Resumen = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=2000)]


class Correccion(BaseModel):
    model_config = ConfigDict(extra="forbid")
    resumen: Resumen | None = None
    datos: dict[str, Texto] | None = None

    @model_validator(mode="after")
    def _algo(self):
        if self.resumen is None and not self.datos:
            raise ValueError("Indique el resumen o algún dato a corregir.")
        return self


@router.patch("/{conocimiento_id}")
async def corregir(
    conocimiento_id: uuid.UUID,
    body: Correccion,
    session: AsyncSession = Depends(get_session),
    user: Usuario = Depends(require_permission("validar")),
):
    """An analyst's correction; a later research never overwrites it."""
    # row lock: a research committing meanwhile is read, not overwritten with stale `datos`
    c = await _visible(session, conocimiento_id, user, bloquear=True)
    for k in body.datos or {}:
        if k == "administra":  # it comes from closed catalogs (rule 4)
            raise HTTPException(422, "«Quién lo aplica en Bolivia» no se corrige aquí.")
        if c.tipo == "persona" and k not in DATOS_PERSONA:  # rule 3
            raise HTTPException(
                422, "De una persona solo se corrige el cargo, el rol y a quién representa."
            )
        # a key named like a column (e.g. "pais") would be written to the column, not to datos
        if k in memoria._COLUMNAS or not isinstance((c.datos or {}).get(k), str):
            raise HTTPException(422, f"La ficha no tiene un dato de texto «{k}».")
    cambios = {**(body.datos or {})}
    if body.resumen is not None:
        cambios["resumen"] = body.resumen
    c = await memoria.corregir(session, c.id, cambios, user)
    await session.commit()
    if c.tipo in ACTORES:
        return contactos_para(user.rol, ficha_investigada(c, c.tipo == "persona"))
    return await _citado(session, c, user)


@router.post("/{conocimiento_id}/reinvestigar", status_code=202)
async def reinvestigar(
    conocimiento_id: uuid.UUID,
    session: AsyncSession = Depends(get_session),
    user: Usuario = Depends(require_permission("validar")),
):
    # row lock until commit: two concurrent requests enqueue (and spend) once
    c = await _visible(session, conocimiento_id, user, bloquear=True)
    if not await investigador_habilitado(session):
        raise HTTPException(409, "Se agotó el presupuesto de IA del mes.")
    corregidos = set(c.campos_corregidos or [])
    if corregidos and set(c.datos or {}) <= corregidos:  # memoria.vigente would skip it
        raise HTTPException(
            409, "Todos los datos fueron corregidos a mano; no hay nada que volver a investigar."
        )
    # vence_at holds the enqueue (or start) time while queued or investigating
    en_curso = c.estado in ("en_cola", "investigando")
    if en_curso and c.vence_at and c.vence_at > ahora() - EN_COLA_VIGENTE:
        raise HTTPException(409, "Ya está en cola para investigar.")
    antes = c.estado, c.vence_at
    # what the task restores if it saves nothing; a stale run's own state is not worth keeping
    estado, vence = ("pendiente", None) if en_curso else antes
    c.estado, c.vence_at = "en_cola", ahora()
    await session.commit()
    try:
        # only after commit: the worker must find the row
        tasks.reinvestigar.delay(str(c.id), estado, vence.isoformat() if vence else None)
    except Exception as e:
        log.warning("conocimiento: no se pudo encolar (%s)", type(e).__name__)
        c.estado, c.vence_at = antes
        await session.commit()
        raise HTTPException(503, "No se pudo encolar la investigación; intente de nuevo.") from e
    return {"estado": "en_cola"}
