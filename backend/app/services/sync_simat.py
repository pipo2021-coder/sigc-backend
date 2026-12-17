"""Queues validated cases in `sync_simat`. Never sends anything: `simat_envio` does."""

import hashlib
import json
import logging
import uuid
from datetime import datetime, time, timedelta

from sqlalchemy import func, or_, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.agents.llm import quitar_contactos
from app.core.config import settings
from app.core.dates import LA_PAZ, ahora
from app.core.db import engine
from app.models import (
    Acuerdo,
    Auditoria,
    Caso,
    CasoActor,
    Compromiso,
    Demanda,
    Entidad,
    FuenteSeguimiento,
    MedidaPresion,
    Municipio,
    Organizacion,
    Persona,
    Propuesta,
    Respuesta,
    Seguimiento,
    SyncSimat,
    Usuario,
)
from app.models.base import Origen
from app.models.caso import RolActor
from app.models.propuesta import EstadoPropuesta
from app.models.staging import StagingCodiceDocumento
from app.models.sync import EstadoSync
from app.services.aprobacion_automatica import SISTEMA_EMAIL, validado_por
from app.services.asignacion import feriados, sumar_dias_habiles
from app.services.carga_simat import institucion_simat
from app.services.reversion import CONFIRMAR, MARCA

LOTE = 200
LOCK_KEY = 4_200_122  # advisory lock: one run at a time (Beat + manual `make encolar-simat`)
PREFIJO_PRESENTADO = "Presentado por: "
# SIMAT `identidad` id -> sigla of the viceministry in the SIGC entity tree.
IDENTIDAD_SIMAT = {1: "VCLIDUC", 2: "VSHASBYR", 3: "VPISA", 4: "VDAYA", 5: "VMACCDFB"}
log = logging.getLogger("sigc.sync_simat")


def _iso(valor):
    return valor.isoformat() if valor else None


def foto_caso(caso: Caso, demandas: list, acuerdos: list, extra: dict | None = None) -> dict:
    """Neutral snapshot of a case (no persons, no contacts: rule 3) with its `hash`.

    demandas: [(Demanda, unidad)]; acuerdos: [(Acuerdo, [(Compromiso, unidad, demanda_numero)])].
    extra: what `_foto` loads around them (actors, hdr, follow-ups, replies, ...).
    """
    extra = extra or {}
    respuestas = extra.get("respuestas", {})
    foto = {
        "codigo": caso.codigo,
        "titulo": caso.titulo,
        "tipo_origen": caso.tipo_origen.value,
        "estado": caso.estado,
        "fase": caso.fase,
        "tendencia": caso.tendencia,
        "sector": caso.sector_id,
        "municipio_ine": caso.municipio_ine,
        "municipio": extra.get("municipio"),
        "alcance": caso.alcance.value,
        "fecha_inicio": _iso(caso.fecha_inicio),
        "simat_id": caso.simat_id,
        "actores": {
            "demandantes": extra.get("demandantes", []),
            "demandado": extra.get("demandado", settings.simat_institucion_texto),
        },
        "presentado_por": _presentado_por(caso.descripcion),
        "hdr": extra.get("hdr"),
        "viceministerio": extra.get("viceministerio"),
        "seguimientos": extra.get("seguimientos", []),
        "demandas": [
            {
                "id": str(d.id),
                "numero": d.numero,
                "texto": d.texto,
                "estado": d.estado.value,
                "plazo": _iso(d.plazo),
                "unidad": unidad,
                "simat_punto_id": d.simat_punto_id,
                "origen": d.origen.value,
                "respuestas": respuestas.get(d.id, []),
            }
            for d, unidad in demandas
        ],
        "acuerdos": [
            {
                "id": str(a.id),
                "origen": a.origen.value,
                "fecha_firma": _iso(a.fecha_firma),
                "es_cumplimiento": a.es_cumplimiento,
                "compromisos": [
                    {
                        "id": str(c.id),
                        "origen": c.origen.value,
                        "texto": c.texto,
                        "estado": c.estado.value,
                        "fecha_limite": _iso(c.fecha_limite),
                        "unidad": unidad,
                        "demanda_numero": numero,
                        "respuestas": respuestas.get(c.id, []),
                    }
                    for c, unidad, numero in compromisos
                ],
            }
            for a, compromisos in acuerdos
        ],
    }
    # simat_id is written back after sending; it must not count as a change.
    sin_id = {k: v for k, v in foto.items() if k != "simat_id"}
    crudo = json.dumps(sin_id, sort_keys=True, ensure_ascii=False)
    return {**foto, "hash": hashlib.sha256(crudo.encode()).hexdigest()}


def _limpio(texto: str | None) -> str | None:
    return quitar_contactos(texto) if texto else texto


def _presentado_por(descripcion: str | None) -> str | None:
    primera = (descripcion or "").split("\n", 1)[0].strip()
    if not primera.startswith(PREFIJO_PRESENTADO):
        return None
    return _limpio(primera[len(PREFIJO_PRESENTADO) :].strip()) or None


_ANCESTROS = text(
    """
    WITH RECURSIVE a AS (
        SELECT id, nombre, sigla, padre_id, 0 AS n FROM entidad WHERE id = :id
        UNION ALL
        SELECT e.id, e.nombre, e.sigla, e.padre_id, a.n + 1
        FROM entidad e JOIN a ON e.id = a.padre_id WHERE a.n < 20
    )
    SELECT nombre, sigla FROM a ORDER BY n
    """
)


async def _contexto(session: AsyncSession, caso: Caso, demandas: list, acuerdos: list) -> dict:
    """The case's surroundings for the snapshot, in a fixed number of queries."""
    extra: dict = {}
    # Responsible unit of the first assigned demand -> viceministry and "demandado".
    primera = next(
        (d.entidad_responsable_id for d, _ in demandas if d.entidad_responsable_id), None
    )
    extra["demandado"] = settings.simat_institucion_texto
    if primera:
        cadena = (await session.execute(_ANCESTROS, {"id": primera})).all()
        vice = next(
            (f for f in cadena if (f.sigla or "").upper() in IDENTIDAD_SIMAT.values()), None
        )
        if vice:
            extra["viceministerio"] = vice.sigla
        propia = vice or (cadena[0] if cadena else None)
        if propia:
            extra["demandado"] = propia.sigla or propia.nombre
    nombre_actor = func.coalesce(Organizacion.nombre_normalizado, Persona.nombre)
    extra["demandantes"] = list(
        await session.scalars(
            select(nombre_actor)
            .select_from(CasoActor)
            .outerjoin(Organizacion, Organizacion.id == CasoActor.organizacion_id)
            .outerjoin(Persona, Persona.id == CasoActor.persona_id)  # a person can be the actor
            .where(CasoActor.caso_id == caso.id, CasoActor.rol == RolActor.demandante)
            .order_by(nombre_actor)
        )
    )
    if caso.municipio_ine:
        m = (
            await session.execute(
                select(Municipio.nombre, Municipio.departamento).where(
                    Municipio.codigo_ine == caso.municipio_ine
                )
            )
        ).first()
        extra["municipio"] = {"nombre": m.nombre, "departamento": m.departamento} if m else None
    if caso.codice_expediente and ":" in caso.codice_expediente:
        fuente, nur = caso.codice_expediente.split(":", 1)
        fecha = await session.scalar(
            select(StagingCodiceDocumento.payload["fecha_creacion"].astext)
            .where(
                StagingCodiceDocumento.archivo == fuente,
                StagingCodiceDocumento.payload["nur"].astext == nur,
            )
            .limit(1)
        )
        extra["hdr"] = {"nur": nur, "fecha": fecha[:10] if fecha else None}
    extra["seguimientos"] = [
        {
            "id": str(s.id),
            "fecha": _iso(s.fecha),
            "fase": s.fase,
            "tendencia": s.tendencia,
            "situacion": _limpio(s.situacion),
            "fuente": _limpio(s.fuente),
            "fuente_tipo": fuente_tipo,
            "medida_presion": medida,
            "origen": s.origen.value,
        }
        for s, fuente_tipo, medida in await session.execute(
            select(Seguimiento, FuenteSeguimiento.nombre, MedidaPresion.nombre)
            .outerjoin(FuenteSeguimiento, FuenteSeguimiento.codigo == Seguimiento.fuente_tipo)
            .outerjoin(MedidaPresion, MedidaPresion.codigo == Seguimiento.medida_presion_id)
            # CÓDICE route advances are internal follow-up: they never travel to the SIMAT
            .where(Seguimiento.caso_id == caso.id, Seguimiento.codice_fuente.is_(None))
            .order_by(Seguimiento.fecha, Seguimiento.created_at, Seguimiento.id)
        )
    ]
    items = [d.id for d, _ in demandas] + [c.id for _, cs in acuerdos for c, _, _ in cs]
    respuestas: dict = {}
    if items:
        filas = await session.execute(
            select(Respuesta, Entidad.nombre)
            .outerjoin(Entidad, Entidad.id == Respuesta.entidad_id)
            .where(or_(Respuesta.demanda_id.in_(items), Respuesta.compromiso_id.in_(items)))
            .order_by(Respuesta.fecha, Respuesta.created_at, Respuesta.id)
        )
        for r, entidad in filas:
            respuestas.setdefault(r.demanda_id or r.compromiso_id, []).append(
                {
                    "id": str(r.id),
                    "fecha": _iso(r.fecha),
                    "entidad": entidad,
                    "texto": _limpio(
                        r.cite
                    ),  # the only text a reply carries; the content is the document
                    "origen": r.origen.value,
                }
            )
    extra["respuestas"] = respuestas
    return extra


async def _foto(session: AsyncSession, caso: Caso) -> dict:
    filas = await session.execute(
        select(Demanda, Entidad.nombre)
        .outerjoin(Entidad, Entidad.id == Demanda.entidad_responsable_id)
        .where(Demanda.caso_id == caso.id)
        .order_by(Demanda.numero, Demanda.id)
    )
    demandas = [(d, n) for d, n in filas]
    numeros = {d.id: d.numero for d, _ in demandas}
    filas = await session.execute(
        select(Acuerdo, Compromiso, Entidad.nombre)
        .outerjoin(Compromiso, Compromiso.acuerdo_id == Acuerdo.id)
        .outerjoin(Entidad, Entidad.id == Compromiso.entidad_responsable_id)
        .where(Acuerdo.caso_id == caso.id)
        .order_by(Acuerdo.created_at, Acuerdo.id, Compromiso.created_at, Compromiso.id)
    )
    por_acuerdo: dict = {}
    for a, c, n in filas:
        lista = por_acuerdo.setdefault(a, [])
        if c is not None:
            lista.append((c, n, numeros.get(c.demanda_id)))
    acuerdos = list(por_acuerdo.items())
    return foto_caso(caso, demandas, acuerdos, await _contexto(session, caso, demandas, acuerdos))


async def rebase(session: AsyncSession) -> int:
    """New baseline for migrated cases after the snapshot's shape changed: one `base` row for
    each whose last row is a `base` (or that has none) with a different hash. Cases with a
    pending, sent or failed last row are left to `encolar`. Never queues anything to send."""
    async with engine.connect() as lock:
        if not await lock.scalar(text("SELECT pg_try_advisory_lock(:k)"), {"k": LOCK_KEY}):
            log.info("sync_simat: otra corrida en curso, se omite")
            return 0
        await lock.commit()
        try:
            return await _rebase(session)
        finally:
            await lock.scalar(text("SELECT pg_advisory_unlock(:k)"), {"k": LOCK_KEY})


async def _rebase(session: AsyncSession) -> int:
    duena = await institucion_simat(session)
    if duena is None:
        return 0
    escritas = 0
    ids = list(
        await session.scalars(
            select(Caso.id).where(
                Caso.institucion_propietaria_id == duena, Caso.origen == Origen.simat
            )
        )
    )
    for i in range(0, len(ids), LOTE):
        for caso in await session.scalars(select(Caso).where(Caso.id.in_(ids[i : i + LOTE]))):
            ultima = await session.scalar(
                select(SyncSimat)
                .where(SyncSimat.objeto_tipo == "caso", SyncSimat.objeto_id == caso.id)
                .order_by(SyncSimat.created_at.desc(), SyncSimat.id)
                .limit(1)
            )
            if ultima and ultima.estado != EstadoSync.base:
                continue
            foto = await _foto(session, caso)
            if ultima and ultima.payload.get("hash") == foto["hash"]:
                continue
            session.add(
                SyncSimat(
                    objeto_tipo="caso", objeto_id=caso.id, operacion="base", payload=foto,
                    estado=EstadoSync.base,
                )
            )  # fmt: skip
            escritas += 1
    await session.commit()
    return escritas


def corte_envio() -> datetime | None:
    """B5-20: the first moment of SIMAT_ENVIO_DESDE; cases created in the SIGC before it never
    reach the SIMAT (demo and test data)."""
    d = settings.simat_envio_desde
    return datetime.combine(d, time.min, tzinfo=LA_PAZ) if d else None


def envio_listo() -> dict | None:
    """Why nothing is queued or sent, or None when sending is on with its cut-off (B5-20)."""
    if not settings.simat_envio_activo:
        return {"apagado": 1}
    if settings.simat_envio_desde is None:
        log.error("sync_simat: SIMAT_ENVIO_ACTIVO sin SIMAT_ENVIO_DESDE; no se encola ni se envía")
        return {"sin_corte": 1}
    return None


async def encolar(session: AsyncSession) -> dict:
    """Queue ministry cases that changed since their last queued snapshot (ruling 8 and 9)."""
    if motivo := envio_listo():  # off queues nothing: no backlog for the day it is switched on
        return motivo
    # Session-level locks belong to one connection, so it gets its own, held for the whole run.
    async with engine.connect() as lock:
        if not await lock.scalar(text("SELECT pg_try_advisory_lock(:k)"), {"k": LOCK_KEY}):
            log.info("sync_simat: otra corrida en curso, se omite")
            return {"omitido": 1}
        await lock.commit()  # do not sit idle in a transaction for the whole run
        try:
            return await _encolar(session)
        finally:
            await lock.scalar(text("SELECT pg_advisory_unlock(:k)"), {"k": LOCK_KEY})


async def _en_espera(session: AsyncSession, caso: Caso, sistema) -> bool:
    """Spec B.6: a case the system opened waits a business day (time for its review sample)
    unless an analyst confirmed it."""
    if sistema is None or caso.origen == Origen.simat:
        return False
    hecho = select(Auditoria.id).where(
        Auditoria.objeto_tipo == "caso", Auditoria.objeto_id == str(caso.id)
    )
    if not await session.scalar(
        hecho.where(Auditoria.accion == "crear", Auditoria.usuario_id == sistema).limit(1)
    ):
        return False
    creado = caso.created_at.astimezone(LA_PAZ)
    dia = sumar_dias_habiles(creado.date(), settings.simat_espera_automatica_dias, feriados())
    if ahora() >= datetime.combine(dia, creado.timetz()):
        return False
    return not await session.scalar(hecho.where(Auditoria.accion == CONFIRMAR).limit(1))


def _cierre_ventana(aplicado: datetime) -> datetime:
    local = aplicado.astimezone(LA_PAZ)
    dia = sumar_dias_habiles(local.date(), settings.simat_espera_automatica_dias, feriados())
    return datetime.combine(dia, local.timetz())


async def _por_validar(session: AsyncSession) -> set[str]:
    """B5-19 (rule 6, ruling of 12/11/2026): ids of the records a system approval wrote that are
    not validated yet. Validated = a person reviewed it (confirmation, sample judged right) or
    its sample window closed without a correction. A corrected or reverted proposal is no
    longer the system's: the person's version is what stands."""
    # Calendar days that surely cover the window (weekends and holiday bridges included).
    desde = ahora() - timedelta(days=2 * settings.simat_espera_automatica_dias + 6)
    marcas = await session.scalars(
        select(Auditoria).where(
            Auditoria.objeto_tipo == "propuesta", Auditoria.accion == MARCA, Auditoria.fecha > desde
        )
    )
    escritos: set[str] = set()
    for marca in marcas:
        if ahora() >= _cierre_ventana(marca.fecha):
            continue
        p = await session.get(Propuesta, uuid.UUID(marca.objeto_id))
        if p is None or p.estado != EstadoPropuesta.aprobada or not p.aprobada_por_sistema:
            continue
        if (await validado_por(session, p))[0] or await session.scalar(
            select(Auditoria.id).where(  # the analyst's go-ahead on a case the system opened
                Auditoria.accion == CONFIRMAR,
                Auditoria.objeto_tipo == "caso",
                Auditoria.despues["propuesta_id"].astext == str(p.id),
            )
        ):
            continue
        ids = [uuid.UUID(i) for i in (marca.despues or {}).get("auditoria", [])]
        escritos.update(
            i
            for i in await session.scalars(
                select(Auditoria.objeto_id).where(
                    Auditoria.id.in_(ids), Auditoria.accion.in_(("crear", "actualizar"))
                )
            )
            if i
        )
    return escritos


def _ids(caso: Caso, foto: dict) -> set[str]:
    """Every record a snapshot carries: the case and what hangs from it."""
    ids = {str(caso.id)}
    for d in foto.get("demandas", []):
        ids |= {d["id"], *(r["id"] for r in d.get("respuestas", []))}
    for a in foto.get("acuerdos", []):
        ids.add(a["id"])
        for c in a["compromisos"]:
            ids |= {c["id"], *(r["id"] for r in c.get("respuestas", []))}
    return ids | {s["id"] for s in foto.get("seguimientos", [])}


async def _ids_actores(session: AsyncSession, caso: Caso) -> set[str]:
    """The snapshot names the case's demandantes: their links and the organizations or persons
    behind them are records it carries too (an `organizacion` proposal applied by the system
    renames one or links it to migrated cases)."""
    filas = await session.execute(
        select(CasoActor.id, CasoActor.organizacion_id, CasoActor.persona_id).where(
            CasoActor.caso_id == caso.id, CasoActor.rol == RolActor.demandante
        )
    )
    return {str(i) for fila in filas for i in fila if i}


async def _encolar(session: AsyncSession) -> dict:
    cuenta = {"nuevos": 0, "actualizados": 0, "sin_cambios": 0, "base": 0, "en_espera": 0}
    duena = await institucion_simat(session)
    if duena is None:
        return cuenta
    sistema = await session.scalar(
        select(Usuario.id).where(func.lower(Usuario.email) == SISTEMA_EMAIL)
    )
    ids = list(
        await session.scalars(
            select(Caso.id)
            .where(Caso.institucion_propietaria_id == duena, Caso.created_at >= corte_envio())
            .order_by(Caso.created_at, Caso.id)
        )
    )
    por_validar = await _por_validar(session)
    for i in range(0, len(ids), LOTE):
        for caso in await session.scalars(select(Caso).where(Caso.id.in_(ids[i : i + LOTE]))):
            foto = await _foto(session, caso)
            filas = list(
                await session.scalars(
                    select(SyncSimat)
                    .where(SyncSimat.objeto_tipo == "caso", SyncSimat.objeto_id == caso.id)
                    .order_by(SyncSimat.created_at.desc(), SyncSimat.id)
                )
            )
            ultima = filas[0] if filas else None
            if ultima is None and await _en_espera(session, caso, sistema):
                cuenta["en_espera"] += 1
                continue
            if ultima is None and caso.origen == Origen.simat:
                # A migrated case already lives in the SIMAT: its first snapshot is the baseline,
                # so only what changes in the SIGC afterwards gets queued.
                session.add(
                    SyncSimat(
                        objeto_tipo="caso", objeto_id=caso.id, operacion="base", payload=foto,
                        estado=EstadoSync.base,
                    )
                )  # fmt: skip
                cuenta["base"] += 1
                continue
            if (
                ultima
                and caso.origen == Origen.simat
                and ultima.estado == EstadoSync.base
                and "actores" not in ultima.payload
            ):
                # Old-shape baseline (rebase not run yet): re-baseline, never queue the diff.
                session.add(
                    SyncSimat(
                        objeto_tipo="caso", objeto_id=caso.id, operacion="base", payload=foto,
                        estado=EstadoSync.base,
                    )
                )  # fmt: skip
                cuenta["base"] += 1
                continue
            if ultima and ultima.payload.get("hash") == foto["hash"]:
                cuenta["sin_cambios"] += 1
                continue
            if por_validar and por_validar & (_ids(caso, foto) | await _ids_actores(session, caso)):
                # A row already pending keeps its validated picture; this one waits its turn.
                cuenta["en_espera"] += 1
                continue
            pendiente = ultima if ultima and ultima.estado == EstadoSync.pendiente else None
            enviado = any(f.estado == EstadoSync.enviado for f in filas)
            operacion = "crear" if caso.simat_id is None and not enviado else "actualizar"
            if pendiente:
                pendiente.payload, pendiente.operacion = foto, operacion
                cuenta["actualizados"] += 1
            else:
                session.add(
                    SyncSimat(
                        objeto_tipo="caso", objeto_id=caso.id, operacion=operacion, payload=foto
                    )
                )
                cuenta["nuevos" if operacion == "crear" else "actualizados"] += 1
    await session.commit()
    return cuenta
