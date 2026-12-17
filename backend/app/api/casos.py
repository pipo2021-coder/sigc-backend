"""Cases and the case record (ficha). Every query goes through filtrar_casos (project rule)."""

import uuid
from datetime import date, timedelta
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, File, HTTPException, Query, Response, UploadFile
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field, StringConstraints, model_validator
from sqlalchemy import String, and_, cast, exists, false, func, literal, or_, select, tuple_
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import defer

from app.agents.arbol_causas import tasks as arbol_tasks
from app.agents.evaluador import tasks as evaluador_tasks
from app.agents.lectura_proyectos import agent as lectura_agent
from app.agents.llm import contactos_para, quitar_contactos
from app.agents.normalizer.config import CONTACT_FIELDS
from app.agents.recomendador import tasks as recomendador_tasks
from app.agents.riesgo import rubrica
from app.api.compromisos import situacion
from app.api.deps import (
    filtrar_casos,
    get_current_user,
    persona_visible,
    require_permission,
    unidades_bajo,
)
from app.api.documentos import encolar
from app.core.audit import audit_bulk
from app.core.config import settings
from app.core.dates import LA_PAZ, ahora, hoy_la_paz, plazo_efectivo
from app.core.db import get_session
from app.core.permissions import puede
from app.models import (
    Acuerdo,
    AnalisisProyectos,
    Auditoria,
    Caso,
    CasoActor,
    CasoDocumento,
    CasoHdr,
    Compromiso,
    Contacto,
    Demanda,
    Documento,
    Entidad,
    EstadoCaso,
    Evento,
    Fase,
    Municipio,
    Organizacion,
    Persona,
    Propuesta,
    Proyecto,
    RecomendacionCaso,
    Respuesta,
    Sector,
    Seguimiento,
    StagingSimatCaso,
    Usuario,
)
from app.models.base import Alcance, Origen, Rol
from app.models.caso import RolActor
from app.models.catalogs import Ministerio, Tendencia
from app.models.historial import RiesgoHistorial
from app.models.propuesta import EstadoPropuesta
from app.schemas.seguimiento import EventoIn
from app.services import (
    arbol_causas,
    avances_hdr,
    escalamiento,
    gasto_ia,
    matriz,
    procedencia,
    propuestas,
    reversion,
)
from app.services import escalera as escalera_svc
from app.services import lectura_proyectos as lectura_svc
from app.services import parecidos as parecidos_svc
from app.services import respuestas as respuestas_svc
from app.services.almacen import guardar_documento
from app.services.aprobacion_automatica import NOMBRES as NOMBRES_TIPO
from app.services.aprobacion_automatica import SISTEMA_EMAIL, validado_por
from app.services.asignacion import (
    aplicada_por_sistema,
    origen_asignacion,
    plazo_sugerido,
    unidad_sugerida,
)
from app.services.conflicto_manual import crear_conflicto
from app.services.conocimiento import clave as clave_nombre
from app.services.consultas import (
    caso_activo_sql,
    con_vencidos_sql,
    en_conflicto_sql,
    literal_like,
    sin_tildes,
    validar_catalogo,
)
from app.services.edicion import _bloquear, _no_cerrado, editar_caso
from app.services.estados import (
    CASO_INACTIVO,
    COMPROMISO_CERRADO,
    DEMANDA_ABIERTA_O_INCUMPLIDA,
    DEMANDA_SIN_RESPUESTA_PENDIENTE,
)
from app.services.panorama import panorama, trabas
from app.services.parecidos_desenlace import parecidos_con_lecciones
from app.services.prisma import presente
from app.services.respuestas import serializar
from app.services.riesgo import (
    explicar,
    factores,
    nivel_agente,
    nivel_vigente,
    piso_fase,
    riesgo_vigente,
    riesgo_vigente_sql,
)
from app.services.seguimiento import cerrar_caso
from app.services.tablero import _FECHA_CASO

router = APIRouter(prefix="/casos", tags=["casos"])
# The analyst's result of a converted point, as the evaluator's point estado.
ESTADO_DE_RESULTADO = {"satisface": "atendido", "parcial": "parcial", "no_satisface": "no_atendido"}


def _ficha_respuesta(
    r, unidades, user, proyecto=None, sistema=None, sugerido=None, promesa=None
) -> dict:
    del_sistema = sistema is not None and (r.evaluacion or {}).get("usuario_id") == str(sistema)
    return serializar(r, unidades) | {
        "puede_subir": r.origen == Origen.codice
        and r.documento_id is None
        and puede(user.rol, "registrar"),
        "proyecto": proyecto,
        # the evaluation in force was the system's (aprobacion_automatica): the analyst corrects
        "evaluada_por_sistema": del_sistema,
        "validado": bool((r.evaluacion or {}).get("resultado")) and not del_sistema,
        # the evaluator's verdict still waiting for the analyst, and its proposal (Confirmar)
        "sugerido": sugerido[0] if sugerido else None,
        "sugerido_propuesta_id": sugerido[1] if sugerido else None,
        "promesa": promesa,  # the dated promise the evaluator read (preloads "Cumple en parte")
    }


def _devolucion(item) -> dict | None:
    if item.devuelto_at is None:
        return None
    return {"motivo": item.devuelto_motivo, "fecha": item.devuelto_at.isoformat()}


def _iso(d):
    return d.isoformat() if d else None


def _caso(c: Caso, municipio: str | None = None) -> dict:
    return {
        "id": str(c.id),
        "codigo": c.codigo,
        "titulo": c.titulo,
        "tipo_origen": c.tipo_origen.value,
        "estado": c.estado,
        "fase": c.fase,
        "tendencia": c.tendencia,
        "sector": c.sector_id,
        "alcance": c.alcance.value,
        "municipio_ine": c.municipio_ine,
        "municipio": municipio,
        "fecha_inicio": _iso(c.fecha_inicio),
        "simat_id": c.simat_id,
        "origen": c.origen.value,
        "calidad": c.calidad.value,
    }


@router.get("")
async def listar(
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
    q: str | None = Query(default=None, max_length=100),
    estado: str | None = None,
    fase: str | None = None,
    sector: str | None = None,
    departamento: str | None = None,
    municipio: str | None = None,
    unidad: uuid.UUID | None = None,
    orden: Literal["riesgo", "matriz", "movimiento"] | None = None,
    activos: bool = False,
    vencidos: bool = False,
    conflicto: bool = False,
    tendencia: str | None = None,
    desde: date | None = None,  # on fecha_inicio (the matrix: else the registration day)
    hasta: date | None = None,
    actor: uuid.UUID | None = None,  # organization or person taking part in the case
    session: AsyncSession = Depends(get_session),
    user: Usuario = Depends(get_current_user),
):
    base = filtrar_casos(select(Caso), user)
    if actor is not None:
        base = base.where(
            select(CasoActor.id)
            .where(
                CasoActor.caso_id == Caso.id,
                or_(CasoActor.organizacion_id == actor, CasoActor.persona_id == actor),
            )
            .correlate(Caso)
            .exists()
        )
    if estado is not None:
        await validar_catalogo(session, "estado", EstadoCaso.codigo, estado)
    for nombre, modelo, valor, campo in (
        ("fase", Fase, fase, Caso.fase),
        ("sector", Sector, sector, Caso.sector_id),
        ("tendencia", Tendencia, tendencia, Caso.tendencia),
    ):
        if valor is not None:
            await validar_catalogo(session, nombre, modelo.codigo, valor)
            base = base.where(campo == valor)
    # The matrix dates a case without a start by its registration day, as the Tablero and the
    # map do (B4-48); the list keeps the start date alone, the rule Actores counts with.
    fecha_caso = _FECHA_CASO if orden == "matriz" else Caso.fecha_inicio
    if desde is not None:
        base = base.where(fecha_caso >= desde)
    if hasta is not None:
        base = base.where(fecha_caso <= hasta)
    if municipio is not None:
        await validar_catalogo(session, "municipio", Municipio.codigo_ine, municipio)
        base = base.where(Caso.municipio_ine == municipio)
    if departamento is not None:
        await validar_catalogo(session, "departamento", Municipio.departamento, departamento)
        base = base.where(
            Caso.municipio_ine.in_(
                select(Municipio.codigo_ine).where(Municipio.departamento == departamento)
            )
        )
    if q and q.strip():
        patron = func.unaccent(func.lower(literal_like(q.strip())))
        coincide = lambda col: sin_tildes(col).like(patron, escape="\\")  # noqa: E731
        base = base.where(
            or_(
                coincide(Caso.codigo),
                coincide(Caso.titulo),
                select(CasoActor.id)
                .outerjoin(Organizacion, Organizacion.id == CasoActor.organizacion_id)
                .outerjoin(Persona, Persona.id == CasoActor.persona_id)  # person actors too
                .where(
                    CasoActor.caso_id == Caso.id,
                    or_(
                        coincide(func.coalesce(Organizacion.nombre_normalizado, Persona.nombre)),
                        coincide(func.coalesce(Organizacion.sigla, "")),
                    ),
                )
                .correlate(Caso)
                .exists(),
            )
        )
    if unidad is not None:
        propias = unidades_bajo(unidad)
        base = base.where(
            or_(
                select(Demanda.id)
                .where(Demanda.caso_id == Caso.id, Demanda.entidad_responsable_id.in_(propias))
                .correlate(Caso)
                .exists(),
                select(Compromiso.id)
                .join(Acuerdo, Acuerdo.id == Compromiso.acuerdo_id)
                .where(Acuerdo.caso_id == Caso.id, Compromiso.entidad_responsable_id.in_(propias))
                .correlate(Caso)
                .exists(),
            )
        )
    # Quick filters (chips) last: their counts follow every other filter but not each other.
    hoy = hoy_la_paz()
    # a liaison counts only what is assigned to its unit or below, like the Compromisos page
    del_enlace = unidades_bajo(user.entidad_id) if user.rol == Rol.entidad else None
    con_vencidos = con_vencidos_sql(hoy, del_enlace)
    es_activo = caso_activo_sql()  # same as the dashboard
    conteos = {}
    for clave, cond in (
        ("activos", es_activo), ("vencidos", con_vencidos),
        ("conflicto", en_conflicto_sql()), ("vigilancia", Caso.estado == "vigilancia"),
        ("cerrado", Caso.estado == "cerrado"),
    ):  # fmt: skip
        conteos[clave] = await session.scalar(
            select(func.count()).select_from(base.where(cond).subquery())
        )
    if estado is not None:
        base = base.where(Caso.estado == estado)
    if activos:
        base = base.where(es_activo)
    if vencidos:
        base = base.where(con_vencidos)
    if conflicto:
        base = base.where(en_conflicto_sql())
    total = await session.scalar(select(func.count()).select_from(base.subquery()))
    # newest first (registered last); movimiento: last touched first, the flow of work (a case
    # born days ago but updated a minute ago leads), also the tiebreak of riesgo and matriz
    movimiento = [Caso.updated_at.desc(), Caso.fecha_inicio.desc().nulls_last(), Caso.codigo]
    orden_por = [Caso.created_at.desc(), Caso.codigo.desc()]
    if orden == "movimiento":
        orden_por = movimiento
    elif orden == "riesgo":
        orden_por = [riesgo_vigente_sql().desc().nulls_last(), *movimiento]
    elif orden == "matriz":  # SIMAT matrix: highest phase first, then growing before falling
        nivel = lambda modelo, col: (  # noqa: E731
            select(modelo.orden).where(modelo.codigo == col).correlate(Caso).scalar_subquery()
        )
        orden_por = [
            nivel(Fase, Caso.fase).desc().nulls_last(),
            nivel(Tendencia, Caso.tendencia).asc().nulls_last(),
            # The matrix loads page after page by offset: the tiebreak must not move while it
            # does (`updated_at` would let an edited case jump over a page and be skipped).
            Caso.created_at.desc(),
            Caso.id,
        ]
    rows = await session.execute(
        base.add_columns(Municipio.nombre)
        .outerjoin(Municipio, Municipio.codigo_ine == Caso.municipio_ine)
        .order_by(*orden_por)
        .limit(limit)
        .offset(offset)
    )
    filas = rows.all()
    extra = await _resumen_lista(session, [c.id for c, _ in filas], hoy, del_enlace)
    conflictos = await escalamiento.en_conflicto(session, [c.id for c, _ in filas])
    procedencias = await procedencia.procedencia_casos(session, [c for c, _ in filas])
    # only the matrix shows (and pays for) who put the phase and the trend (B4-52)
    de_ia = await matriz.puesto_por_ia(session, [c for c, _ in filas]) if orden == "matriz" else {}
    actor_ficha = None
    if actor is not None:
        # rule 8: the name only when the actor takes part in a case this user can see
        nombre = await session.scalar(
            filtrar_casos(
                select(func.coalesce(Organizacion.nombre_normalizado, Persona.nombre))
                .select_from(CasoActor)
                .join(Caso, Caso.id == CasoActor.caso_id)
                .outerjoin(Organizacion, Organizacion.id == CasoActor.organizacion_id)
                .outerjoin(Persona, Persona.id == CasoActor.persona_id)
                .where(or_(CasoActor.organizacion_id == actor, CasoActor.persona_id == actor))
                .limit(1),
                user,
            )
        )
        actor_ficha = {"id": str(actor), "nombre": nombre} if nombre else None
    out = {
        "total": total,
        "conteos": conteos,
        "actor": actor_ficha,
        "items": [
            _caso(c, m)
            | {
                "riesgo": riesgo_vigente(c),
                "riesgo_nivel": nivel_vigente(c),
                # same rule as the chip: only an active case carries the mark
                "conflicto": conflictos.get(c.id) if c.estado not in CASO_INACTIVO else None,
                "procedencia": procedencias[c.id],
                **({"puesto_por_ia": de_ia[c.id]} if c.id in de_ia else {}),
                **extra[c.id],
            }
            for c, m in filas
        ],
    }
    return contactos_para(user.rol, out)  # rule 3: free texts (B2-01)


async def _resumen_lista(session: AsyncSession, ids: list[uuid.UUID], hoy, propias=None) -> dict:
    """Per case of the page: first demanding organization, open items by deadline (the same
    rule as the deadlines agent, via compromisos.situacion; only those of `propias` units when
    given) and the latest dated follow-up."""
    out = {
        i: {
            "organizacion": None,
            "plazos": {"vencidos": 0, "por_vencer": 0},
            "ultimo_seguimiento": None,
        }
        for i in ids
    }
    if not ids:
        return out
    ultimos = await session.execute(
        select(Seguimiento.caso_id, Seguimiento.fecha, Seguimiento.situacion)
        .where(Seguimiento.caso_id.in_(ids))
        .distinct(Seguimiento.caso_id)
        .order_by(
            Seguimiento.caso_id,
            Seguimiento.fecha.desc().nulls_last(),
            Seguimiento.created_at.desc(),
        )
    )
    for caso_id, fecha, texto in ultimos:
        out[caso_id]["ultimo_seguimiento"] = {"fecha": _iso(fecha), "situacion": texto}
    orgs = await session.execute(
        select(CasoActor.caso_id, func.coalesce(Organizacion.nombre_normalizado, Persona.nombre))
        .outerjoin(Organizacion, Organizacion.id == CasoActor.organizacion_id)
        .outerjoin(Persona, Persona.id == CasoActor.persona_id)
        .where(CasoActor.caso_id.in_(ids), CasoActor.rol == RolActor.demandante)
        .order_by(CasoActor.created_at)
    )
    for caso_id, nombre in orgs:
        out[caso_id]["organizacion"] = out[caso_id]["organizacion"] or nombre
    demandas = select(Demanda).where(Demanda.caso_id.in_(ids))
    compromisos = (
        select(Compromiso, Acuerdo.caso_id)
        .join(Acuerdo, Acuerdo.id == Compromiso.acuerdo_id)
        .where(Acuerdo.caso_id.in_(ids))
    )
    if propias is not None:
        demandas = demandas.where(Demanda.entidad_responsable_id.in_(propias))
        compromisos = compromisos.where(Compromiso.entidad_responsable_id.in_(propias))
    items = [(d.caso_id, d.estado, plazo_efectivo(d)) for d in await session.scalars(demandas)] + [
        (caso_id, k.estado, plazo_efectivo(k)) for k, caso_id in await session.execute(compromisos)
    ]
    for caso_id, estado, plazo in items:
        s = situacion(estado, plazo, hoy)
        if s in ("vencido", "por_vencer"):
            out[caso_id]["plazos"]["vencidos" if s == "vencido" else "por_vencer"] += 1
    return out


ESPERA_RIESGO = timedelta(minutes=10)


async def _bloque_riesgo(session: AsyncSession, caso: Caso, user: Usuario) -> dict:
    f = await factores(session, caso)
    autor = caso.riesgo_manual_por and await session.get(Usuario, caso.riesgo_manual_por)
    vigente = riesgo_vigente(caso)
    actual = caso.riesgo_propuesta_id and await session.get(Propuesta, caso.riesgo_propuesta_id)
    agente = bool(actual) and caso.riesgo_estado != "formula"
    c = actual.contenido if agente else {}
    pesos = rubrica.PESOS

    def _item(k: str) -> dict:
        return {"texto": c["razones"][k], "cita": c["evidencias"][k]}

    puntos = c.get("puntos", {})
    razones = [
        _item(k)
        for k in sorted(
            (k for k, v in puntos.items() if v is not None),
            key=lambda k: -pesos[k] * puntos[k],
        )
    ]
    subidas = []
    if agente:
        previa = await session.scalar(
            select(Propuesta)
            .where(
                Propuesta.agente == "riesgo",
                Propuesta.objeto_tipo == "riesgo_caso",
                Propuesta.objeto_id == caso.id,
                Propuesta.id != actual.id,
                Propuesta.historica.is_(False),
                Propuesta.created_at < actual.created_at,
                Propuesta.contenido.has_key("calculo"),  # any state, replaced included
            )
            .order_by(Propuesta.created_at.desc())
            .limit(1)
        )
        if previa:
            antes = previa.contenido.get("puntos", {})
            subidas = [
                {**_item(k), "fecha": actual.created_at.astimezone(LA_PAZ).isoformat()}
                for k in sorted(puntos, key=lambda k: -pesos[k] * (puntos[k] or 0))
                if puntos[k] is not None and puntos[k] > (antes.get(k) or 0)
            ][:3]
    inicio = await session.scalar(
        select(func.min(Propuesta.created_at)).where(
            Propuesta.agente == "riesgo",
            Propuesta.objeto_tipo == "riesgo_caso",
            Propuesta.objeto_id == caso.id,
            Propuesta.historica.is_(False),
        )
    )
    historial = (
        await session.execute(
            select(RiesgoHistorial.fecha, RiesgoHistorial.riesgo)
            .where(RiesgoHistorial.caso_id == caso.id)
            .order_by(RiesgoHistorial.fecha.desc())
            .limit(30)
        )
    ).all()
    manual = caso.riesgo_manual is not None
    return {
        "vigente": vigente,
        "manual": caso.riesgo_manual,
        "motivo_manual": caso.motivo_riesgo_manual,
        "manual_por": autor.nombre if autor else None,
        "manual_at": _iso(caso.riesgo_manual_at),
        "calculado": caso.riesgo_calculado,
        "componentes": explicar(f),
        "piso_fase": piso_fase(f),
        "nivel": nivel_vigente(caso),
        "estado": "manual" if manual else caso.riesgo_estado,
        # The agent's level under a manual priority: the one Corregir/Confirmar act on.
        "nivel_evaluado": caso.riesgo_nivel if agente else None,
        "provisional": (
            caso.riesgo_estado == "propuesto"
            and not manual
            and bool(c.get("calculo", {}).get("provisional"))
        ),
        "propuesta_id": str(actual.id) if agente and puede(user.rol, "validar") else None,
        # A new case whose first agent reading has not arrived: the ficha waits for it instead of
        # showing the formula's level with no reasons (Álvaro, 05/11/2026).
        "calculando": (
            caso.riesgo_estado == "formula"
            and caso.estado != "cerrado"  # B2-08: the daily queue skips it; never wait on one
            and not manual
            and inicio is None
            and ahora() - caso.created_at < ESPERA_RIESGO
        ),
        "historial": [{"fecha": d.isoformat(), "valor": v} for d, v in reversed(historial)],
        "inicio_agente": inicio and inicio.astimezone(LA_PAZ).isoformat(),
        "subidas": subidas,
        "razones": razones,
    }


def _arbol_visible(arbol: dict | None, user: Usuario) -> dict | None:
    """Every role sees the tree; only roles that see contacts get them inside its text (rule 3)."""
    if not arbol or puede(user.rol, "ver_contactos"):
        return arbol
    limpio = quitar_contactos
    return {
        **arbol,
        "problema": limpio(arbol["problema"]),
        "causas": [
            {**c, "texto": limpio(c["texto"]), "cita": limpio(c["cita"])} for c in arbol["causas"]
        ],
    }


async def _arbol_aplicado(session: AsyncSession, caso: Caso, user: Usuario) -> dict:
    """B2-16: whether the tree in force was put by the system (Confirmar / Corregir for the roles
    with `validar`), and who validated it otherwise."""
    pid = (caso.arbol_causas or {}).get("propuesta_id")
    p = await session.get(Propuesta, uuid.UUID(pid)) if pid else None
    nombre, fecha = await validado_por(session, p)
    del_sistema = bool(
        p and p.aprobada_por_sistema and p.estado == EstadoPropuesta.aprobada and not nombre
    )
    return {
        "arbol_aplicado_por_sistema": del_sistema,
        "arbol_validado_por": nombre,
        "arbol_validado_at": fecha,
        "arbol_propuesta_id": str(p.id) if del_sistema and puede(user.rol, "validar") else None,
    }


async def _arbol_estado(session: AsyncSession, caso: Caso, pendiente: bool) -> str | None:
    """B2-36: `en_validacion` (a proposal waits for a person; only for `validar`), `generando`
    (no tree yet and the sweep will make it on its own), else None: the ficha promises nothing."""
    if pendiente:
        return "en_validacion"
    if caso.arbol_causas is None and await arbol_causas.se_genera_solo(session, caso.id):
        return "generando"
    return None


async def _riesgo_aplicado(session: AsyncSession, caso: Caso) -> dict:
    """Whether the level in force was put by the system (the analyst corrects or confirms it),
    and who validated it otherwise."""
    p = caso.riesgo_propuesta_id and await session.get(Propuesta, caso.riesgo_propuesta_id)
    nombre, fecha = await validado_por(session, p)
    return {
        # A corrected one turns `corregida`, a confirmed one has its audit row: then a person's.
        "riesgo_aplicado_por_sistema": bool(
            p and p.aprobada_por_sistema and p.estado == EstadoPropuesta.aprobada and not nombre
        ),
        "riesgo_evaluado_at": _iso(p.created_at) if p else None,
        "riesgo_validado_por": nombre,
        "riesgo_validado_at": fecha,
    }


SIN_ASIGNACION = {
    "asignacion_origen": None,
    "asignado_por": None,
    "asignacion_propuesta_id": None,
    "asignado_at": None,
}


async def _asignaciones(session: AsyncSession, demandas, user: Usuario) -> dict:
    """Per demand: who put its unit in force (B2-18), from the audit row that put it. `sistema`:
    the detector at creation, or the system (with the competence it applied, for Confirmar by
    the roles with `validar`); `persona`: who assigned it or validated the system's, by name."""
    sistema = await session.scalar(
        select(Usuario.id).where(func.lower(Usuario.email) == SISTEMA_EMAIL)
    )
    out = {}
    for d in demandas:
        if not (d.entidad_responsable_id and d.asignado_at):
            continue
        origen, por, pid = "sistema", None, None
        if d.asignacion_origen != "derivacion":
            fila, p = await origen_asignacion(session, d)
            if fila is None or fila.usuario_id not in (None, sistema):  # a person's (or unknown)
                origen = "persona"
                por = fila and await session.scalar(
                    select(Usuario.nombre).where(Usuario.id == fila.usuario_id)
                )
            elif aplicada_por_sistema(p):
                por = (await validado_por(session, p))[0]
                if por:
                    origen = "persona"
                elif puede(user.rol, "validar"):
                    pid = str(p.id)
        out[d.id] = {
            "asignacion_origen": origen,
            "asignado_por": por,
            "asignacion_propuesta_id": pid,
            "asignado_at": _iso(d.asignado_at),
        }
    return out


async def _aplicadas_por_sistema(session: AsyncSession, caso: Caso) -> list[dict]:
    """What the system applied to this case on its own, for a reviewer to correct (B1-21)."""
    # The caso_codice that opened the case has no id link to it: its approval's audit row lists
    # the `caso/crear` row (reversion.filas_de).
    creada = await session.scalars(
        select(Auditoria.id).where(
            Auditoria.objeto_tipo == "caso",
            Auditoria.objeto_id == str(caso.id),
            Auditoria.accion == "crear",
        )
    )
    marcas = [
        Auditoria.despues.contains({"auditoria": [str(i)]}) for i in creada
    ]  # no creation row: nothing to match
    de_la_marca = select(cast(Auditoria.objeto_id, UUID)).where(
        Auditoria.accion == reversion.MARCA,  # narrowest first, then the JSONB match
        Auditoria.objeto_tipo == "propuesta",
        or_(*marcas) if marcas else false(),
    )
    filas = await session.scalars(
        select(Propuesta)
        .where(
            Propuesta.estado == EstadoPropuesta.aprobada,
            Propuesta.aprobada_por_sistema,
            Propuesta.historica.is_(False),
            Propuesta.objeto_tipo.notin_(reversion.EVALUACIONES),  # undone from the ficha: 409
            or_(
                Propuesta.objeto_id == caso.id,
                Propuesta.contenido["caso_id"].astext == str(caso.id),
                and_(Propuesta.objeto_tipo == "caso_codice", Propuesta.id.in_(de_la_marca)),
            ),
        )
        .order_by(Propuesta.created_at)
    )
    # B2-10/B2-16: one a person validated shows «Validado por X» in the ficha, not here
    filas = [p for p in filas if not (await validado_por(session, p))[0]]
    return [
        {
            "id": str(p.id),
            "agente": p.agente,
            "objeto_tipo": p.objeto_tipo,
            "nombre": NOMBRES_TIPO.get(p.objeto_tipo, "Otra propuesta"),
            "justificacion": p.justificacion,
            "revisado_at": _iso(p.revisado_at),
        }
        for p in filas
    ]


@router.get("/{caso_id}")
async def ficha(
    caso_id: uuid.UUID,
    session: AsyncSession = Depends(get_session),
    user: Usuario = Depends(get_current_user),
):
    caso = await session.scalar(filtrar_casos(select(Caso).where(Caso.id == caso_id), user))
    if caso is None:
        raise HTTPException(404, "Caso no encontrado.")
    municipio = caso.municipio_ine and await session.get(Municipio, caso.municipio_ine)

    nombre_actor = func.coalesce(Organizacion.nombre_normalizado, Persona.nombre)
    actores = await session.execute(
        select(
            CasoActor.id,
            nombre_actor,
            Organizacion.sigla,
            CasoActor.rol,
            CasoActor.persona_id,
            CasoActor.por_confirmar,
            CasoActor.organizacion_id,
        )  # fmt: skip
        .outerjoin(Organizacion, CasoActor.organizacion_id == Organizacion.id)
        .outerjoin(Persona, CasoActor.persona_id == Persona.id)  # a person can be the actor
        .where(CasoActor.caso_id == caso.id)
        .order_by(CasoActor.rol, nombre_actor)
    )
    demandas_l = (
        await session.scalars(
            select(Demanda).where(Demanda.caso_id == caso.id).order_by(Demanda.numero)
        )
    ).all()
    ajenos = {d.ministerio_competente for d in demandas_l} - {None}
    ministerios = (
        dict((await session.execute(select(Ministerio.codigo, Ministerio.nombre).where(
            Ministerio.codigo.in_(ajenos)))).all())
        if ajenos
        else {}
    )  # fmt: skip
    acuerdos = (await session.scalars(select(Acuerdo).where(Acuerdo.caso_id == caso.id))).all()
    compromisos = (
        await session.scalars(
            select(Compromiso)
            .where(Compromiso.acuerdo_id.in_([a.id for a in acuerdos]))
            .order_by(func.coalesce(Compromiso.plazo_interno, Compromiso.fecha_limite).nulls_last())
        )
    ).all()
    # B2-30: when each cumplido commitment closed — its audit row that turned it cumplido
    cumplidos = [str(c.id) for c in compromisos if c.estado in COMPROMISO_CERRADO]
    cumplido_at = dict(
        (
            await session.execute(
                select(Auditoria.objeto_id, func.max(Auditoria.fecha))
                .where(
                    Auditoria.objeto_tipo == "compromiso",
                    Auditoria.objeto_id.in_(cumplidos),
                    Auditoria.despues["estado"].astext == "cumplido",
                    or_(
                        Auditoria.accion == "crear",
                        Auditoria.antes["estado"].astext != "cumplido",
                    ),
                )
                .group_by(Auditoria.objeto_id)
            )
        ).all()
    ) if cumplidos else {}  # fmt: skip
    respuestas: dict = {}
    for r in await session.scalars(
        select(Respuesta)
        .where(
            Respuesta.demanda_id.in_([d.id for d in demandas_l])
            | Respuesta.compromiso_id.in_([c.id for c in compromisos])
        )
        .order_by(Respuesta.fecha.desc().nulls_last(), Respuesta.created_at.desc())
    ):
        respuestas.setdefault(r.demanda_id or r.compromiso_id, []).append(r)
    ids_unidad = {
        o.entidad_responsable_id for o in (*demandas_l, *compromisos) if o.entidad_responsable_id
    } | {r.entidad_id for rs in respuestas.values() for r in rs if r.entidad_id}
    unidades = {
        e.id: {"id": str(e.id), "nombre": e.nombre}
        for e in await session.scalars(select(Entidad).where(Entidad.id.in_(ids_unidad)))
    }
    # Who is in charge of each point: the titulars from its first aviso up to the viceministerio;
    # their cell and extension only for the roles that see the cargos' contacts (api/cargos).
    contactos = puede(user.rol, "registrar")
    encargados, memo = {}, {}
    for o in (*demandas_l, *compromisos):
        cadena = await escalera_svc.encargados(session, o, caso.institucion_propietaria_id, memo)
        encargados[o.id] = [
            {"nombre": c.titular_nombre, "cargo": c.nombre}
            | ({"celular": c.celular, "interno": c.interno} if contactos else {})
            for c in cadena
        ]
    # Liaisons may return only open items assigned to their unit or below.
    propias = (
        set(await session.scalars(unidades_bajo(user.entidad_id)))
        if user.rol == Rol.entidad and user.entidad_id
        else set()
    )
    # On a closed case they may not act: the server refuses it (B2-08); reading stays.
    actuan = propias if caso.estado != "cerrado" else set()
    seguimientos = (
        await session.scalars(
            select(Seguimiento)
            .where(Seguimiento.caso_id == caso.id)
            .order_by(Seguimiento.fecha.nulls_first())
        )
    ).all()
    avances: dict = {}  # per demand or commitment: what the evaluator read in each follow-up
    por_seg = {s.id: s for s in seguimientos}
    leidos = set(  # an avance whose document the Evaluador has not read can be uploaded again
        await session.scalars(
            select(Propuesta.objeto_id).where(
                Propuesta.objeto_tipo == "evaluacion_seguimiento",
                Propuesta.objeto_id.in_(por_seg),
            )
        )
    )
    por_id = {r.id: r for rs in respuestas.values() for r in rs}
    sistema = await session.scalar(
        select(Usuario.id).where(func.lower(Usuario.email) == SISTEMA_EMAIL)
    )
    for p in await session.scalars(
        select(Propuesta).where(
            Propuesta.objeto_tipo == "evaluacion_seguimiento",
            Propuesta.objeto_id.in_(por_seg),
            Propuesta.estado.in_(
                [EstadoPropuesta.pendiente, EstadoPropuesta.aprobada, EstadoPropuesta.corregida]
            ),
        )
    ):
        seg = por_seg[p.objeto_id]
        # A corrected evaluation shows the analyst's reading of the points it converted (I5).
        corr = (p.correccion or {}) if p.estado == EstadoPropuesta.corregida else {}
        analista = {
            c.get("demanda_id") or c["compromiso_id"]: ESTADO_DE_RESULTADO[c["resultado"]]
            for c in corr.get("puntos") or [corr]
            if (c.get("demanda_id") or c.get("compromiso_id")) and c.get("resultado")
        }
        # Points the system converted, by their item (aprobacion_automatica)
        aplicados = p.contenido.get("aplicados") or {}
        trata = sum(  # still waiting for the analyst
            1
            for x in p.contenido.get("puntos", [])
            if (x.get("demanda_id") or x.get("compromiso_id")) and x.get("estado") != "no_trata"
            and (x.get("demanda_id") or x.get("compromiso_id")) not in aplicados
        )  # fmt: skip
        for x in p.contenido.get("puntos", []):
            item = x.get("demanda_id") or x.get("compromiso_id")
            if item and x.get("estado") != "no_trata":
                rid = aplicados.get(item)
                if rid is None:  # a person converted it: the reply names this proposal
                    rid = next(
                        (
                            str(r.id)
                            for r in respuestas.get(uuid.UUID(item), [])
                            if (r.evaluacion or {}).get("propuesta_id") == str(p.id)
                        ),
                        None,
                    )
                r = por_id.get(uuid.UUID(rid)) if rid else None
                ev = (r.evaluacion or {}) if r else {}
                estado = analista.get(item, x.get("estado"))
                avances.setdefault(item, []).append(
                    {
                        "fecha": _iso(seg.fecha),
                        "documento_id": str(seg.documento_id) if seg.documento_id else None,
                        "situacion": seg.situacion,
                        # an applied point follows its response's evaluation in force
                        "estado": ESTADO_DE_RESULTADO.get(ev.get("resultado"), estado),
                        "sin_validar": p.estado == EstadoPropuesta.pendiente and rid is None,
                        "aplicado_por_sistema": bool(ev) and ev.get("usuario_id") == str(sistema),
                        # a person's decision: approved / corrected, or the reply re-evaluated
                        "validado": (
                            bool(ev.get("resultado")) and ev.get("usuario_id") != str(sistema)
                            if rid
                            else p.estado == EstadoPropuesta.corregida
                            or (p.estado == EstadoPropuesta.aprobada and not p.aprobada_por_sistema)
                        ),
                        "respuesta_id": rid,
                        "respondido": x.get("respondido"),
                        "promesa": x.get("promesa"),
                        "propuesta_id": str(p.id),
                        "seguimiento_id": str(seg.id),
                        "puntos_que_trata": trata,
                        "proyecto": x.get("proyecto"),
                    }
                )
    for v in avances.values():
        v.sort(key=lambda a: a["fecha"] or "")
    # The PRISMA project the evaluator saw a follow-up or a reply talk about (still in PRISMA).
    habla_de, sugeridos, promesas = {}, {}, {}
    for p in await session.scalars(
        select(Propuesta).where(
            Propuesta.objeto_tipo == "evaluacion_respuesta",
            Propuesta.objeto_id.in_({r.id for rs in respuestas.values() for r in rs}),
            Propuesta.estado.in_(
                [EstadoPropuesta.pendiente, EstadoPropuesta.aprobada, EstadoPropuesta.corregida]
            ),
        )
    ):
        habla_de[p.objeto_id] = next(
            (x["proyecto"] for x in p.contenido.get("puntos", []) if x.get("proyecto")), None
        )
        if p.estado == EstadoPropuesta.pendiente:
            sugeridos[p.objeto_id] = (p.contenido.get("resultado"), str(p.id))
        promesas[p.objeto_id] = p.contenido.get("promesa")
    mencionados = {a["proyecto"] for v in avances.values() for a in v} | set(habla_de.values())
    mencionados.discard(None)
    nombres, papeles = {}, {}
    if mencionados:
        nombres = {
            str(i): n
            for i, n in await session.execute(
                select(Proyecto.id, Proyecto.nombre).where(
                    Proyecto.id.in_([uuid.UUID(i) for i in mencionados]), presente()
                )
            )
        }
        # The political reading's role of a project: the AI forecast, closed to entidad (B2-40).
        if puede(user.rol, "ver_urgente"):
            papeles = await lectura_svc.sugeridos(session, caso.id)

    def proyecto_de(i):
        return {"id": i, "nombre": nombres[i], "papel": papeles.get(i)} if i in nombres else None

    for v in avances.values():
        for a in v:
            a["proyecto"] = proyecto_de(a["proyecto"])
    autores = dict(
        (
            await session.execute(
                select(Usuario.id, Usuario.nombre).where(
                    Usuario.id.in_({s.autor_id for s in seguimientos if s.autor_id})
                )
            )
        ).all()
    )
    eventos = (
        await session.scalars(
            select(Evento).where(Evento.caso_id == caso.id).order_by(Evento.inicio.nulls_first())
        )
    ).all()
    lugares = {
        i: (n, d)
        for i, n, d in await session.execute(
            select(Municipio.codigo_ine, Municipio.nombre, Municipio.departamento).where(
                Municipio.codigo_ine.in_({e.municipio_ine for e in eventos if e.municipio_ine})
            )
        )
    }
    staging_ids = (
        await session.scalars(
            select(StagingSimatCaso.id).where(
                StagingSimatCaso.payload["id"].astext == str(caso.simat_id)
            )
        )
    ).all()
    documentos = await session.execute(
        select(Documento)
        .join(CasoDocumento, CasoDocumento.documento_id == Documento.id)
        .where(CasoDocumento.caso_id == caso.id)
        .order_by(CasoDocumento.created_at)
    )
    propuestas = await session.scalars(
        select(Propuesta)
        .where(Propuesta.objeto_id.in_(staging_ids), Propuesta.historica.is_(False))
        .order_by(Propuesta.created_at)
    )
    hdrs = (await session.scalars(select(CasoHdr).where(CasoHdr.caso_id == caso.id))).all()
    principal = caso.codice_expediente
    hdrs = sorted(hdrs, key=lambda h: (f"{h.fuente}:{h.nur}" != principal, h.created_at))
    asignaciones = await _asignaciones(session, demandas_l, user)
    arbol_pendiente = puede(user.rol, "validar") and await arbol_causas.pendiente(session, caso.id)
    out = {
        **_caso(caso, municipio.nombre if municipio else None),
        "departamento": municipio.departamento if municipio else None,
        "riesgo": await _bloque_riesgo(session, caso, user),
        **await _riesgo_aplicado(session, caso),
        "arbol_causas": _arbol_visible(caso.arbol_causas, user),
        "arbol_causas_pendiente": arbol_pendiente,
        "arbol_causas_estado": await _arbol_estado(session, caso, arbol_pendiente),
        **await _arbol_aplicado(session, caso, user),
        "conflicto": (await escalamiento.en_conflicto(session, [caso.id])).get(caso.id),
        "descripcion": caso.descripcion,
        "detalle": caso.detalle,
        "codice_expediente": caso.codice_expediente,
        "procedencia": (await procedencia.procedencia_casos(session, [caso]))[caso.id],
        "prensa": await procedencia.prensa_de_caso(session, caso.id),
        "hdrs": [
            {"id": str(h.id), "fuente": h.fuente, "nur": h.nur, "origen": h.origen} for h in hdrs
        ],
        "actores": [
            {
                "id": str(i),
                "nombre": n,
                "sigla": s,
                "rol": r.value,
                "tipo": "persona" if per else "organizacion",
                "por_confirmar": dudoso,
                "organizacion_id": str(o) if o else None,
                "persona_id": str(per) if per else None,
            }  # fmt: skip
            for i, n, s, r, per, dudoso, o in actores.all()
        ],
        **(
            {
                "contactos": [
                    {
                        "nombre": c.nombre,
                        "cargo": c.cargo,
                        "telefonos": c.telefonos,
                        "origen": c.origen.value,
                        "organizacion_id": str(c.organizacion_id) if c.organizacion_id else None,
                        "persona_id": str(c.persona_id) if c.persona_id else None,
                    }
                    for c in await session.scalars(
                        select(Contacto)
                        .where(Contacto.caso_id == caso.id)
                        .order_by(Contacto.nombre)
                    )
                ]
            }
            if puede(user.rol, "ver_contactos")
            else {}
        ),  # fmt: skip
        "demandas": [
            {
                "id": str(d.id),
                "entidad": unidades.get(d.entidad_responsable_id),
                **asignaciones.get(d.id, SIN_ASIGNACION),
                "encargados": encargados.get(d.id, []),
                "fuera_de_competencia": d.fuera_de_competencia,
                "corresponde_a": ministerios.get(d.ministerio_competente),
                "cerrado": d.estado in DEMANDA_SIN_RESPUESTA_PENDIENTE,
                "devolucion": _devolucion(d),
                "puede_devolver": d.entidad_responsable_id in actuan
                and d.estado not in DEMANDA_SIN_RESPUESTA_PENDIENTE,
                "puede_subir_borrador": d.entidad_responsable_id in actuan
                and d.estado in DEMANDA_ABIERTA_O_INCUMPLIDA,
                "puede_ver_borradores": puede(user.rol, "validar")
                or d.entidad_responsable_id in propias,
                "numero": d.numero,
                "sector_id": d.sector_id,
                "base_legal": d.base_legal,
                "texto": d.texto,
                "estado": d.estado.value,
                "plazo": _iso(plazo_efectivo(d)),
                "plazo_externo": _iso(d.plazo),
                "plazo_interno": _iso(d.plazo_interno),
                "fecha_atencion": _iso(d.fecha_atencion),
                "calidad": d.calidad.value,
                "respuestas": [
                    _ficha_respuesta(
                        r,
                        unidades,
                        user,
                        proyecto_de(habla_de.get(r.id)),
                        sistema,
                        sugeridos.get(r.id),
                        promesas.get(r.id),
                    )
                    for r in respuestas.get(d.id, [])
                ],
                "avances": avances.get(str(d.id), []),
            }
            for d in demandas_l
        ],
        "acuerdos": [
            {
                "id": str(a.id),
                "es_cumplimiento": a.es_cumplimiento,
                "fecha_firma": _iso(a.fecha_firma),
                "lugar": a.lugar,
                "compromisos": [
                    {
                        "id": str(c.id),
                        "entidad": unidades.get(c.entidad_responsable_id),
                        "encargados": encargados.get(c.id, []),
                        "cerrado": c.estado in COMPROMISO_CERRADO,
                        "devolucion": _devolucion(c),
                        "puede_devolver": c.entidad_responsable_id in actuan
                        and c.estado not in COMPROMISO_CERRADO,
                        "demanda_id": str(c.demanda_id) if c.demanda_id else None,
                        "evidencia_documento_id": (
                            str(c.evidencia_documento_id) if c.evidencia_documento_id else None
                        ),
                        "texto": c.texto,
                        "estado": c.estado.value,
                        "cumplido_at": _iso(cumplido_at.get(str(c.id))),
                        "fecha_limite": _iso(c.fecha_limite),
                        "plazo": _iso(plazo_efectivo(c)),
                        "plazo_externo": _iso(c.fecha_limite),
                        "plazo_interno": _iso(c.plazo_interno),
                        "respuestas": [
                            _ficha_respuesta(
                                r,
                                unidades,
                                user,
                                proyecto_de(habla_de.get(r.id)),
                                sistema,
                                sugeridos.get(r.id),
                                promesas.get(r.id),
                            )
                            for r in respuestas.get(c.id, [])
                        ],
                        "avances": avances.get(str(c.id), []),
                    }
                    for c in compromisos
                    if c.acuerdo_id == a.id
                ],
            }
            for a in acuerdos
        ],
        "seguimientos": [
            {
                "id": str(s.id),
                "fecha": _iso(s.fecha),
                "registrado": _iso(s.created_at),
                "situacion": s.situacion,
                "fase": s.fase,
                "tendencia": s.tendencia,
                "medida_presion": s.medida_presion_id,
                "tipo_dialogo": s.tipo_dialogo.value if s.tipo_dialogo else None,
                "fuente": s.fuente,
                "fuente_tipo": s.fuente_tipo,
                "reactiva": s.reactiva,
                "evento_id": str(s.evento_id) if s.evento_id else None,
                "autor": autores.get(s.autor_id),
                "fecha_dudosa": s.fecha_dudosa,
                "calidad": s.calidad.value,
                "origen": s.origen.value,
                "codice_cite": s.codice_cite,
                "documento_id": str(s.documento_id) if s.documento_id else None,
                "puede_subir": s.origen == Origen.codice
                and (s.documento_id is None or s.id not in leidos)
                and puede(user.rol, "registrar"),
            }
            for s in seguimientos
        ],
        "eventos": [
            {
                "id": str(e.id),
                "tipo_evento": e.tipo_evento_id,
                "estado": e.estado.value,
                # La Paz wall clock with its offset: the UI shows and edits it as is.
                "inicio": e.inicio.astimezone(LA_PAZ).isoformat() if e.inicio else None,
                "fin": e.fin.astimezone(LA_PAZ).isoformat() if e.fin else None,
                "municipio_ine": e.municipio_ine,
                "municipio": lugares.get(e.municipio_ine, (None, None))[0],
                "departamento": lugares.get(e.municipio_ine, (None, None))[1],
                "ruta": e.ruta,
                "progresiva_km": str(e.progresiva_km) if e.progresiva_km is not None else None,
                "confirmado_abc": e.confirmado_abc_at
                and e.confirmado_abc_at.astimezone(LA_PAZ).isoformat(),
            }
            for e in eventos
        ],
        "documentos": [
            {
                "id": str(d.id),
                "tipo": d.tipo,
                "metodo_texto": (d.extraccion or {}).get("metodo"),
                # First words of the text: lets the user tell documents of the same type apart.
                "resumen": " ".join((d.texto_extraido or "").split())[:70] or None,
                "created_at": _iso(d.created_at),
            }
            for d in documentos.scalars()
        ],
        "aplicadas_por_sistema": await _aplicadas_por_sistema(session, caso)
        if puede(user.rol, "revisar_muestra")
        else [],
        # Agent reasoning and reviewers' reasons are internal to the validators.
        "propuestas": [
            {
                "id": str(p.id),
                "agente": p.agente,
                "objeto_tipo": p.objeto_tipo,
                "estado": p.estado.value,
                "justificacion": p.justificacion,
                "motivo": p.motivo,
                "revisado_at": _iso(p.revisado_at),
            }
            for p in propuestas
            if puede(user.rol, "validar")
        ],
    }
    # Rule 3 (B2-01): phones, e-mails and CIs inside the free texts only for `ver_contactos`.
    return contactos_para(user.rol, out)


def get_destinos_reader():
    """None = live CÓDICE read; tests replace this dependency with a fake."""
    return None


@router.get("/{caso_id}/inversion")
async def inversion(
    caso_id: uuid.UUID,
    session: AsyncSession = Depends(get_session),
    user: Usuario = Depends(get_current_user),
):
    """Investment panorama of the case's zone (PRISMA); same visibility as the ficha."""
    caso = await session.scalar(filtrar_casos(select(Caso).where(Caso.id == caso_id), user))
    if caso is None:
        raise HTTPException(404, "Caso no encontrado.")
    return await panorama(session, caso)


@router.get("/{caso_id}/parecidos")
async def parecidos(
    caso_id: uuid.UUID,
    session: AsyncSession = Depends(get_session),
    user: Usuario = Depends(get_current_user),
):
    """Similar past cases with their outcome; lessons are generated in the background."""
    caso = await _visible(session, caso_id, user)
    return contactos_para(user.rol, await parecidos_con_lecciones(session, caso, user))


@router.get("/{caso_id}/antecedentes")
async def antecedentes(
    caso_id: uuid.UUID,
    session: AsyncSession = Depends(get_session),
    user: Usuario = Depends(get_current_user),
):
    """E17: the other cases of the organizations that demand this one, closed ones too."""
    caso = await _visible(session, caso_id, user)
    return contactos_para(user.rol, await parecidos_svc.antecedentes(session, caso, user))


@router.get("/{caso_id}/lectura-proyectos")
async def lectura_proyectos(
    caso_id: uuid.UUID,
    session: AsyncSession = Depends(get_session),
    user: Usuario = Depends(require_permission("ver_urgente")),  # the AI forecast: not entidad
):
    """Political reading of nearby PRISMA projects; stored by the agent, project data read live."""
    caso = await _visible(session, caso_id, user)
    fila = await session.get(AnalisisProyectos, caso.id)
    lectura = (fila and fila.lectura) or {}
    # Closed, under watch (B5-09) or switched off (B5-13): what is stored is served as it is.
    sin_lectura_nueva = (
        caso.estado if caso.estado in CASO_INACTIVO
        else None if settings.lectura_proyectos_activo
        else "apagada"
    )  # fmt: skip
    al_dia = True
    if sin_lectura_nueva is None:
        h = await lectura_svc.huella(session, caso, fila.foto if fila else None)
        await lectura_agent.encolar_si_cambio(session, caso)  # side effect only
        al_dia = fila is not None and fila.huella == h
        if not al_dia and not lectura.get("fallida") and not lectura.get("puntos"):
            # waiting for the monthly AI cap is said, not left as an endless «pendiente»
            con_presupuesto = await gasto_ia.presupuesto_disponible(session)
            estado = "pendiente" if con_presupuesto else "en_espera"
            return {"estado": estado, "jugada": None, "puntos": []}
    fallo = None
    if lectura.get("fallida"):
        # Why the failed reading is or is not tried again: the card tells it as it is.
        if sin_lectura_nueva is not None:
            situacion = sin_lectura_nueva  # cerrado | vigilancia | apagada: no retry
        elif al_dia:
            situacion = "agotado"  # gave up after its tries: waits for a change
        elif await gasto_ia.presupuesto_disponible(session):
            situacion = "reintenta"  # the next hourly sweep
        else:
            situacion = "sin_presupuesto"
        fallo = {
            "intentos": lectura.get("intentos", 0),
            "situacion": situacion,
            # the provider has been rejecting the calls run after run (e.g. no credit left)
            "rechaza": lectura.get("limites", 0) >= lectura_agent.MAX_LIMITES,
        }
    ids = {uuid.UUID(s["proyecto_id"]) for p in lectura.get("puntos", []) for s in p["proyectos"]}
    z = await lectura_svc.zona_de(session, caso.municipio_ine) if caso.municipio_ine else {}
    hoy, puntos_d = hoy_la_paz(), settings.prisma_desembolso_puntos
    vivos = {}
    for p in await session.scalars(
        select(Proyecto).options(defer(Proyecto.embedding)).where(Proyecto.id.in_(ids), presente())
    ):
        nombre, km, propio = (
            lectura_svc.ubicar(p, z, caso.municipio_ine)
            if z and {p.municipio_ine, *(p.flags_calidad or {}).get("municipios", [])} & z.keys()
            else (None, None, False)
        )
        vivos[str(p.id)] = {
            "nombre": p.nombre, "municipio": nombre, "distancia_km": 0.0 if propio else km,
            "estado": p.estado, "sector": p.sector, "avance_fisico": p.avance_fisico,
            "avance_financiero": p.avance_financiero, "inversion_total": p.inversion_total,
            "trabas": trabas(p, hoy, puntos_d),
        }  # fmt: skip
    demandas = {
        d.numero: d
        for d in await session.scalars(select(Demanda).where(Demanda.caso_id == caso.id))
    }
    unidades = {
        e.id: e.nombre
        for e in await session.scalars(
            select(Entidad).where(
                Entidad.id.in_({d.entidad_responsable_id for d in demandas.values()} - {None})
            )
        )
    }
    puntos = []
    for p in lectura.get("puntos", []):
        d = demandas.get(p["numero"])
        proyectos = [
            {"id": s["proyecto_id"], **vivos[s["proyecto_id"]]}
            | {"papel": s["papel"], "porque": s["porque"]}
            for s in p["proyectos"]
            if s["proyecto_id"] in vivos
        ]
        if d and proyectos:
            nombre = unidades.get(d.entidad_responsable_id)
            puntos.append(
                {
                    "numero": d.numero,
                    "texto": d.texto,
                    "entidad": {"nombre": nombre} if nombre else None,
                    "plazo": d.plazo,
                    # B5-02: an attended point is not overdue; the card reads this, not the date
                    "estado": d.estado,
                    "abierto": d.estado in DEMANDA_ABIERTA_O_INCUMPLIDA,
                    "proyectos": proyectos,
                }
            )
    datos = {
        # a failed reading with nothing good kept is «fallida»; with the last good one, «listo»
        "estado": "fallida" if fallo and not puntos else "listo",
        "jugada": lectura.get("jugada") if puntos else None,
        "puntos": puntos,
        "actualizado_at": _iso(fila.actualizado_at) if fila else None,
    }
    if fila is not None:  # no row: the bare shape, as before
        datos |= {"fallo": fallo, "desactualizada": bool(fallo and puntos)}
        # the case changed and a new reading is on its way: the last one is shown meanwhile
        datos["actualizando"] = not al_dia and not fallo
    return contactos_para(user.rol, datos)


@router.get("/{caso_id}/sugerencia")
async def sugerencia(
    caso_id: uuid.UUID,
    objeto_tipo: Literal["demanda", "compromiso"],
    objeto_id: uuid.UUID,
    session: AsyncSession = Depends(get_session),
    user: Usuario = Depends(require_permission("validar")),
    destinos=Depends(get_destinos_reader),
):
    caso = await session.scalar(filtrar_casos(select(Caso).where(Caso.id == caso_id), user))
    if caso is None:
        raise HTTPException(404, "Caso no encontrado.")
    if objeto_tipo == "demanda":
        objeto = await session.scalar(
            select(Demanda).where(Demanda.id == objeto_id, Demanda.caso_id == caso.id)
        )
        externo = objeto and objeto.plazo
    else:
        objeto = await session.scalar(
            select(Compromiso)
            .join(Acuerdo, Acuerdo.id == Compromiso.acuerdo_id)
            .where(Compromiso.id == objeto_id, Acuerdo.caso_id == caso.id)
        )
        externo = objeto and objeto.fecha_limite
    if objeto is None:
        raise HTTPException(404, "Elemento no encontrado en el caso.")
    unidad = await unidad_sugerida(session, caso, user, destinos)
    fecha, regla = plazo_sugerido(
        riesgo_vigente(caso), externo, hoy_la_paz(), nivel=nivel_agente(caso)
    )
    return {
        "entidad": unidad
        and {"id": str(unidad.id), "nombre": unidad.nombre, "sigla": unidad.sigla},
        "motivo": "recorrido_codice" if unidad else None,
        "plazo_interno": fecha.isoformat(),
        "regla": regla,
        "plazo_externo": _iso(externo),
        "dias": {
            "antes_del_externo": settings.plazo_interno_antes,
            "riesgo_alto": settings.plazo_riesgo_alto,
            "riesgo_medio": settings.plazo_riesgo_medio,
            "riesgo_bajo": settings.plazo_riesgo_bajo,
        },
    }


def _cambios(fila: Auditoria, ver_contactos: bool) -> list[dict]:
    if fila.accion != "actualizar":
        return []
    antes, despues = fila.antes or {}, fila.despues or {}
    return [
        {"campo": k, "antes": None, "despues": None, "redactado": True}
        # the project rules rule 3: contacts are for analysts only; others get the field, no value.
        if k in CONTACT_FIELDS and not ver_contactos
        else {"campo": k, "antes": antes.get(k), "despues": despues.get(k)}
        for k in sorted(antes.keys() | despues.keys())
        if antes.get(k) != despues.get(k)
    ]


@router.get("/{caso_id}/historial")
async def historial(
    caso_id: uuid.UUID,
    limit: int = Query(50, ge=1, le=200),
    offset: int = Query(0, ge=0),
    session: AsyncSession = Depends(get_session),
    user: Usuario = Depends(require_permission("validar")),
):
    if await session.scalar(filtrar_casos(select(Caso.id).where(Caso.id == caso_id), user)) is None:
        raise HTTPException(404, "Caso no encontrado.")
    por_caso = [
        (CasoActor, CasoActor.caso_id), (CasoHdr, CasoHdr.caso_id), (Demanda, Demanda.caso_id),
        (Acuerdo, Acuerdo.caso_id), (Seguimiento, Seguimiento.caso_id),
        (CasoDocumento, CasoDocumento.caso_id), (Evento, Evento.caso_id),
    ]  # fmt: skip
    ver = puede(user.rol, "ver_contactos")
    if ver:  # (project rule) only for `ver_contactos`
        por_caso.append((Contacto, Contacto.caso_id))
    acuerdos = select(Acuerdo.id).where(Acuerdo.caso_id == caso_id)
    demandas = select(Demanda.id).where(Demanda.caso_id == caso_id)
    compromisos = select(Compromiso.id).where(Compromiso.acuerdo_id.in_(acuerdos))
    ids = [select(literal("caso"), literal(str(caso_id)))]
    ids += [
        select(literal(m.__tablename__), cast(m.id, String)).where(c == caso_id)
        for m, c in por_caso
    ]
    ids.append(
        select(literal("compromiso"), cast(Compromiso.id, String)).where(
            Compromiso.acuerdo_id.in_(acuerdos)
        )
    )
    ids.append(
        select(literal("respuesta"), cast(Respuesta.id, String)).where(
            Respuesta.demanda_id.in_(demandas) | Respuesta.compromiso_id.in_(compromisos)
        )
    )  # fmt: skip
    propios = ids[0].union(*ids[1:]).subquery()
    item_ids = (
        select(cast(Demanda.id, String))
        .where(Demanda.caso_id == caso_id)
        .union(select(cast(Compromiso.id, String)).where(Compromiso.acuerdo_id.in_(acuerdos)))
    )
    nueva = func.jsonb_array_elements(Auditoria.despues["nuevas"]).table_valued("value")
    sync = (
        (Auditoria.accion == "sincronizar")
        & (Auditoria.objeto_tipo == "respuesta")
        & exists(
            select(1).select_from(nueva).where(nueva.c.value.op("->>")("item_id").in_(item_ids))
        )
    )

    # JSONB keeps a missing snapshot as JSON null, so test both sides rather than coalesce.
    def en(campo: str, ids):
        return Auditoria.despues[campo].astext.in_(ids) | Auditoria.antes[campo].astext.in_(ids)

    def texto(q):
        sq = q.subquery()
        return select(cast(sq.c.id, String))

    # Deleted children are gone from their tables; their audit snapshot still names the parent.
    borrados = or_(
        *(
            (Auditoria.objeto_tipo == m.__tablename__) & en("caso_id", [str(caso_id)])
            for m, _ in por_caso
        ),
        (Auditoria.objeto_tipo == "compromiso") & en("acuerdo_id", texto(acuerdos)),
        (Auditoria.objeto_tipo == "respuesta")
        & (en("demanda_id", texto(demandas)) | en("compromiso_id", texto(compromisos))),
    )
    filtro = (
        tuple_(Auditoria.objeto_tipo, Auditoria.objeto_id).in_(select(propios)) | sync | borrados
    )
    total = await session.scalar(select(func.count()).select_from(Auditoria).where(filtro))
    filas = await session.execute(
        select(Auditoria, Usuario.nombre)
        .outerjoin(Usuario, Usuario.id == Auditoria.usuario_id)
        .where(filtro)
        .order_by(Auditoria.fecha.desc(), Auditoria.id.desc())
        .limit(limit)
        .offset(offset)
    )
    return {
        "total": total,
        "items": [
            {
                "fecha": _iso(a.fecha),
                "usuario": nombre or "Sistema",
                "accion": a.accion,
                "objeto_tipo": a.objeto_tipo,
                "objeto_id": a.objeto_id,
                "cambios": _cambios(a, ver),
            }
            for a, nombre in filas.all()
        ],
    }


class CasoEdit(BaseModel):
    titulo: str | None = Field(default=None, min_length=1, max_length=300)
    descripcion: str | None = None
    detalle: str | None = None
    sector_id: str | None = None
    fase: str | None = None
    tendencia: str | None = None
    alcance: Alcance | None = None
    municipio_ine: str | None = None
    fecha_inicio: date | None = None

    @model_validator(mode="after")
    def _algo(self):
        if not self.model_fields_set:
            raise ValueError("Indique al menos un campo a modificar.")
        if self.titulo is None and "titulo" in self.model_fields_set:
            raise ValueError("El título no puede quedar vacío.")
        if self.alcance is None and "alcance" in self.model_fields_set:
            raise ValueError("El alcance no puede quedar vacío.")
        return self


class PersonaNueva(BaseModel):
    nombre: Annotated[str, StringConstraints(strip_whitespace=True, min_length=3, max_length=200)]
    cargo: Annotated[str, StringConstraints(strip_whitespace=True, max_length=200)] | None = None
    organizacion_id: uuid.UUID | None = None
    nueva: bool = False  # "it is another person": skip the homonym check (B2-42)


class ActorIn(BaseModel):
    """Exactly one actor kind: an organization, a known person or a new one (rule 3)."""

    rol: RolActor
    organizacion_id: uuid.UUID | None = None
    persona_id: uuid.UUID | None = None
    persona: PersonaNueva | None = None

    @model_validator(mode="after")
    def _uno(self):
        if sum(v is not None for v in (self.organizacion_id, self.persona_id, self.persona)) != 1:
            raise ValueError("Indique una organización o una persona.")
        return self


async def _visible(session: AsyncSession, caso_id: uuid.UUID, user: Usuario) -> Caso:
    caso = await session.scalar(filtrar_casos(select(Caso).where(Caso.id == caso_id), user))
    if caso is None:
        raise HTTPException(404, "Caso no encontrado.")
    return caso


async def _editable(session: AsyncSession, caso_id: uuid.UUID, user: Usuario) -> Caso:
    """A visible case that is not closed: the guard of the writes with no service behind."""
    caso = await _visible(session, caso_id, user)
    _no_cerrado(caso)
    return caso


@router.patch("/{caso_id}")
async def editar(
    caso_id: uuid.UUID,
    body: CasoEdit,
    session: AsyncSession = Depends(get_session),
    user: Usuario = Depends(require_permission("registrar")),
):
    caso = await _visible(session, caso_id, user)
    await editar_caso(session, user, caso, body.model_dump(exclude_unset=True))
    return await ficha(caso_id, session, user)


class PrioridadIn(BaseModel):
    riesgo: float | None = Field(default=None, ge=0, le=1)
    motivo: str | None = Field(default=None, max_length=2000)

    @model_validator(mode="after")
    def _motivo_si_riesgo(self):
        if self.riesgo is not None and len((self.motivo or "").strip()) < 10:
            raise ValueError("El motivo debe tener al menos 10 caracteres.")
        return self


class ConflictoIn(BaseModel):
    titulo: str = Field(min_length=5, max_length=300)
    municipio_ine: str
    fecha_inicio: date
    fase: str
    tendencia: str | None = None
    sector: str | None = None
    descripcion: str | None = None
    organizacion_id: uuid.UUID | None = None
    evento: EventoIn

    @model_validator(mode="after")
    def _no_futura(self):
        if self.fecha_inicio > hoy_la_paz():
            raise ValueError("La fecha de inicio no puede ser futura.")
        return self


@router.post("", status_code=201)
async def registrar_conflicto(
    body: ConflictoIn,
    session: AsyncSession = Depends(get_session),
    user: Usuario = Depends(require_permission("registrar")),
):
    datos = body.model_dump(exclude={"evento"})
    caso = await crear_conflicto(session, user, datos, body.evento)
    await session.commit()
    return {"id": str(caso.id), "codigo": caso.codigo}


@router.patch("/{caso_id}/prioridad")
async def fijar_prioridad(
    caso_id: uuid.UUID,
    body: PrioridadIn,
    session: AsyncSession = Depends(get_session),
    user: Usuario = Depends(require_permission("prioridad_manual")),
):
    """Sets or clears (both None) the manual risk of a case; the audit hook records the change."""
    caso = await _visible(session, caso_id, user)
    await _bloquear(session, caso)
    _no_cerrado(caso)
    caso.riesgo_manual = body.riesgo
    caso.motivo_riesgo_manual = body.motivo.strip() if body.riesgo is not None else None
    puesta = body.riesgo is not None
    caso.riesgo_manual_por = user.id if puesta else None
    caso.riesgo_manual_at = ahora() if puesta else None
    await session.commit()
    return contactos_para(user.rol, await _bloque_riesgo(session, caso, user))  # B2-01


class RiesgoNivelIn(BaseModel):
    nivel: Literal["bajo", "medio", "alto", "critico"]
    motivo: Annotated[str, StringConstraints(strip_whitespace=True, min_length=10, max_length=500)]


@router.patch("/{caso_id}/riesgo-nivel")
async def corregir_riesgo(
    caso_id: uuid.UUID,
    body: RiesgoNivelIn,
    session: AsyncSession = Depends(get_session),
    user: Usuario = Depends(require_permission("validar")),
):
    """Corregir riesgo: the analyst's level replaces the one the system applied."""
    caso = await _visible(session, caso_id, user)
    try:
        await propuestas.corregir_riesgo(session, caso, user, body.nivel, body.motivo)
    except propuestas.RevisionError as e:
        await session.rollback()
        raise HTTPException(e.status_code, e.detail) from None
    await session.commit()
    return await ficha(caso_id, session, user)


@router.post("/{caso_id}/riesgo/confirmar")
async def confirmar_riesgo(
    caso_id: uuid.UUID,
    session: AsyncSession = Depends(get_session),
    user: Usuario = Depends(require_permission("validar")),
):
    """Confirmar riesgo: the agent's level in force becomes a person's (rule 1)."""
    caso = await _visible(session, caso_id, user)
    try:
        await propuestas.confirmar_riesgo(session, caso, user)
    except propuestas.RevisionError as e:
        await session.rollback()
        raise HTTPException(e.status_code, e.detail) from None
    await session.commit()
    return await ficha(caso_id, session, user)


@router.post("/{caso_id}/arbol-causas", status_code=202)
async def generar_arbol_causas(
    caso_id: uuid.UUID,
    session: AsyncSession = Depends(get_session),
    user: Usuario = Depends(require_permission("validar")),
):
    """Generate it again (the case grew): the system applies it on the ficha, no approval."""
    caso = await _editable(session, caso_id, user)
    if await arbol_causas.pendiente(session, caso.id):
        raise HTTPException(409, "El árbol de causas ya se está generando.")
    arbol_tasks.generar.delay(str(caso.id))
    return {"estado": "en_cola"}


class ArbolCorreccionIn(BaseModel):
    propuesta_id: uuid.UUID  # the tree the ficha showed (`arbol_propuesta_id`)
    problema: str | None = None
    causas: list[dict] | None = None


@router.post("/{caso_id}/arbol-causas/corregir")
async def corregir_arbol_causas(
    caso_id: uuid.UUID,
    body: ArbolCorreccionIn,
    session: AsyncSession = Depends(get_session),
    user: Usuario = Depends(require_permission("validar")),
):
    """Corregir (B2-16): the analyst's problem and cause texts replace the system's tree. Besides
    the tree's id, the body is its correction (`problema`, `causas` [{indice, texto?}]), validated
    against the tree's schema by the service."""
    caso = await _editable(session, caso_id, user)
    correccion = body.model_dump(exclude_unset=True, exclude={"propuesta_id"})
    try:
        await propuestas.corregir_arbol(session, caso, user, body.propuesta_id, correccion)
    except propuestas.RevisionError as e:
        await session.rollback()
        raise HTTPException(e.status_code, e.detail) from None
    await session.commit()
    return await ficha(caso_id, session, user)


class Valoracion(BaseModel):
    indice: int = Field(ge=0)
    util: bool


async def _recomendacion(session: AsyncSession, caso_id: uuid.UUID, user: Usuario):
    await _visible(session, caso_id, user)
    return await session.get(RecomendacionCaso, caso_id)


@router.get("/{caso_id}/recomendaciones")
async def recomendaciones(
    caso_id: uuid.UUID,
    session: AsyncSession = Depends(get_session),
    user: Usuario = Depends(require_permission("ver_urgente")),  # the AI forecast: not entidad
):
    rec = await _recomendacion(session, caso_id, user)
    activo = settings.recomendador_activo  # B2-20: off, the ficha does not offer Generar
    if rec is None or rec.contenido is None:
        return {"contenido": None, "activo": activo}
    # the authority's decision is not part of the ficha (B2-14/B2-17, Álvaro 11/11)
    contenido = {k: v for k, v in rec.contenido.items() if k != "decision"}
    return {
        "contenido": contactos_para(user.rol, contenido),
        "version_prompt": rec.version_prompt,
        "actualizado_at": rec.actualizado_at,
        "valoraciones": rec.valoraciones,
        "activo": activo,
    }


@router.post("/{caso_id}/recomendaciones/generar", status_code=202)
async def generar_recomendaciones(
    caso_id: uuid.UUID,
    session: AsyncSession = Depends(get_session),
    user: Usuario = Depends(require_permission("validar")),
):
    await _editable(session, caso_id, user)
    if not settings.recomendador_activo:
        raise HTTPException(409, "Las recomendaciones automáticas están apagadas.")
    if not await gasto_ia.presupuesto_disponible(session):  # B4-29: same refusal as the worker
        raise HTTPException(
            409, "Se alcanzó el tope mensual de gasto de IA; vuelve el mes próximo."
        )
    recomendador_tasks.caso.delay(str(caso_id), str(user.id))  # audited under who asked (B4-28)
    return {"estado": "en_cola"}


@router.post("/{caso_id}/recomendaciones/valorar")
async def valorar_recomendacion(
    caso_id: uuid.UUID,
    body: Valoracion,
    session: AsyncSession = Depends(get_session),
    user: Usuario = Depends(require_permission("validar")),
):
    await _editable(session, caso_id, user)  # the ficha hides the votes of a closed case (B2-08)
    rec = await session.get(RecomendacionCaso, caso_id)
    if rec is None or rec.contenido is None:
        raise HTTPException(404, "Aún no hay recomendaciones para este caso.")
    if body.indice >= len(rec.contenido.get("recomendaciones", [])):
        raise HTTPException(422, "Esa recomendación no existe.")
    nueva = {
        "indice": body.indice,
        "util": body.util,
        "usuario_id": str(user.id),
        "fecha": ahora().isoformat(),
    }
    previas = [
        v
        for v in rec.valoraciones
        if not (v["indice"] == body.indice and v["usuario_id"] == str(user.id))
    ]
    rec.valoraciones = [*previas, nueva]  # a new list: SQLAlchemy does not see in-place JSONB edits
    await session.commit()  # the audit hook records antes/después
    return {"valoraciones": rec.valoraciones}


@router.post("/{caso_id}/seguimientos/{seguimiento_id}/documento", status_code=202)
async def subir_documento_seguimiento(
    caso_id: uuid.UUID,
    seguimiento_id: uuid.UUID,
    archivo: UploadFile = File(),
    session: AsyncSession = Depends(get_session),
    user: Usuario = Depends(require_permission("registrar")),
):
    """The document behind a CÓDICE seguimiento, for the Evaluador to read (spec avances HDR)."""
    await _editable(session, caso_id, user)
    seg = await session.scalar(
        filtrar_casos(select(Seguimiento), user)
        .join(Caso, Caso.id == Seguimiento.caso_id)
        .where(
            Seguimiento.id == seguimiento_id,
            Seguimiento.caso_id == caso_id,
            Seguimiento.origen == Origen.codice,
        )
        .with_for_update(of=Seguimiento)
    )
    if seg is None:
        raise HTTPException(404, "Seguimiento no encontrado.")
    if seg.documento_id is not None:
        leido = await session.scalar(
            select(Propuesta.id).where(
                Propuesta.objeto_tipo == "evaluacion_seguimiento", Propuesta.objeto_id == seg.id
            )
        )
        if leido:
            raise HTTPException(409, "El seguimiento ya tiene un documento.")
        # Stored but never read (the queue failed): this upload re-queues the stored one.
        documento_id = str(seg.documento_id)
        await session.rollback()
        return {
            "documento_id": documento_id,
            "aviso": "Se volvió a poner en lectura el documento guardado.",
            **encolar(evaluador_tasks.evaluar_seguimiento, str(seguimiento_id)),
        }
    try:  # guardar_documento checks the size and the format
        contenido = await archivo.read(settings.documento_max_bytes + 1)
        doc = await guardar_documento(session, contenido, "otro")
    except ValueError as e:
        raise HTTPException(422, str(e)) from None
    await avances_hdr.adjuntar(session, seg, doc, Origen.manual)
    audit_bulk(
        session, "documento",
        {
            "documento_id": str(doc.id), "tipo": "otro", "accion": "carga_manual",
            "caso_id": str(caso_id), "seguimiento_id": str(seg.id),
        },
    )  # fmt: skip
    await session.commit()
    return {
        "documento_id": str(doc.id),
        **encolar(evaluador_tasks.evaluar_seguimiento, str(seguimiento_id)),
    }


@router.post("/{caso_id}/respuestas/{respuesta_id}/documento", status_code=202)
async def subir_documento_respuesta(
    caso_id: uuid.UUID,
    respuesta_id: uuid.UUID,
    archivo: UploadFile = File(),
    session: AsyncSession = Depends(get_session),
    user: Usuario = Depends(require_permission("registrar")),
):
    """The document of a CÓDICE response that came without a scan, for the Evaluador to read."""
    await _editable(session, caso_id, user)
    resp = await session.scalar(
        select(Respuesta)
        .where(
            Respuesta.id == respuesta_id,
            Respuesta.origen == Origen.codice,
            Respuesta.demanda_id.in_(select(Demanda.id).where(Demanda.caso_id == caso_id))
            | Respuesta.compromiso_id.in_(
                select(Compromiso.id).join(Acuerdo).where(Acuerdo.caso_id == caso_id)
            ),
        )
        .with_for_update()
    )
    if resp is None:
        raise HTTPException(404, "Respuesta no encontrada.")
    if resp.documento_id is not None:
        raise HTTPException(409, "La respuesta ya tiene un documento.")
    try:  # guardar_documento checks the size and the format
        contenido = await archivo.read(settings.documento_max_bytes + 1)
        doc = await guardar_documento(session, contenido, "respuesta")
    except ValueError as e:
        raise HTTPException(422, str(e)) from None
    ligadas = await respuestas_svc.adjuntar_documento(session, caso_id, resp, doc)
    audit_bulk(
        session, "documento",
        {
            "documento_id": str(doc.id), "tipo": "respuesta", "accion": "carga_manual",
            "caso_id": str(caso_id), "respuesta_id": str(resp.id),
        },
    )  # fmt: skip
    await session.commit()
    for r in ligadas:
        evaluador_tasks.evaluar_respuesta.delay(str(r.id))
    return {"documento_id": str(doc.id), "respuestas": len(ligadas)}


class CerrarIn(BaseModel):
    motivo: str = Field(min_length=10, max_length=2000)


@router.post("/{caso_id}/cerrar")
async def cerrar(
    caso_id: uuid.UUID,
    body: CerrarIn,
    session: AsyncSession = Depends(get_session),
    user: Usuario = Depends(require_permission("validar")),
):
    caso = await _visible(session, caso_id, user)
    await cerrar_caso(session, user, caso, body.motivo)
    return {"caso_estado": "cerrado"}


@router.post("/{caso_id}/actores", status_code=201)
async def agregar_actor(
    caso_id: uuid.UUID,
    body: ActorIn,
    session: AsyncSession = Depends(get_session),
    user: Usuario = Depends(require_permission("registrar")),
):
    caso = await _editable(session, caso_id, user)
    org_id = body.organizacion_id or (body.persona and body.persona.organizacion_id)
    if org_id and await session.get(Organizacion, org_id) is None:
        raise HTTPException(404, "Organización no encontrada.")
    if body.organizacion_id:
        fila, duplicado = {"organizacion_id": body.organizacion_id}, "La organización"
    else:
        # a known person only when this user can see it (rule 8): a leaked id is not enough
        if body.persona_id and not await session.scalar(
            select(persona_visible(body.persona_id, user))
        ):
            raise HTTPException(404, "Persona no encontrada.")
        persona_id = body.persona_id
        if persona_id is None:  # manual: homonyms visible to the user are offered, else created
            nueva = body.persona
            k = clave_nombre(nueva.nombre)
            if not nueva.nueva:
                homonimas = (
                    await session.execute(
                        select(Persona, Organizacion.nombre_normalizado)
                        .outerjoin(Organizacion, Organizacion.id == Persona.organizacion_id)
                        .where(
                            (Persona.nombre_normalizado == k) | Persona.alias.any(k),
                            persona_visible(Persona.id, user),
                        )
                        .order_by(Persona.created_at, Persona.id)
                        .limit(10)  # oldest first: enough to pick her out
                    )
                ).all()
                if homonimas:
                    return JSONResponse(
                        status_code=409,
                        content={
                            "detail": "Ya hay personas registradas con ese nombre.",
                            "candidatas": [
                                {
                                    "id": str(p.id), "nombre": p.nombre, "cargo": p.cargo,
                                    "representa": p.organizacion_id
                                    and {"id": str(p.organizacion_id), "nombre": org},
                                }
                                for p, org in homonimas
                            ],
                        },
                    )  # fmt: skip
            # never reuse a person of another institution: a new row, even with the same name
            persona = Persona(
                nombre=nueva.nombre, nombre_normalizado=k, alias=[], cargo=nueva.cargo or None,
                organizacion_id=org_id, origen=Origen.manual,
            )  # fmt: skip
            session.add(persona)
            await session.flush()
            persona_id = persona.id
        fila, duplicado = {"persona_id": persona_id}, "La persona"
    actor = CasoActor(caso_id=caso.id, rol=body.rol, **fila)
    session.add(actor)
    try:
        await session.commit()
    except IntegrityError:  # uq_caso_actor / uq_caso_actor_persona
        raise HTTPException(409, f"{duplicado} ya es actor del caso con ese rol.") from None
    if body.persona:
        return {"id": str(actor.id), "persona_existente": False}
    return {"id": str(actor.id)}


@router.delete("/{caso_id}/actores/{actor_id}", status_code=204)
async def quitar_actor(
    caso_id: uuid.UUID,
    actor_id: uuid.UUID,
    session: AsyncSession = Depends(get_session),
    user: Usuario = Depends(require_permission("registrar")),
):
    caso = await _editable(session, caso_id, user)
    actor = await session.scalar(
        select(CasoActor).where(CasoActor.id == actor_id, CasoActor.caso_id == caso.id)
    )
    if actor is None:
        raise HTTPException(404, "Actor no encontrado en el caso.")
    await session.delete(actor)
    await session.commit()
    return Response(status_code=204)
