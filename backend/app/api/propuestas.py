"""Validation inbox: list, inspect and review agent proposals (SPRINTS: sprint 3)."""

import uuid
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field, field_validator
from sqlalchemy import (
    String,
    and_,
    case,
    cast,
    exists,
    func,
    literal_column,
    not_,
    or_,
    select,
)
from sqlalchemy.ext.asyncio import AsyncSession

from app.agents.asociador.agent import AGENTE as ASOCIADOR
from app.agents.asociador.agent import VERSION as ASOCIADOR_VERSION
from app.agents.classifier.agent import AGENTE as CLASSIFIER
from app.agents.classifier.agent import PROMPT_VERSION
from app.agents.detector.agent import AGENTE as DETECTOR
from app.agents.detector.agent import VERSIONES_VIGENTES as DETECTOR_VIGENTES
from app.agents.normalizer import config as normalizer_config
from app.agents.normalizer.agent import AGENTE as NORMALIZER
from app.api.deps import require_permission
from app.core.dates import hoy_la_paz
from app.core.db import SessionLocal, get_session
from app.core.permissions import puede
from app.models import (
    Caso,
    Propuesta,
    StagingSimatCaso,
    StagingSimatPunto,
    StagingSimatPuntoSeguimiento,
    StagingSimatSeguimiento,
    Usuario,
)
from app.models.propuesta import EstadoPropuesta
from app.schemas.aprendizaje import RevertirIn
from app.services import (
    aprobacion_automatica,
    carga_codice,
    carga_simat,
    detalle_propuesta,
    propuestas,
)
from app.services.propuestas import ACTORES, CASOS_DEL_MINISTERIO, POR_CONTENIDO

router = APIRouter(prefix="/propuestas", tags=["propuestas"])
BANDEJA = (
    "clasificacion_caso", "organizacion", "actor_posible_persona", "caso_codice", "asociacion_hdr",
    "clasificacion_caso_existente", "pliego_caso", "acta_caso", "reactivacion_caso",
    "escalado_caso", "evaluacion_respuesta", "competencia_demanda", "riesgo_caso",
    "filtro_detector", "evaluacion_seguimiento", "fusion_bloqueo",
    "evento_medios", "bloqueo_abc", "levantamiento_abc", "arbol_causas_caso",
)  # fmt: skip
SOLO_ADMIN = ("filtro_detector",)  # only an admin may apply it (services/filtro_detector.py)
SOBRE_CASO = (
    "asociacion_hdr", "clasificacion_caso_existente", "pliego_caso", "acta_caso",
    "reactivacion_caso", "escalado_caso", "evaluacion_respuesta", "competencia_demanda",
    "riesgo_caso", "arbol_causas_caso", "evaluacion_seguimiento",
)  # fmt: skip
_CONTACTOS = normalizer_config.CONTACT_FIELDS


class CorreccionIn(BaseModel):
    correccion: dict
    motivo: str = Field(min_length=3, max_length=2000)


class LoteIn(BaseModel):
    ids: list[uuid.UUID] = Field(min_length=1, max_length=propuestas.LOTE_MAX)

    @field_validator("ids")
    @classmethod
    def _sin_repetidos(cls, v):
        if len(set(v)) != len(v):
            raise ValueError("ids repetidos")
        return v


class RechazoIn(BaseModel):
    motivo: str | None = Field(default=None, max_length=2000)


def _sin_contactos(payload: dict, user: Usuario) -> dict:
    """the project rules rule 3: source contacts are visible only to analysts."""
    if puede(user.rol, "ver_contactos"):
        return payload
    return {k: v for k, v in payload.items() if k not in _CONTACTOS}


def _contenido_visible(contenido: dict | None, user: Usuario) -> dict | None:
    """Rule 3: the representative and the phones the agents kept stay with analysts."""
    if contenido is None or puede(user.rol, "ver_contactos"):
        return contenido
    c = {k: v for k, v in contenido.items() if k != "telefonos"}
    for clave in ("clasificacion", "deteccion", "deteccion_original"):
        if isinstance(c.get(clave), dict):
            c[clave] = {k: v for k, v in c[clave].items() if k != "representante"}
    return c


async def _duena(session: AsyncSession, user: Usuario) -> bool:
    return user.institucion_id is not None and user.institucion_id == (
        await carga_simat.institucion_simat(session)
    )


def _resumen(p: Propuesta, descripciones: dict) -> str:
    c = p.contenido
    if p.objeto_tipo == "organizacion":
        return c.get("nombre_normalizado", "")
    if p.objeto_tipo == "actor_posible_persona":
        return c.get("nombre", "")
    if p.objeto_tipo == "caso_codice":
        return (c.get("deteccion") or {}).get("titulo") or c.get("referencia") or ""
    if p.objeto_tipo in ("asociacion_hdr", "reactivacion_caso"):
        ref = c.get("referencia") or ""
        # a manual upload has no reference of its own: say what the document is
        return ref if ref and ref != "Carga manual" else (p.justificacion or ref)[:160]
    if p.objeto_tipo == "arbol_causas_caso":
        return f"Causas del conflicto: {c.get('problema') or ''}"[:160]
    if p.objeto_tipo in ("pliego_caso", "acta_caso"):
        return "; ".join(x["texto"] for x in c.get("puntos", []))[:160]
    if p.objeto_tipo in ("fusion_bloqueo", "bloqueo_abc", "levantamiento_abc"):
        return c.get("resumen", "")
    if p.objeto_tipo == "evento_medios":
        return ((c["evento"] or {}).get("resumen") or c["notas"][0]["titulo"] or "")[:160]
    if p.objeto_tipo == "filtro_detector":
        return "Agregar al detector: " + ", ".join(c.get("agregar") or [])
    if p.objeto_tipo == "clasificacion_caso_existente":
        return (c.get("clasificacion") or {}).get("justificacion", "")[:160]
    return (descripciones.get(p.objeto_id) or "")[:160]


def _puntos_vencidos(hoy):
    """Per SIMAT case id: demand/agreement points past their due date and not concluded."""
    plazo = func.left(
        func.coalesce(
            StagingSimatPunto.payload["fechaplazo"].astext,
            StagingSimatPunto.payload["plazoatencion"].astext,
        ),
        10,
    )
    # ISO dates compare as text: no cast, so an impossible SIMAT date ("2026-02-31") can only
    # mis-sort one point instead of failing the whole inbox.
    valido = plazo.op("~")(r"^(19|20)\d{2}-\d{2}-\d{2}$")  # skips "0000-00-00" and blanks
    seguimiento = case(
        (StagingSimatPunto.archivo == "simat:demandapunto", "simat:demandaseguimiento"),
        else_="simat:convenioseguimiento",
    )
    # shortcut: any CONCLUIDO follow-up closes the point, not only the latest one; refine when
    # the SIMAT shows points reopened after being concluded.
    concluido = exists().where(
        StagingSimatPuntoSeguimiento.archivo == seguimiento,
        StagingSimatPuntoSeguimiento.payload["idpunto"].astext == StagingSimatPunto.id_fuente,
        func.upper(func.trim(StagingSimatPuntoSeguimiento.payload["estado"].astext)) == "CONCLUIDO",
    )
    # Literal key: a bound parameter would differ between SELECT and GROUP BY for Postgres.
    caso = StagingSimatPunto.payload.op("->>")(literal_column("'idprincipal'"))
    return (
        select(caso.label("caso"), func.count().label("n"))
        .where(valido, plazo < hoy.isoformat(), ~concluido)
        .group_by(caso)
        .subquery()
    )


async def filtro_bandeja(
    session: AsyncSession, user: Usuario, tipos=BANDEJA, *, por_id: bool = False
) -> list:
    """What a validator's inbox holds; the dashboard counts the same thing. `por_id`: what the
    user may open or decide by id (B1-04), also what the inbox hides by state."""
    if not await _duena(session, user):
        # SIMAT cases and their actors belong to one institution (project rule).
        tipos = tuple(t for t in tipos if t not in (*CASOS_DEL_MINISTERIO, *ACTORES))
    if not puede(user.rol, "administrar"):
        tipos = tuple(t for t in tipos if t not in SOLO_ADMIN)
    # Proposals of older rules/prompt versions stay for the record but are not reviewed again.
    vigentes = or_(
        and_(Propuesta.agente == NORMALIZER, Propuesta.version_prompt == normalizer_config.VERSION),
        and_(
            Propuesta.agente == CLASSIFIER,
            or_(
                Propuesta.version_prompt == PROMPT_VERSION,
                Propuesta.objeto_tipo == "clasificacion_caso_existente",  # still on prompt_v1
            ),
        ),
        and_(
            Propuesta.agente == DETECTOR,
            or_(
                Propuesta.version_prompt.in_(DETECTOR_VIGENTES),
                Propuesta.objeto_tipo == "filtro_detector",  # no prompt behind it
            ),
        ),
        and_(Propuesta.agente == ASOCIADOR, Propuesta.version_prompt == ASOCIADOR_VERSION),
        Propuesta.agente.in_(
            (
                "escalamiento",
                "evaluador",
                "competencia",
                "riesgo",
                "bloqueos",
                "arbol_causas",
                "medios",
                "abc",
            )  # fmt: skip
        ),
    )
    # Escalations and evaluations belong to the case's institution (rule 8).
    suyos = select(Caso.id).where(Caso.institucion_propietaria_id == user.institucion_id)
    propios = and_(
        or_(
            Propuesta.objeto_tipo.notin_(("escalado_caso", "riesgo_caso", "arbol_causas_caso")),
            Propuesta.objeto_id.in_(suyos),
        ),
        or_(
            Propuesta.objeto_tipo.notin_(POR_CONTENIDO),
            Propuesta.contenido["caso_id"].astext.in_(
                suyos.with_only_columns(cast(Caso.id, String))
            ),
        ),
    )
    propios = and_(
        propios,
        or_(
            Propuesta.objeto_tipo.notin_(
                ("fusion_bloqueo", "evento_medios", "bloqueo_abc", "levantamiento_abc")
            ),
            Propuesta.contenido["institucion_id"].astext == str(user.institucion_id),
        ),
    )
    # Another ministry's road blockade (medios) is for the room's map only while it is open;
    # it stays reachable by id and, once decided by hand, in the history.
    en_la_sala = and_(
        Propuesta.contenido["fuera_competencia"].astext == "true",
        Propuesta.estado.in_((EstadoPropuesta.pendiente, EstadoPropuesta.requiere_revision)),
    )
    # Applied by the system at once: the analyst corrects them on the case, not in the inbox.
    aplicadas = Propuesta.aprobada_por_sistema
    # Historical-pass proposals are only measured, never reviewed (spec: pasada histórica).
    alcance = [Propuesta.objeto_tipo.in_(tipos), propios, Propuesta.historica.is_(False)]
    if por_id:  # the decision itself checks the state (pending, applied by the system)
        # What the system applied stays revertible after a version bump (rule 1).
        return [*alcance, or_(vigentes, aplicadas)]
    return [*alcance, vigentes, not_(aplicadas), not_(func.coalesce(en_la_sala, False))]


async def en_alcance(session: AsyncSession, p: Propuesta, user: Usuario) -> bool:
    """Rule 8, roles and live versions by id: the same scope as the inbox (B1-04)."""
    filtro = await filtro_bandeja(session, user, por_id=True)
    return (
        await session.scalar(select(Propuesta.id).where(Propuesta.id == p.id, *filtro)) is not None
    )


def _caso_id(p: Propuesta):
    """The case a proposal is about: an evaluation points to a response, so its case is stored."""
    if p.objeto_tipo in POR_CONTENIDO:
        return uuid.UUID(p.contenido["caso_id"])
    return p.objeto_id


async def _casos_de(session: AsyncSession, rows: list[Propuesta]) -> dict:
    """Case {id, codigo, titulo} per proposal about an existing case, in one query."""
    ids = {_caso_id(p) for p in rows if p.objeto_tipo in SOBRE_CASO and p.objeto_id}
    filas = await session.execute(select(Caso.id, Caso.codigo, Caso.titulo).where(Caso.id.in_(ids)))
    return {i: {"id": str(i), "codigo": c, "titulo": t} for i, c, t in filas}


@router.get("")
async def listar(
    tipo: str | None = Query(default=None),
    estado: EstadoPropuesta | None = Query(default=None),
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
    agente: str | None = Query(default=None),
    confianza_min: float | None = Query(default=None, ge=0, le=1),
    caso_id: uuid.UUID | None = Query(default=None),
    por_revisar: bool = Query(default=False),
    orden: Literal["llegada", "vencidos"] = Query(default="llegada"),
    origen: Literal["codice", "manual", "prensa", "abc", "sistema"] | None = Query(default=None),
    session: AsyncSession = Depends(get_session),
    user: Usuario = Depends(require_permission("validar")),
):
    if tipo and tipo not in BANDEJA:
        raise HTTPException(422, f"Tipo no válido; use uno de {', '.join(BANDEJA)}.")
    extra = []
    if agente:
        extra.append(Propuesta.agente == agente)
    if confianza_min is not None:
        extra.append(Propuesta.confianza >= confianza_min)
    if caso_id:
        extra.append(Propuesta.objeto_id == caso_id)
    if origen:
        extra.append(propuestas.filtro_origen(origen))
    filtro = [*await filtro_bandeja(session, user, (tipo,) if tipo else BANDEJA), *extra]
    abiertas = Propuesta.estado.in_((EstadoPropuesta.pendiente, EstadoPropuesta.requiere_revision))
    if estado:
        filtro.append(Propuesta.estado == estado)
    elif por_revisar:  # the inbox default: what still needs a person
        filtro.append(abiertas)
    # What waits in each type, whatever type is chosen: the selector shows it.
    por_tipo = dict(
        (
            await session.execute(
                select(Propuesta.objeto_tipo, func.count())
                .where(
                    *await filtro_bandeja(session, user),
                    *extra,
                    abiertas,
                )
                .group_by(Propuesta.objeto_tipo)
            )
        ).all()
    )
    total = await session.scalar(select(func.count()).select_from(Propuesta).where(*filtro))
    vencidos = _puntos_vencidos(hoy_la_paz())
    n_vencidos = func.coalesce(vencidos.c.n, 0)
    orden_por = (
        (Propuesta.created_at.desc(), Propuesta.id.desc())
        if orden == "llegada"
        else (
            n_vencidos.desc(),
            Propuesta.estado,
            Propuesta.confianza.asc().nulls_first(),
            Propuesta.id,
        )
    )
    filas = (
        await session.execute(
            select(Propuesta, n_vencidos)
            .outerjoin(StagingSimatCaso, StagingSimatCaso.id == Propuesta.objeto_id)
            .outerjoin(vencidos, vencidos.c.caso == StagingSimatCaso.payload["id"].astext)
            .where(*filtro)
            # Cases with overdue points first: validating them is what lets their alerts go out.
            .order_by(*orden_por)
            .limit(limit)
            .offset(offset)
        )
    ).all()
    rows = [p for p, _ in filas]
    puntos = {p.id: n for p, n in filas}
    ids = [p.objeto_id for p in rows if p.objeto_id]
    descripciones = dict(
        (
            await session.execute(
                select(StagingSimatCaso.id, StagingSimatCaso.payload["descripcion"].astext).where(
                    StagingSimatCaso.id.in_(ids)
                )
            )
        ).all()
    )
    casos = await _casos_de(session, rows)
    nuevos = await detalle_propuesta.resumenes(session, rows, casos, user.institucion_id)
    apagados: dict = {}  # one switch lookup per type in the page
    esperas = {p.id: await aprobacion_automatica.por_que_espera(session, p, apagados) for p in rows}
    return {
        "total": total,
        "por_tipo": por_tipo,
        "items": [
            {
                "id": str(p.id),
                "agente": p.agente,
                "objeto_tipo": p.objeto_tipo,
                "estado": p.estado.value,
                "aprobada_por_sistema": p.aprobada_por_sistema,
                "confianza": p.confianza,
                "justificacion": p.justificacion,
                "resumen": nuevos.get(p.id) or _resumen(p, descripciones),
                "revision": p.contenido.get("revision", []),
                "codice": _contenido_visible(p.contenido, user)
                if p.objeto_tipo == "caso_codice"
                else None,
                "asociacion": p.contenido if p.objeto_tipo == "asociacion_hdr" else None,
                "caso": casos.get(_caso_id(p)) if p.objeto_tipo in SOBRE_CASO else None,
                "puntos_vencidos": puntos[p.id],
                "vista": detalle_propuesta.vista(p),
                "created_at": p.created_at.isoformat(),
                "origen": propuestas.origen_de(p),
                "espera": esperas[p.id],
            }
            for p in rows
        ],
    }


@router.post("/lote/aprobar")
async def aprobar_lote(
    data: LoteIn,
    session: AsyncSession = Depends(get_session),
    user: Usuario = Depends(require_permission("validar")),
):
    filtro = await filtro_bandeja(session, user, por_id=True)
    alcance = set(
        await session.scalars(select(Propuesta.id).where(Propuesta.id.in_(data.ids), *filtro))
    )
    await session.close()  # the batch opens its own session per id: free this connection
    hechos = iter(
        await propuestas.aprobar_lote(SessionLocal, [i for i in data.ids if i in alcance], user)
    )
    fuera = {"status": 404, "detail": "Propuesta no encontrada."}  # same answer as one by one
    resultados = [
        next(hechos) if i in alcance else {"id": str(i), "error": fuera} for i in data.ids
    ]
    return {"resultados": resultados, "aprobadas": sum("estado" in r for r in resultados)}


@router.get("/{propuesta_id}")
async def detalle(
    propuesta_id: uuid.UUID,
    session: AsyncSession = Depends(get_session),
    user: Usuario = Depends(require_permission("validar")),
):
    p = await session.get(Propuesta, propuesta_id)
    caso_ajeno = (
        p is not None
        and p.objeto_tipo in (*CASOS_DEL_MINISTERIO, *ACTORES)
        and not await _duena(session, user)
    )
    casos_ids = ("escalado_caso", "riesgo_caso", "arbol_causas_caso", *POR_CONTENIDO)
    if p is not None and p.objeto_tipo in casos_ids:
        caso_ajeno = user.institucion_id != await propuestas.caso_institucion(session, p)
    if p is not None and p.objeto_tipo in (
        "fusion_bloqueo",
        "evento_medios",
        "bloqueo_abc",
        "levantamiento_abc",
    ):
        caso_ajeno = not await propuestas.de_la_institucion(session, p, user)
    if p is not None and p.objeto_tipo in SOLO_ADMIN and not puede(user.rol, "administrar"):
        caso_ajeno = True
    # Historical proposals are only measured, never reviewed (same 404 as _revisar).
    # Not en_alcance: reading a proposal of a retired prompt version stays allowed (B1-04).
    if p is None or p.historica or p.objeto_tipo not in BANDEJA or caso_ajeno:
        raise HTTPException(404, "Propuesta no encontrada.")
    out = {
        "id": str(p.id),
        "agente": p.agente,
        "version_prompt": p.version_prompt,
        "objeto_tipo": p.objeto_tipo,
        "estado": p.estado.value,
        "aprobada_por_sistema": p.aprobada_por_sistema,
        "confianza": p.confianza,
        "justificacion": p.justificacion,
        "contenido": _contenido_visible(p.contenido, user),
        "correccion": p.correccion,
        "motivo": p.motivo,
        "origen": propuestas.origen_de(p),
        "created_at": p.created_at.isoformat(),
        "espera": await aprobacion_automatica.por_que_espera(session, p),
    }
    if p.objeto_tipo in SOBRE_CASO:
        out["caso"] = (await _casos_de(session, [p])).get(_caso_id(p))
    # The inbox modal (mezcla A); access to these types was checked above (owner only).
    out["detalle"] = await detalle_propuesta.armar(session, p, user.institucion_id)
    out["contexto"] = await detalle_propuesta.contexto(session, p, user.institucion_id)
    if out["detalle"] and not puede(user.rol, "ver_contactos"):
        out["detalle"]["representante"] = None
    if p.objeto_tipo != "clasificacion_caso":
        return out

    staging = await session.get(StagingSimatCaso, p.objeto_id)
    if staging is None:
        raise HTTPException(404, "El registro del SIMAT ya no existe en staging.")
    simat_id = staging.payload["id"]
    caso = await carga_simat.normalizadas(session, StagingSimatCaso, id=simat_id)

    async def hijos(model, archivo=None):
        filas = await carga_simat.normalizadas(session, model, idprincipal=simat_id)
        return [
            {
                "original": _sin_contactos(f.payload, user),
                "normalizado": n.contenido["limpio"],
                "cambios": n.contenido["cambios"],
            }
            for f, n in filas
            if archivo is None or f.archivo == archivo
        ]

    out["caso"] = {
        "original": _sin_contactos(staging.payload, user),
        "normalizado": caso[0][1].contenido["limpio"] if caso else None,
        "cambios": caso[0][1].contenido["cambios"] if caso else [],
    }
    out["seguimientos"] = await hijos(StagingSimatSeguimiento)
    out["demandas"] = await hijos(StagingSimatPunto, "simat:demandapunto")
    out["compromisos"] = await hijos(StagingSimatPunto, "simat:conveniopunto")
    out["seguimientos_de_puntos"] = await hijos(StagingSimatPuntoSeguimiento)
    return out


async def _revisar(session, propuesta_id, user, accion, correccion=None, motivo=None):
    p = await session.get(Propuesta, propuesta_id)
    if p is None or not await en_alcance(session, p, user):
        raise HTTPException(404, "Propuesta no encontrada.")  # same answer as the inbox gives
    try:
        p = await propuestas.revisar(session, propuesta_id, user, accion, correccion, motivo)
    except propuestas.RevisionError as e:
        raise HTTPException(e.status_code, e.detail) from None
    out = {"id": str(p.id), "estado": p.estado.value}
    if p.objeto_tipo == "caso_codice" and p.estado in (
        EstadoPropuesta.aprobada,
        EstadoPropuesta.corregida,
    ):
        caso_id = await carga_codice.caso_creado(session, p)  # the inbox opens the new case
        out["caso_id"] = str(caso_id) if caso_id else None
    return out


@router.post("/{propuesta_id}/aprobar")
async def aprobar(
    propuesta_id: uuid.UUID,
    session: AsyncSession = Depends(get_session),
    user: Usuario = Depends(require_permission("validar")),
):
    return await _revisar(session, propuesta_id, user, EstadoPropuesta.aprobada)


@router.post("/{propuesta_id}/corregir")
async def corregir(
    propuesta_id: uuid.UUID,
    data: CorreccionIn,
    session: AsyncSession = Depends(get_session),
    user: Usuario = Depends(require_permission("validar")),
):
    return await _revisar(
        session, propuesta_id, user, EstadoPropuesta.corregida, data.correccion, data.motivo
    )


@router.post("/{propuesta_id}/rechazar")
async def rechazar(
    propuesta_id: uuid.UUID,
    data: RechazoIn,
    session: AsyncSession = Depends(get_session),
    user: Usuario = Depends(require_permission("validar")),
):
    return await _revisar(session, propuesta_id, user, EstadoPropuesta.rechazada, None, data.motivo)


@router.post("/{propuesta_id}/revertir")
async def revertir(
    propuesta_id: uuid.UUID,
    data: RevertirIn,
    session: AsyncSession = Depends(get_session),
    user: Usuario = Depends(require_permission("revisar_muestra")),
):
    p = await session.get(Propuesta, propuesta_id)
    # Historical proposals are measured, never applied, so never reverted (en_alcance).
    if p is None or not await en_alcance(session, p, user):
        raise HTTPException(404, "Propuesta no encontrada.")
    try:
        await aprobacion_automatica.revertir_manual(session, p, user, data.motivo)
    except propuestas.RevisionError as e:
        raise HTTPException(e.status_code, e.detail) from None
    await session.commit()
    return {"id": str(p.id), "estado": p.estado.value}


@router.post("/{propuesta_id}/confirmar")
async def confirmar(
    propuesta_id: uuid.UUID,
    session: AsyncSession = Depends(get_session),
    user: Usuario = Depends(require_permission("revisar_muestra")),
):
    """An analyst's go-ahead on what the system created: a case (no wait before the SIMAT), a
    press fact or an ABC blockade (labelled right, sample closed)."""
    p = await session.get(Propuesta, propuesta_id)
    if p is None or not await en_alcance(session, p, user):
        raise HTTPException(404, "Propuesta no encontrada.")
    try:
        await aprobacion_automatica.confirmar(session, p, user)
    except propuestas.RevisionError as e:
        raise HTTPException(e.status_code, e.detail) from None
    await session.commit()
    return {"id": str(p.id), "confirmada": True}
