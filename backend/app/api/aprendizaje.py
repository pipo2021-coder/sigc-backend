"""Learning screens: measured precision, auto-approval switches, sampled review, detector filter."""

import uuid
from datetime import UTC, datetime
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import exists, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.agents.llm import quitar_contactos
from app.api.deps import require_permission
from app.api.medios import del_ministerio
from app.api.propuestas import en_alcance, filtro_bandeja
from app.core.config import settings
from app.core.dates import LA_PAZ, hoy_la_paz
from app.core.db import get_session
from app.core.permissions import puede
from app.models import (
    AprobacionAutomatica,
    Cargo,
    Caso,
    Etiqueta,
    Fase,
    MuestraRevision,
    Municipio,
    Propuesta,
    Sector,
    Usuario,
)
from app.models.propuesta import EstadoPropuesta
from app.schemas.aprendizaje import AutomaticaIn, MuestraIn
from app.services import (
    aprobacion_automatica,
    carga_codice,
    carga_simat,
    etiquetas,
    filtro_detector,
    gasto_ia,
)
from app.services.ejemplos import _de_la_institucion, _entrada
from app.services.etiquetas_codice import caso_id_de
from app.services.precision import (
    SOLO_VIVAS,
    TENDENCIA_DIAS,
    UMBRAL,
    Medida,
    precision_por_tipo,
)
from app.services.propuestas import REVISABLES, RevisionError, de_la_institucion

_ORIGEN = {"manual": "cargado a mano"}  # anything else came in through the SIMAT load
_PRIORIDADES = {
    "fallo_aplicar": "No se pudo aplicar",
    "confianza_baja": "Confianza baja",
    "revision": "Marcada para revisar",
}
_NIVELES = {"bajo": "Bajo", "medio": "Medio", "alto": "Alto", "critico": "Crítico"}

_SIN_INTERRUPTOR = (*aprobacion_automatica.COMO_PARTE, *aprobacion_automatica.SOLO_PERSONA)

router = APIRouter(prefix="/aprendizaje", tags=["aprendizaje"])
admin_o_analista = require_permission("validar")
solo_admin = require_permission("administrar")
revisa_muestra = require_permission("revisar_muestra")


def _no_encontrada(e: RevisionError) -> HTTPException:
    return HTTPException(e.status_code, e.detail)


def _tramo(n: int, aciertos: int) -> dict:
    return {"n": n, "aciertos": aciertos, "precision": aciertos / n if n else None}


async def _muestra(
    session: AsyncSession, m: Medida, fila: AprobacionAutomatica | None, pendientes: int
) -> dict:
    """B5-64: the reviewed sample that switches the type off, the window the rule itself reads."""
    aciertos = await aprobacion_automatica.ventana_muestra(session, m.agente, m.objeto_tipo, fila)
    return {
        **_tramo(len(aciertos), sum(aciertos)),
        "minimo": aprobacion_automatica.MINIMO_MUESTRA,
        "ventana": aprobacion_automatica.VENTANA,
        "umbral": UMBRAL,
        "pendientes": pendientes,
    }


def _medida(m: Medida, fila: AprobacionAutomatica | None) -> dict:
    vivas = (m.n, m.aciertos)
    if (m.agente, m.objeto_tipo) not in SOLO_VIVAS:  # there the historical ones are inside n
        vivas = (m.n - m.n_historico, m.aciertos - m.aciertos_historico)
    return {
        "agente": m.agente,
        "objeto_tipo": m.objeto_tipo,
        "vivas": _tramo(*vivas),
        "historicas": _tramo(m.n_historico, m.aciertos_historico),
        "n": m.n,
        "aciertos": m.aciertos,
        "precision": m.precision,
        "elegible": m.elegible,
        "motivo_no_elegible": m.motivo_no_elegible,
        "fuentes": m.por_fuente,
        "tendencia": {
            "dias": TENDENCIA_DIAS,
            "reciente": _tramo(*m.reciente),
            "anterior": _tramo(*m.anterior),
        },
        # never applied alone (normalizer rows go with their case; the filter is the admin's)
        "siempre_persona": m.objeto_tipo in _SIN_INTERRUPTOR,
        "activa": fila is None or fila.activa,
        "apagada_motivo": fila.apagada_motivo if fila else None,
    }


@router.get("/gasto-ia")
async def gasto_del_mes(
    session: AsyncSession = Depends(get_session),
    _: Usuario = Depends(solo_admin),
    __: Usuario = Depends(del_ministerio),  # the ministry's budget pays it (as Medios, B3-51)
):
    gasto = await gasto_ia.del_mes(session)
    tope = settings.ia_presupuesto_mensual_usd
    return {
        "mes": f"{hoy_la_paz():%Y-%m}",
        "gasto_usd": gasto,
        "presupuesto_usd": tope,
        "porcentaje": gasto_ia.porcentaje(gasto),  # None with no budget (B5-63)
        # at the cap only these stop; the rest keep calling the model (no central cut)
        "se_detienen": list(gasto_ia.SE_DETIENEN.values()),
        "siguen": list(gasto_ia.SIGUEN.values()),
    }


@router.get("/precision")
async def precision(
    session: AsyncSession = Depends(get_session), user: Usuario = Depends(admin_o_analista)
):
    filas = {
        (f.agente, f.objeto_tipo): f for f in await session.scalars(select(AprobacionAutomatica))
    }
    # B5-62: figures for every institution; the switch only for the SIMAT owner's administrator
    puede_cambiar = (
        puede(user.rol, "administrar")
        and user.institucion_id is not None
        and user.institucion_id == await carga_simat.institucion_simat(session)
    )
    medidas = {(m.agente, m.objeto_tipo): m for m in await precision_por_tipo(session)}
    # B5-61: one row per type the system applies, labelled or not
    for agente, tipo in await session.execute(
        select(Propuesta.agente, Propuesta.objeto_tipo)
        .where(Propuesta.objeto_tipo.not_in(_SIN_INTERRUPTOR))
        .distinct()
    ):
        medidas.setdefault((agente, tipo), Medida(agente, tipo))
    # B5-68: what waits for a person, as this reader's own Validación inbox will list it (rule 8)
    esperan = {
        (agente, tipo): n
        for agente, tipo, n in await session.execute(
            select(Propuesta.agente, Propuesta.objeto_tipo, func.count())
            .where(Propuesta.estado.in_(REVISABLES), *await filtro_bandeja(session, user))
            .group_by(Propuesta.agente, Propuesta.objeto_tipo)
        )
    }
    pendientes = {
        (agente, tipo): n
        for agente, tipo, n in await session.execute(
            select(Propuesta.agente, Propuesta.objeto_tipo, func.count())
            .join(MuestraRevision, MuestraRevision.propuesta_id == Propuesta.id)
            # what /muestra lists for this reader: the count links there (rule 8)
            .where(~MuestraRevision.revisada, *await filtro_bandeja(session, user, por_id=True))
            .group_by(Propuesta.agente, Propuesta.objeto_tipo)
        )
    }
    nombres = aprobacion_automatica.NOMBRES
    return [
        {
            **_medida(m, filas.get(k)),
            "muestra": await _muestra(session, m, filas.get(k), pendientes.get(k, 0)),
            "esperan": esperan.get(k, 0),
            "puede_cambiar": puede_cambiar and m.objeto_tipo not in _SIN_INTERRUPTOR,
        }
        for k, m in sorted(medidas.items(), key=lambda x: (nombres.get(x[0][1], x[0][1]), x[0]))
    ]


@router.get("/precision/{agente}/{objeto_tipo}/errores")
async def errores(
    agente: str,
    objeto_tipo: str,
    session: AsyncSession = Depends(get_session),
    user: Usuario = Depends(solo_admin),
):
    # Scoped first (own institution, live only), then the newest five.
    propias = _de_la_institucion(objeto_tipo, user.institucion_id)  # in SQL where the type allows
    candidatas = await session.execute(
        select(Propuesta, Etiqueta)
        .join(Etiqueta, Etiqueta.propuesta_id == Propuesta.id)
        .where(
            Propuesta.agente == agente,
            Propuesta.objeto_tipo == objeto_tipo,
            ~Propuesta.historica,
            ~Etiqueta.correcta,
            *([propias] if propias is not None and user.institucion_id else []),
        )
        .order_by(Propuesta.created_at.desc())
        # shortcut: the newest 200 errors are checked one by one for the other types (B5-69);
        # give those types a SQL owner filter if an institution ever has older ones only
        .limit(200)
    )
    ve_contactos = puede(user.rol, "ver_contactos")
    mask = (lambda t: t) if ve_contactos else (lambda t: quitar_contactos(t) if t else t)
    out = []
    for p, etiqueta in candidatas.all():
        if len(out) == 5:
            break
        if not await de_la_institucion(session, p, user):
            continue
        entrada, _ = await _entrada(session, p)  # rebuilt from the object as it is today
        caso_id = await _caso_de(session, p)
        propuso = await _resumen_muestra(session, p)
        out.append({
            "propuesta_id": str(p.id),
            "objeto_id": str(p.objeto_id),
            "entrada": mask(entrada),
            "justificacion": mask(p.justificacion),
            # B5-69: what was proposed, who said it was wrong and why, and the case to open
            "propuso": mask(propuso) if propuso and propuso != p.justificacion else None,
            "motivo": mask(p.motivo),
            "fuente": etiqueta.fuente.value,
            "fecha": etiqueta.created_at.astimezone(LA_PAZ).date().isoformat(),
            "caso_id": str(caso_id) if caso_id else None,
            "caso_codigo": caso_id
            and await session.scalar(select(Caso.codigo).where(Caso.id == caso_id)),
        })  # fmt: skip
    return out


@router.post("/automatica/{agente}/{objeto_tipo}")
async def automatica(
    agente: str,
    objeto_tipo: str,
    data: AutomaticaIn,
    session: AsyncSession = Depends(get_session),
    admin: Usuario = Depends(solo_admin),
    _: Usuario = Depends(del_ministerio),  # B5-62: the switch is the SIMAT owner's (rule 8)
):
    if not await session.scalar(
        select(exists().where(Propuesta.agente == agente, Propuesta.objeto_tipo == objeto_tipo))
    ):
        raise HTTPException(404, "Tipo desconocido")
    try:
        if data.activa:
            await aprobacion_automatica.encender(session, agente, objeto_tipo, admin)
        else:
            await aprobacion_automatica.apagar(
                session, agente, objeto_tipo, "Apagada por el administrador", admin
            )
    except RevisionError as e:
        raise _no_encontrada(e) from None
    await session.commit()
    fila = await session.get(AprobacionAutomatica, (agente, objeto_tipo))
    return {
        "agente": agente,
        "objeto_tipo": objeto_tipo,
        "activa": fila is None or fila.activa,
        "apagada_motivo": fila.apagada_motivo if fila else None,
    }


def _cuantos(n: int, uno: str, varios: str) -> str:
    return f"{n} {uno if n == 1 else varios}"


async def _resumen_muestra(session: AsyncSession, p: Propuesta) -> str:
    """What the system applied, in plain Spanish: the analyst judges it from this line."""
    c = p.contenido or {}
    if p.objeto_tipo == "riesgo_caso":
        nivel = (c.get("calculo") or {}).get("nivel")
        return f"Nivel: {_NIVELES.get(nivel, 'sin nivel')}"  # never the numeric score
    if p.objeto_tipo == "competencia_demanda":
        if c.get("fuera_de_competencia"):
            return "Fuera de competencia"
        cargo = c.get("cargo_id") and await session.get(Cargo, uuid.UUID(str(c["cargo_id"])))
        return cargo.nombre if cargo else "Sin área asignada"
    if p.objeto_tipo == "clasificacion_caso_existente":
        x = c.get("clasificacion") or {}
        partes = []
        for etiqueta, modelo, clave in (
            ("Sector", Sector, x.get("sector")),
            ("Fase", Fase, x.get("fase")),
            ("Municipio", Municipio, c.get("municipio_ine")),
        ):
            fila = clave and await session.get(modelo, clave)
            if fila:
                partes.append(f"{etiqueta}: {fila.nombre}")
        partes.append(_cuantos(len(x.get("demandas") or []), "demanda nueva", "demandas nuevas"))
        orgs = len(x.get("organizaciones") or [])
        partes.append(_cuantos(orgs, "organización", "organizaciones"))
        return " · ".join(partes)
    return p.justificacion or ""


async def _caso_de(session: AsyncSession, p: Propuesta) -> uuid.UUID | None:
    caso_id = await caso_id_de(session, p)
    if caso_id is None and p.objeto_tipo == "caso_codice" and p.estado == EstadoPropuesta.aprobada:
        caso_id = await carga_codice.caso_creado(session, p)  # an applied detection (B1-11)
    return caso_id


@router.get("/muestra")
async def muestra(
    session: AsyncSession = Depends(get_session), analista: Usuario = Depends(revisa_muestra)
):
    filas = await session.scalars(
        select(Propuesta)
        .join(MuestraRevision, MuestraRevision.propuesta_id == Propuesta.id)
        # What revisar_muestra accepts (en_alcance): rule 8, roles, live versions (B1-04).
        .where(~MuestraRevision.revisada, *await filtro_bandeja(session, analista, por_id=True))
        .order_by(Propuesta.created_at)
    )
    propias = list(filas)
    propias.sort(key=lambda p: aprobacion_automatica.prioridad(p) is None)  # stable: then oldest
    casos, caso_ids = {}, {}
    for p in propias:
        caso_id = await _caso_de(session, p)
        caso_ids[p.id] = caso_id
        if caso_id:
            casos[p.id] = (
                await session.execute(select(Caso.codigo, Caso.titulo).where(Caso.id == caso_id))
            ).first()
    return [
        {
            "caso_id": str(caso_ids[p.id]) if caso_ids[p.id] else None,
            "aplicada": p.estado == EstadoPropuesta.aprobada and p.aprobada_por_sistema,
            "estado": p.estado.value,  # rejected elsewhere: the screen still offers Sí/No
            "prioridad": _PRIORIDADES.get(aprobacion_automatica.prioridad(p) or ""),
            "caso_codigo": casos[p.id][0] if casos.get(p.id) else None,
            "caso_titulo": casos[p.id][1] if casos.get(p.id) else None,
            "propuesta_id": str(p.id),
            "agente": p.agente,
            "objeto_tipo": p.objeto_tipo,
            "objeto_id": str(p.objeto_id),
            "contenido": p.contenido,
            "resumen": await _resumen_muestra(session, p),
            "confianza": p.confianza,
            "justificacion": p.justificacion,
            "aprobada_at": p.revisado_at,
        }
        for p in propias
    ]


@router.post("/muestra/{propuesta_id}")
async def revisar_muestra(
    propuesta_id: uuid.UUID,
    data: MuestraIn,
    session: AsyncSession = Depends(get_session),
    analista: Usuario = Depends(revisa_muestra),
):
    p = await session.get(Propuesta, propuesta_id)
    if p is None or not await en_alcance(session, p, analista):
        raise HTTPException(404, "La propuesta no está en la muestra.")
    caso_id = await _caso_de(session, p)  # before the commit expires `p`
    try:
        r = await aprobacion_automatica.revisar_muestra(
            session, propuesta_id, data.acierto, analista, data.motivo
        )
    except RevisionError as e:
        raise _no_encontrada(e) from None
    await session.commit()
    return {
        "propuesta_id": str(propuesta_id),
        **r,
        "caso_id": str(caso_id) if caso_id else None,
    }


@router.get("/detector")
async def detector(
    session: AsyncSession = Depends(get_session), admin: Usuario = Depends(solo_admin)
):
    # The detector works on the ministry's cases (rule 8): any other institution sees nothing.
    if admin.institucion_id is None or admin.institucion_id != await carga_simat.institucion_simat(
        session
    ):
        raise HTTPException(404, "No encontrado.")
    palabras = await filtro_detector.palabras_activas(session)
    perdidos = await etiquetas.falsos_negativos(session, admin.institucion_id, palabras)
    filas = (
        await session.execute(
            select(Caso.id, Caso.created_at, Caso.origen).where(
                Caso.id.in_([f["caso_id"] for f in perdidos])
            )
        )
    ).all()
    fechas = {i: c for i, c, _ in filas}
    origenes = {i: o for i, _, o in filas}
    perdidos.sort(
        key=lambda f: fechas.get(f["caso_id"]) or datetime.min.replace(tzinfo=UTC), reverse=True
    )
    return {
        "falsos_negativos": {
            "total": len(perdidos),
            "ultimos": [
                {
                    "caso_id": str(f["caso_id"]),
                    "nur": f["nur"],
                    "referencia": f["referencia"],
                    "origen": _ORIGEN.get(origenes.get(f["caso_id"]), "llegó por el SIMAT"),
                    "fecha": fechas[f["caso_id"]].astimezone(LA_PAZ).date().isoformat()
                    if fechas.get(f["caso_id"])
                    else None,
                }
                for f in perdidos[:20]
            ],
        },
        "palabras_activas": palabras,
        **await _palabras(session),
        "sugerencias": [
            {"raiz": raiz, "perdidos": n} for raiz, n in await filtro_detector.sugerir(session)
        ],
        # B5-59: the suggestion waits in Validación for this administrator
        "propuesta_pendiente": await session.scalar(
            select(Propuesta.id).where(
                Propuesta.objeto_tipo == filtro_detector.TIPO,
                Propuesta.estado.in_(
                    (EstadoPropuesta.pendiente, EstadoPropuesta.requiere_revision)
                ),
            )
        ),
    }


async def _palabras(session: AsyncSession) -> dict:
    return {
        "palabras": await filtro_detector.detalle(session),
        "descartadas": await filtro_detector.descartadas(session),
    }


@router.post("/detector/palabras/{palabra}/{accion}")
async def palabra_del_detector(
    palabra: str,
    accion: Literal["descartar", "permitir"],
    session: AsyncSession = Depends(get_session),
    admin: Usuario = Depends(solo_admin),
    _: Usuario = Depends(del_ministerio),
):
    """B5-59: the administrator takes a word out of the filter, or lets it be suggested again."""
    try:
        await getattr(filtro_detector, accion)(session, palabra, admin)
    except carga_simat.CargaError as e:
        raise HTTPException(e.status, str(e)) from None
    await session.commit()
    return await _palabras(session)
