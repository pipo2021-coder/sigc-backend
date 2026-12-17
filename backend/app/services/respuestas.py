"""Unit responses from the CÓDICE route (deterministic, no AI): internal documents of a case's
HDR issued by the item's responsible unit (or below) after the assignment become `respuesta`."""

import json
import logging
import uuid
from datetime import datetime

from fastapi.concurrency import run_in_threadpool
from sqlalchemy import and_, delete, event, exists, func, literal, or_, select, text
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Session

from app.api.deps import filtrar_casos, unidades_bajo
from app.core import dates
from app.core.audit import audit_bulk
from app.core.dates import LA_PAZ, hoy_la_paz
from app.core.db import engine
from app.integrations.codice import connect_codice, recorrido
from app.integrations.codice.documentos import EXTERNO
from app.integrations.codice.respuestas import LOTE_HDR, leer_internos
from app.models import (
    Acuerdo,
    Alerta,
    Caso,
    CasoDocumento,
    CasoHdr,
    Compromiso,
    Demanda,
    Documento,
    Entidad,
    Escalamiento,
    EvaluacionRespuesta,
    MuestraRevision,
    Propuesta,
    Respuesta,
    Usuario,
)
from app.models.alerta import NivelAlerta, TipoAlerta
from app.models.base import Calidad, Origen, Rol
from app.models.demanda import EstadoCompromiso, EstadoDemanda
from app.models.propuesta import EstadoPropuesta
from app.services import avances_hdr, riesgo_cola
from app.services.codice_unidades import columna_oficina, filtro_fuente
from app.services.edicion import _no_cerrado
from app.services.estados import (
    COMPROMISO_CERRADO,
    DEMANDA_ATENDIDA,
    DEMANDA_CERRADA,
    DEMANDA_SIN_RESPUESTA_PENDIENTE,
    TRANSICIONES,
    cambiar_estado,
    estado_por_respuestas,
)
from app.services.riesgo import recalcular_riesgo

log = logging.getLogger("sigc.respuestas")
# same labels as the frontend
FUENTE_NOMBRE = {"codice2": "Ministerio", "codice_emapa": "EMAPA", "codice_v2": "Ministerio (v2)"}
LOCK_KEY = 4_200_120  # advisory lock: one sync at a time (Beat + manual `make codice-respuestas`)


@event.listens_for(Session, "after_commit")
def _encolar_evaluacion(session: Session) -> None:
    """Queue the AI evaluator only once the new responses (or CÓDICE seguimientos) are
    committed."""
    ids = session.info.pop("evaluar", None)
    segs = session.info.pop("evaluar_seguimiento", None)
    if ids or segs:
        try:
            from app.agents.evaluador import tasks  # noqa: PLC0415

            for i in ids or ():
                tasks.evaluar_respuesta.delay(str(i))
            for i in segs or ():  # a rolled-back savepoint's id finds no seguimiento: a no-op
                tasks.evaluar_seguimiento.delay(str(i))
        except Exception:  # queue down must not fail the request; the analyst can still evaluate
            log.warning("no se pudo encolar la evaluación", exc_info=True)


@event.listens_for(Session, "after_soft_rollback")
def _olvidar_evaluacion(session: Session, previous) -> None:
    session.info.pop("hr_mal_ruteada", None)  # belongs to the savepoint of the advances
    if previous.parent is None:  # a savepoint rollback keeps the outer transaction's ids
        session.info.pop("evaluar", None)
        session.info.pop("evaluar_seguimiento", None)


def _abiertos():
    """(tipo, model, caso_id column) for both kinds of item, open and assigned."""
    return (
        select(
            Demanda.id, Demanda.caso_id, Demanda.entidad_responsable_id, Demanda.asignado_at
        ).where(
            Demanda.entidad_responsable_id.is_not(None),
            Demanda.estado.not_in(DEMANDA_SIN_RESPUESTA_PENDIENTE),
        ),
        select(
            Compromiso.id,
            Acuerdo.caso_id,
            Compromiso.entidad_responsable_id,
            Compromiso.asignado_at,
        )
        .join(Acuerdo, Acuerdo.id == Compromiso.acuerdo_id)
        .where(
            Compromiso.entidad_responsable_id.is_not(None),
            Compromiso.estado.not_in(COMPROMISO_CERRADO),
        ),
    )


def _fecha(valor) -> datetime | None:
    if isinstance(valor, datetime):
        dt = valor
    else:
        try:
            dt = datetime.fromisoformat(str(valor)[:19])
        except ValueError:
            return None
    return dt if dt.tzinfo else dt.replace(tzinfo=LA_PAZ)  # CÓDICE stores La Paz local time


def _validas(col, iid, resp, asig) -> list:
    """R5: only replies from the item's current unit since the assignment count. A reply dated
    the assignment day counts only if it was registered after it (a reactivation must not be
    closed by that day's older reply). A reply the analyst converted from another unit's CÓDICE
    document (`evaluacion.convertida`) is an explicit judgment of that document against that
    point: it counts whatever its unit and its date (simulacro Tarija, 05/11/2026)."""
    cond = [col == iid, or_(Respuesta.entidad_id == resp, _convertida_sql())]
    if asig is not None:
        dia = asig.astimezone(LA_PAZ).date()
        cond.append(
            or_(
                Respuesta.fecha > dia,
                and_(Respuesta.fecha == dia, Respuesta.created_at >= asig),
                _convertida_sql(),
            )
        )
    return cond


def _convertida_sql():
    return Respuesta.evaluacion["convertida"].astext == "true"


def _valida(r: Respuesta, asig) -> bool:
    """`_validas` for a loaded reply (the unit check stays with the caller)."""
    if asig is None or (r.evaluacion or {}).get("convertida"):
        return True
    dia = asig.astimezone(LA_PAZ).date()
    return r.fecha > dia or (r.fecha == dia and r.created_at >= asig)


async def recalcular_estado(session: AsyncSession, caso_id) -> str | None:
    """Standby when every item is closed; otherwise derivado <-> respondido. Returns the new
    estado when it changed.

    FOR NO KEY UPDATE on the case first, so two concurrent recomputes cannot both read stale
    items (write skew between the sync and an evaluation)."""
    caso = await session.get(
        Caso, caso_id, with_for_update={"key_share": True}, populate_existing=True
    )
    if caso is None or caso.estado == "cerrado":
        return None
    await recalcular_riesgo(session, caso)
    # Only states with a vigilancia edge; recibido/cerrado are not ours to move.
    if "vigilancia" in TRANSICIONES[caso.estado] and await _todo_cumplido(session, caso_id):
        cambiar_estado(caso, "vigilancia")
        await _avisar_cerrar_codice(session, caso)
        # Local import: escalamiento imports this module. Under watch nothing stays escalated.
        from app.services import escalamiento

        for esc in await _abiertos_escalamiento(session, caso_id):
            await escalamiento.resolver(session, esc, dates.ahora().astimezone(LA_PAZ))
        return "vigilancia"
    if caso.estado not in ("derivado", "en_atencion", "respondido", "acuerdo", "escalado"):
        return None
    # Escalated: back to what the answers give once its last open escalation is resolved.
    if caso.estado == "escalado" and await _abiertos_escalamiento(session, caso_id):
        return None
    items = []
    for q, col in zip(_abiertos(), (Respuesta.demanda_id, Respuesta.compromiso_id), strict=True):
        for iid, _, resp, asig in await session.execute(q.where(q.selected_columns[1] == caso_id)):
            # Only the current unit's replies since the assignment count (R5): a reassignment
            # asks the new unit for its own answer.
            cond = [
                *_validas(col, iid, resp, asig),
                or_(
                    Respuesta.evaluacion.is_(None),
                    Respuesta.evaluacion["resultado"].astext == "satisface",
                ),
            ]
            items.append(await session.scalar(select(exists().where(*cond))))
    if not items and caso.estado != "escalado":
        return None
    # Points already answered (atendida: fulfilment pending; cumplida) still count as answered,
    # otherwise a case whose every point was satisfied reads "derivado" while its fulfilment
    # commitments are open (Álvaro, 01/11).
    items += [True] * await _respondidos(session, caso_id)
    nuevo = estado_por_respuestas(items)  # nothing assigned yet: derivado
    return nuevo if cambiar_estado(caso, nuevo) else None


async def _abiertos_escalamiento(session: AsyncSession, caso_id) -> list[Escalamiento]:
    return list(
        await session.scalars(
            select(Escalamiento)
            .where(Escalamiento.caso_id == caso_id, Escalamiento.resuelto_at.is_(None))
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    )


async def _respondidos(session: AsyncSession, caso_id) -> int:
    """Demands closed by an answer and commitments fulfilled, of the case."""
    del_caso = select(Acuerdo.id).where(Acuerdo.caso_id == caso_id)
    d = select(func.count()).where(
        Demanda.caso_id == caso_id,
        Demanda.estado.in_(DEMANDA_ATENDIDA + (EstadoDemanda.cumplida,)),
    )
    c = select(func.count()).where(
        Compromiso.acuerdo_id.in_(del_caso), Compromiso.estado.in_(COMPROMISO_CERRADO)
    )
    return (await session.scalar(d)) + (await session.scalar(c))


async def _todo_cumplido(session: AsyncSession, caso_id) -> bool:
    """>= 1 item and all of them closed (fulfilment commitments are ordinary commitments)."""
    cerrado_d = Demanda.estado.in_(DEMANDA_CERRADA)
    cerrado_c = Compromiso.estado.in_(COMPROMISO_CERRADO)
    total = 0
    del_caso = select(Acuerdo.id).where(Acuerdo.caso_id == caso_id)
    for cerrado, filtro in (
        (cerrado_d, Demanda.caso_id == caso_id),
        (cerrado_c, Compromiso.acuerdo_id.in_(del_caso)),
    ):
        n, abiertos = (
            await session.execute(select(func.count(), func.count().filter(~cerrado)).where(filtro))
        ).one()
        if abiertos:
            return False
        total += n
    return total > 0


async def _avisar_cerrar_codice(session: AsyncSession, caso: Caso) -> None:
    """Tell the owning institution's analysts to close the case's HDRs in CÓDICE. A reactivated
    case can enter vigilancia again: the previous notice is replaced, never duplicated."""
    hdrs = [
        f"{FUENTE_NOMBRE.get(f, f)} {n}"
        for f, n in (
            await session.execute(
                select(CasoHdr.fuente, CasoHdr.nur)
                .where(CasoHdr.caso_id == caso.id)
                .order_by(CasoHdr.fuente, CasoHdr.nur)
            )
        ).all()
    ]
    if not hdrs:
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
    await session.execute(
        delete(Alerta).where(Alerta.objeto_id == caso.id, Alerta.tipo == TipoAlerta.cerrar_codice)
    )
    session.add(
        Alerta(
            tipo=TipoAlerta.cerrar_codice,
            nivel=NivelAlerta.info,
            objeto_tipo="caso",
            objeto_id=caso.id,
            destinatarios=[
                {"usuario_id": str(u.id), "email": u.email, "nombre": u.nombre, "hdrs": hdrs}
                for u in analistas
            ],
        )
    )


async def quitar_de_hdr(session: AsyncSession, caso_id, fuente: str, nur: str) -> None:
    """R7: an HDR removed from a case takes with it its CÓDICE replies no person evaluated (ORM
    deletes, so they are audited). A system verdict is undone with its reply, as a person's
    re-evaluation would: a `satisface` reopens the item it closed, a promise commitment that has
    not started goes (409 if it has), the incomplete-reply escalation closes. A person's
    evaluation stays."""
    from app.services import cumplimiento as cump  # noqa: PLC0415  (it imports this module)
    from app.services import escalamiento  # noqa: PLC0415  (it imports this module)
    from app.services.aprobacion_automatica import evaluada_por_persona, id_sistema  # noqa: PLC0415

    # Lock order caso -> item -> respuesta, whoever calls (hdr.quitar, reversion.revertir).
    await session.get(Caso, caso_id, with_for_update={"key_share": True})
    sistema = await id_sistema(session)
    del_caso = or_(
        Respuesta.demanda_id.in_(select(Demanda.id).where(Demanda.caso_id == caso_id)),
        Respuesta.compromiso_id.in_(
            select(Compromiso.id).join(Acuerdo).where(Acuerdo.caso_id == caso_id)
        ),
    )
    quitadas = []
    for r in await session.scalars(
        select(Respuesta).where(
            del_caso,
            Respuesta.origen == Origen.codice,
            Respuesta.codice_fuente == fuente,
            Respuesta.codice_nur == nur,
        )
    ):
        if not evaluada_por_persona(r.evaluacion, sistema):
            quitadas.append((r.id, r.demanda_id, r.compromiso_id, r.evaluacion or {}))
            await session.delete(r)
    await session.flush()
    if quitadas:  # the document was associated wrongly, not judged wrongly: no label
        for p in (
            await session.scalars(
                select(Propuesta)
                .where(
                    Propuesta.objeto_tipo == "evaluacion_respuesta",
                    Propuesta.objeto_id.in_([q[0] for q in quitadas]),
                    Propuesta.estado.in_(
                        (
                            EstadoPropuesta.aprobada,
                            EstadoPropuesta.pendiente,
                            EstadoPropuesta.requiere_revision,
                        )
                    ),
                )
                .with_for_update()
            )
        ).all():
            p.estado = EstadoPropuesta.reemplazada
            m = await session.get(MuestraRevision, p.id)
            if m is not None and not m.revisada:  # a reviewed sample keeps its judgement
                await session.delete(m)
        await session.flush()
    for r_id, demanda_id, compromiso_id, ev in quitadas:
        if ev.get("promesa_compromiso_id"):
            await cump.soltar_promesa(session, uuid.UUID(ev["promesa_compromiso_id"]))
        if ev.get("resultado") == "satisface":  # only a system satisface closed the item
            await _reabrir_sin_respuesta(session, caso_id, r_id, demanda_id, compromiso_id)
        await escalamiento.cerrar_incompleta(session, r_id, caso_id, dates.ahora())
    await recalcular_estado(session, caso_id)


async def _reabrir_sin_respuesta(session, caso_id, r_id, demanda_id, compromiso_id) -> None:
    """A closed item whose removed reply was its only valid `satisface` opens again."""
    if demanda_id:
        item = await session.get(Demanda, demanda_id, with_for_update={"key_share": True})
        col, cerrados = Respuesta.demanda_id, (EstadoDemanda.cumplida, *DEMANDA_ATENDIDA)
    else:
        item = await session.get(Compromiso, compromiso_id, with_for_update={"key_share": True})
        col, cerrados = Respuesta.compromiso_id, COMPROMISO_CERRADO
    # closed by the analyst with evidence (/cumplir): it stays, as in evaluar
    if item.estado not in cerrados or (compromiso_id and item.evidencia_documento_id):
        return
    if await session.scalar(
        select(
            exists().where(
                *_validas(col, item.id, item.entidad_responsable_id, item.asignado_at),
                Respuesta.evaluacion["resultado"].astext == "satisface",
            )
        )
    ):
        return
    if (await session.get(Caso, caso_id)).estado == "vigilancia":
        raise EvaluacionError(
            409,
            "Esta hoja de ruta cerró puntos de un caso en vigilancia: "
            "regístrelo como reactivación.",
        )
    await _reabrir(session, item, r_id)


async def _reabrir(session: AsyncSession, item, respuesta_id) -> None:
    """Reopen an item its `satisface` no longer closes (a demand drops its unstarted
    fulfilment commitments; a fulfilment commitment sends its demand back to `atendida`)."""
    from app.services import cumplimiento as cump  # noqa: PLC0415  (it imports this module)

    if isinstance(item, Demanda):
        await cump.descartar(session, item, respuesta_id)
        item.fecha_atencion = None
        item.estado = EstadoDemanda.pendiente
    else:
        await cump.reabrir_demanda(session, item)
        item.estado = EstadoCompromiso.pendiente


async def registrar_respuestas(
    session: AsyncSession, fuente: str, documentos: list[dict]
) -> dict[str, int]:
    docs = [x for x in documentos if x.get("id_tipo") != EXTERNO]
    conteo = {"documentos": len(docs), "respuestas": 0, "casos_respondidos": 0}
    if not docs:
        return conteo
    por_nur: dict[str, list[int]] = {}
    for caso_id, nur in (
        await session.execute(
            select(CasoHdr.caso_id, CasoHdr.nur).where(
                CasoHdr.fuente == fuente, CasoHdr.nur.in_({str(x["nur"]) for x in docs})
            )
        )
    ).all():
        por_nur.setdefault(nur, []).append(caso_id)
    padre = dict((await session.execute(select(Entidad.id, Entidad.padre_id))).all())
    oficina = dict(
        (
            await session.execute(
                select(columna_oficina(Entidad, fuente), Entidad.id).where(
                    filtro_fuente(fuente), columna_oficina(Entidad, fuente).is_not(None)
                )
            )
        ).all()
    )
    casos = {c for ids in por_nur.values() for c in ids}
    items: dict = {}  # caso_id -> [(tipo, id, responsable, asignado_at)]
    d, c = _abiertos()
    for tipo, q in (("demanda", d), ("compromiso", c)):
        for iid, cid, resp, asig in (
            await session.execute(q.where(q.selected_columns[1].in_(casos)))
        ).all():
            items.setdefault(cid, []).append((tipo, iid, resp, asig))

    ids_doc = {x["id"] for x in docs}
    ya = {  # already registered (document, item) pairs: skipped before the INSERT
        (cd, dm or cm)
        for cd, dm, cm in (
            await session.execute(
                select(
                    Respuesta.codice_documento_id, Respuesta.demanda_id, Respuesta.compromiso_id
                ).where(
                    Respuesta.codice_fuente == fuente, Respuesta.codice_documento_id.in_(ids_doc)
                )
            )
        ).all()
    }
    detalle: list[dict] = []
    nuevas: dict = {}  # (tipo, id) -> (caso_id, responsable, documento)
    for doc in docs:
        o = oficina.get(doc.get("id_oficina"))
        fecha = _fecha(doc.get("fecha_creacion"))
        if o is None or fecha is None:
            continue
        cadena = set()
        while o is not None and o not in cadena:  # the issuing unit and its ancestors
            cadena.add(o)
            o = padre.get(o)
        for cid in por_nur.get(str(doc["nur"]), []):
            for tipo, iid, resp, asig in items.get(cid, []):
                if asig is None or resp not in cadena or fecha <= asig:
                    continue
                if (doc["id"], iid) in ya:
                    continue
                valores = {
                    "entidad_id": resp, "fecha": fecha.date(), "cite": doc["codigo"],
                    "codice_fuente": fuente, "codice_documento_id": doc["id"],
                    "codice_nur": str(doc["nur"]),
                    "origen": Origen.codice, "calidad": Calidad.original,
                    "demanda_id": iid if tipo == "demanda" else None,
                    "compromiso_id": iid if tipo == "compromiso" else None,
                }  # fmt: skip
                r = await session.execute(
                    pg_insert(Respuesta)
                    .values(**valores)
                    .on_conflict_do_nothing(
                        index_elements=[
                            "codice_fuente", "codice_documento_id", f"{tipo}_id",
                        ],
                        index_where=text(f"{tipo}_id IS NOT NULL"),
                    )
                    .returning(Respuesta.id)
                )  # fmt: skip
                if (fila := r.first()) is not None:
                    conteo["respuestas"] += 1
                    session.info.setdefault("evaluar", set()).add(fila[0])
                    detalle.append(
                        {
                            "tipo": tipo, "item_id": str(iid), "respuesta_id": str(fila[0]),
                            "codice_documento_id": doc["id"], "cite": doc["codigo"],
                        }
                    )  # fmt: skip
                    nuevas[(tipo, iid)] = (cid, resp, doc)
    if not nuevas:
        return conteo
    for (tipo, iid), (cid, resp, doc) in nuevas.items():
        await _alertar(session, tipo, iid, cid, resp, doc["codigo"])
    for cid in {v[0] for v in nuevas.values()}:
        riesgo_cola.marcar(session, cid)
        if await recalcular_estado(session, cid) == "respondido":
            conteo["casos_respondidos"] += 1
    audit_bulk(
        session, "respuesta", {"fuente": fuente, **conteo, "nuevas": detalle}, accion="sincronizar"
    )
    return conteo


async def _alertar(session, tipo, item_id, caso_id, unidad_id, cite) -> None:
    caso = await session.get(Caso, caso_id)
    await session.execute(
        delete(Alerta).where(Alerta.objeto_id == item_id, Alerta.tipo == TipoAlerta.respondido)
    )
    analistas = await session.scalars(
        select(Usuario).where(
            Usuario.activo,
            Usuario.rol == Rol.analista,
            Usuario.institucion_id == caso.institucion_propietaria_id,
        )
    )
    analistas = list(analistas)
    if not analistas:
        return
    session.add(
        Alerta(
            tipo=TipoAlerta.respondido,
            nivel=NivelAlerta.info,
            objeto_tipo=tipo,
            objeto_id=item_id,
            destinatarios=[
                {
                    "usuario_id": str(u.id), "email": u.email, "nombre": u.nombre,
                    "unidad_id": str(unidad_id), "cite": cite,
                }
                for u in analistas
            ],
        )
    )  # fmt: skip


async def sincronizar(session: AsyncSession, conectar=connect_codice) -> dict:
    # Session-level locks belong to one connection, so it gets its own, held for the whole run.
    async with engine.connect() as lock:
        if not await lock.scalar(text("SELECT pg_try_advisory_lock(:k)"), {"k": LOCK_KEY}):
            log.info("respuestas: otra corrida en curso, se omite")
            return {"omitido": 1}
        await lock.commit()  # do not sit idle in a transaction for the whole run
        try:
            return await _sincronizar(session, conectar)
        finally:
            await lock.scalar(text("SELECT pg_advisory_unlock(:k)"), {"k": LOCK_KEY})


def _leer(conectar, fuente, nurs):
    """Internal documents, routes by nur and the siglas of the offices involved (one query
    each)."""
    with conectar(fuente) as conn:
        docs = leer_internos(conn, nurs)
        pasos = recorrido.leer_varios(conn, nurs)
        oficinas = {d["id_oficina"] for d in docs} | {
            o for ps in pasos.values() for p in ps for o in (p.de_oficina, p.a_oficina)
        }
        return docs, pasos, recorrido.leer_siglas(conn, sorted(o for o in oficinas if o))


async def _sincronizar(session, conectar) -> dict:
    total = {
        "documentos": 0, "respuestas": 0, "casos_respondidos": 0, "avances_error": 0, "errores": {},
    }  # fmt: skip
    d, c = _abiertos()
    con_items = or_(
        CasoHdr.caso_id.in_(select(d.selected_columns[1])),
        CasoHdr.caso_id.in_(select(c.selected_columns[1])),
    )
    pares = (
        await session.execute(select(CasoHdr.fuente, CasoHdr.nur).where(con_items).distinct())
    ).all()
    await session.rollback()  # end the read transaction before the long CÓDICE reads
    por_fuente: dict[str, list[str]] = {}
    for fuente, nur in pares:
        por_fuente.setdefault(fuente, []).append(nur)
    for fuente, nurs in por_fuente.items():
        for i in range(0, len(nurs), LOTE_HDR):
            try:
                lote = nurs[i : i + LOTE_HDR]
                docs, pasos, siglas = await run_in_threadpool(_leer, conectar, fuente, lote)
                r = await registrar_respuestas(session, fuente, docs)
                try:  # a failing timeline advance never costs the batch its responses
                    async with session.begin_nested():
                        await _avances(session, fuente, lote, docs, pasos, siglas)
                except Exception as e:
                    log.warning("CÓDICE %s: avances fallaron (%s)", fuente, type(e).__name__)
                    total["avances_error"] += 1
                await session.commit()
            except Exception as e:
                await session.rollback()
                log.error("CÓDICE %s: respuestas fallaron (%s)", fuente, type(e).__name__)
                total["errores"][fuente] = type(e).__name__
                break  # next fuente; this batch is rolled back, earlier ones stay
            for k in ("documentos", "respuestas", "casos_respondidos"):
                total[k] += r[k]
    return total


async def _avances(session, fuente, nurs, docs, pasos, siglas) -> None:
    """Route advances of the batch's HDRs, after the responses so these are left out."""
    casos: dict[str, list] = {}
    for cid, nur in (
        await session.execute(
            select(CasoHdr.caso_id, CasoHdr.nur).where(
                CasoHdr.fuente == fuente, CasoHdr.nur.in_(nurs)
            )
        )
    ).all():
        casos.setdefault(nur, []).append(cid)
    entidades = {e.id: e for e in await session.scalars(select(Entidad))}
    for nur, ids in casos.items():
        await avances_hdr.registrar(
            session, fuente, nur, ids, docs, pasos.get(nur, []), entidades, siglas
        )
        await avances_hdr.avisar_mal_ruteadas(session)


class EvaluacionError(Exception):
    def __init__(self, status_code: int, detail: str):
        self.status_code, self.detail = status_code, detail


def serializar(r: Respuesta, unidades: dict) -> dict:
    return {
        "id": str(r.id),
        "entidad": unidades.get(r.entidad_id),
        "fecha": r.fecha.isoformat() if r.fecha else None,
        "cite": r.cite,
        "origen": r.origen.value,
        "evaluacion": r.evaluacion,
        "documento_id": str(r.documento_id) if r.documento_id else None,
    }


async def adjuntar_documento(
    session: AsyncSession, caso_id: uuid.UUID, respuesta: Respuesta, documento: Documento
) -> list[Respuesta]:
    """Links the document to the case and to every response of the case that came with the same
    CÓDICE document and has none yet (one letter can answer several points)."""
    if not await session.scalar(
        select(CasoDocumento.id).where(
            CasoDocumento.caso_id == caso_id, CasoDocumento.documento_id == documento.id
        )
    ):
        session.add(CasoDocumento(caso_id=caso_id, documento_id=documento.id, origen=Origen.manual))
    en_caso = Respuesta.demanda_id.in_(
        select(Demanda.id).where(Demanda.caso_id == caso_id)
    ) | Respuesta.compromiso_id.in_(
        select(Compromiso.id).join(Acuerdo).where(Acuerdo.caso_id == caso_id)
    )
    filas = list(
        await session.scalars(
            select(Respuesta)
            .where(
                en_caso,
                Respuesta.codice_fuente == respuesta.codice_fuente,
                Respuesta.codice_documento_id == respuesta.codice_documento_id,
                Respuesta.documento_id.is_(None),
            )
            .with_for_update()
        )
    )
    for r in filas:
        r.documento_id = documento.id
    return filas


async def _observar(session, tipo, item, caso, r: Respuesta, resultado: str) -> None:
    """parcial / no_satisface warn the unit's liaisons (one alert per item, replaced); satisface
    clears it."""
    de_la_unidad = r.entidad_id == item.entidad_responsable_id or bool(
        (r.evaluacion or {}).get("convertida")
    )
    valida = de_la_unidad and _valida(r, item.asignado_at)
    cerrado = item.estado in DEMANDA_SIN_RESPUESTA_PENDIENTE + COMPROMISO_CERRADO
    if not valida and not cerrado:  # a stale reply must not touch the current unit's alert
        return
    await session.execute(
        delete(Alerta).where(Alerta.objeto_id == item.id, Alerta.tipo == TipoAlerta.observado)
    )
    if resultado == "satisface" or not valida or cerrado:
        return
    enlaces = list(
        await session.scalars(
            select(Usuario).where(
                Usuario.activo,
                Usuario.rol == Rol.entidad,
                Usuario.entidad_id == item.entidad_responsable_id,
                Usuario.institucion_id == caso.institucion_propietaria_id,
            )
        )
    )
    if not enlaces:
        return
    session.add(
        Alerta(
            tipo=TipoAlerta.observado,
            nivel=NivelAlerta.advertencia,
            objeto_tipo=tipo,
            objeto_id=item.id,
            destinatarios=[
                {
                    "usuario_id": str(u.id), "email": u.email, "nombre": u.nombre,
                    "unidad_id": str(item.entidad_responsable_id), "cite": r.cite,
                    "resultado": resultado,
                }
                for u in enlaces
            ],
        )
    )  # fmt: skip


async def exigir_propio(session: AsyncSession, user: Usuario, item) -> None:
    """A liaison touches only items assigned to its unit or below; 404, never revealing more."""
    if user.rol != Rol.entidad:
        return
    if item.entidad_responsable_id is None or not await session.scalar(
        select(literal(item.entidad_responsable_id).in_(unidades_bajo(user.entidad_id)))
    ):
        raise EvaluacionError(404, "Ítem no encontrado.")


async def registrar_manual(
    session: AsyncSession, user: Usuario, tipo: str, item_id, cite: str, fecha, documento_id
) -> dict:
    """Analyst-registered response for an item with no HDR. It passes the same R5 predicate as a
    CÓDICE one: current responsible unit, dated on/after the assignment."""
    if tipo == "demanda":
        model = Demanda
        caso_id = await session.scalar(select(Demanda.caso_id).where(Demanda.id == item_id))
    else:
        model = Compromiso
        caso_id = await session.scalar(
            select(Acuerdo.caso_id)
            .join(Compromiso, Compromiso.acuerdo_id == Acuerdo.id)
            .where(Compromiso.id == item_id)
        )
    # Lock order caso -> item; the visibility check is the caso query.
    caso = await session.scalar(
        filtrar_casos(select(Caso).where(Caso.id == caso_id), user).with_for_update(
            of=Caso, key_share=True
        )
    )
    if caso is None:
        raise EvaluacionError(404, "Ítem no encontrado.")
    _no_cerrado(caso)
    item = await session.get(model, item_id, with_for_update={"key_share": True})
    await exigir_propio(session, user, item)
    if item.entidad_responsable_id is None:
        raise EvaluacionError(422, "El ítem no tiene unidad asignada.")
    if fecha > hoy_la_paz():
        raise EvaluacionError(422, "La fecha no puede ser futura.")
    if item.asignado_at is not None and fecha < item.asignado_at.astimezone(LA_PAZ).date():
        raise EvaluacionError(422, "La respuesta es anterior a la asignación.")
    if documento_id is not None and not await session.scalar(
        select(
            exists().where(
                CasoDocumento.caso_id == caso_id, CasoDocumento.documento_id == documento_id
            )
        )
    ):
        raise EvaluacionError(422, "El documento no pertenece al caso.")
    r = Respuesta(
        entidad_id=item.entidad_responsable_id, fecha=fecha, cite=cite, documento_id=documento_id,
        origen=Origen.manual, **{f"{tipo}_id": item_id},
        calidad=Calidad.original if user.rol == Rol.entidad else Calidad.validado,
    )  # fmt: skip
    session.add(r)
    await session.flush()
    session.info.setdefault("evaluar", set()).add(r.id)
    riesgo_cola.marcar(session, caso_id)
    await recalcular_estado(session, caso_id)
    unidad = await session.get(Entidad, r.entidad_id)
    out = serializar(r, {unidad.id: {"id": str(unidad.id), "nombre": unidad.nombre}})
    await session.commit()
    return out


async def _propuesta_del_sistema(session: AsyncSession, r: Respuesta, bloquear: bool = True):
    """The system-approved proposal whose evaluation of `r` is still in force, locked; else None."""
    from app.services.aprobacion_automatica import evaluada_por_persona, id_sistema  # noqa: PLC0415

    ev = r.evaluacion or {}
    sistema = await id_sistema(session)
    if sistema is None or not ev.get("resultado") or evaluada_por_persona(ev, sistema):
        return None
    q = select(Propuesta).where(
        Propuesta.id == uuid.UUID(ev["propuesta_id"]) if ev.get("propuesta_id")
        else (Propuesta.objeto_tipo == "evaluacion_respuesta") & (Propuesta.objeto_id == r.id)
    )  # fmt: skip
    p = await session.scalar(q.with_for_update() if bloquear else q)
    ok = p is not None and p.estado == EstadoPropuesta.aprobada and p.aprobada_por_sistema
    return p if ok else None


async def _propuesta_pendiente(session: AsyncSession, r: Respuesta):
    """The evaluator's proposal about `r` still waiting for a person, locked; else None."""
    return await session.scalar(
        select(Propuesta)
        .where(
            Propuesta.objeto_tipo == "evaluacion_respuesta",
            Propuesta.objeto_id == r.id,
            Propuesta.historica.is_(False),
            Propuesta.estado.in_((EstadoPropuesta.pendiente, EstadoPropuesta.requiere_revision)),
        )
        .limit(1)
        .with_for_update()
    )


async def _corregida(
    session, p, user, r: Respuesta, resultado: str, cumplimiento, pendiente: bool = False
) -> None:
    """A person re-evaluated what the system applied (or what the evaluator still proposed): its
    proposal turns `corregida` and teaches the agent, as corregir_riesgo does. A `pendiente`
    proposal given the person's same evaluation (as Validación judges it) is `aprobada`."""
    from app.services.etiquetas import etiquetar_analista  # noqa: PLC0415  (import cycle)
    from app.services.propuestas import misma_evaluacion  # noqa: PLC0415  (import cycle)

    punto = {"resultado": resultado}
    if cumplimiento:  # JSON form (dates, ids), as a correction stores it
        punto["cumplimiento"] = json.loads(json.dumps(cumplimiento, default=str))
    # no cumplimiento here means no promise (unlike a correction without the key)
    acuerdo = pendiente and misma_evaluacion(p, {"cumplimiento": None, **punto})
    if p.objeto_tipo == "evaluacion_respuesta":
        p.correccion = punto
    else:  # one point of a seguimiento: the system's correction with this point replaced
        clave = "demanda_id" if r.demanda_id else "compromiso_id"
        item = str(r.demanda_id or r.compromiso_id)
        otros = [x for x in (p.correccion or {}).get("puntos", []) if x.get(clave) != item]
        p.correccion = {"puntos": [*otros, {clave: item, **punto}]}
    p.estado = EstadoPropuesta.aprobada if acuerdo else EstadoPropuesta.corregida
    p.revisor_id, p.revisado_at = user.id, dates.ahora()
    p.motivo = None if acuerdo else "Corregida desde la ficha del caso."
    await session.flush()
    await etiquetar_analista(session, p)


async def evaluar(
    session: AsyncSession,
    user: Usuario,
    respuesta_id,
    resultado: str,
    cumplimiento: dict | None = None,
    commit: bool = True,
) -> dict:
    """Record the analyst's evaluation; `satisface` closes the item (a demand: done on the spot,
    or `atendida` with a fulfilment commitment), re-evaluating that same response to something
    else reopens it. Then the case state is recomputed. `commit=False`: the caller commits (a
    proposal's approval, which may run inside the system's savepoint)."""
    from app.services import cumplimiento as cump  # noqa: PLC0415  (it imports this module)

    if await session.get(EvaluacionRespuesta, resultado) is None:
        raise EvaluacionError(422, "Resultado de evaluación no válido.")
    r = await session.get(Respuesta, respuesta_id)
    if r is None:
        raise EvaluacionError(404, "Respuesta no encontrada.")
    if r.demanda_id:
        model, item_id, col, tipo = Demanda, r.demanda_id, Respuesta.demanda_id, "demanda"
        caso_id = await session.scalar(select(Demanda.caso_id).where(Demanda.id == item_id))
        cerrado = EstadoDemanda.cumplida
        abierto_atendida = DEMANDA_ATENDIDA
    else:
        model, item_id, col, tipo = (
            Compromiso,
            r.compromiso_id,
            Respuesta.compromiso_id,
            "compromiso",
        )
        caso_id = await session.scalar(
            select(Acuerdo.caso_id)
            .join(Compromiso, Compromiso.acuerdo_id == Acuerdo.id)
            .where(Compromiso.id == item_id)
        )
        cerrado = EstadoCompromiso.cumplido
        abierto_atendida = ()
    # commit=True is a person's own re-evaluation (a proposal's approval passes False).
    # Lock order propuesta -> caso -> item -> respuesta, as a proposal's review takes them
    # (propuestas._revisar, aplicar_pendientes) and hdr.py; the visibility check is the caso query.
    del_sistema = await _propuesta_del_sistema(session, r) if commit else None
    pendiente = await _propuesta_pendiente(session, r) if commit else None
    caso = await session.scalar(
        filtrar_casos(select(Caso).where(Caso.id == caso_id), user).with_for_update(
            of=Caso, key_share=True
        )
    )
    if caso is None:
        raise EvaluacionError(404, "Respuesta no encontrada.")
    if commit:  # a person's re-evaluation; a proposal's approval keeps its own path
        _no_cerrado(caso)
    item = await session.get(model, item_id, with_for_update={"key_share": True})
    await session.refresh(r, with_for_update=True)
    era_satisface = (r.evaluacion or {}).get("resultado") == "satisface"
    if del_sistema is not None:  # read before the reply's lock: still the evaluation in force?
        vigente = await _propuesta_del_sistema(session, r, bloquear=False)
        del_sistema = del_sistema if vigente is del_sistema else None
    r.evaluacion = {  # keeps the markers of a converted reply (propuesta_id, convertida)
        **(r.evaluacion or {}),
        "resultado": resultado,
        "usuario_id": str(user.id),
        "fecha": dates.ahora().astimezone(LA_PAZ).isoformat(),
    }
    await session.flush()
    # The item's closed/open state derives from the valid (R5) satisface replies.
    valida_satisface = await session.scalar(
        select(
            exists().where(
                *_validas(col, item_id, item.entidad_responsable_id, item.asignado_at),
                Respuesta.evaluacion["resultado"].astext == "satisface",
            )
        )
    )
    if valida_satisface and item.estado not in DEMANDA_SIN_RESPUESTA_PENDIENTE + COMPROMISO_CERRADO:
        if tipo == "demanda":
            if cumplimiento is None:
                if commit:  # else the caller's savepoint undoes it
                    await session.rollback()
                raise EvaluacionError(422, "Indique si se cumplió en el acto o qué falta cumplir.")
            if cumplimiento["tipo"] == "en_el_acto":
                item.estado, item.fecha_atencion = EstadoDemanda.cumplida, hoy_la_paz()
                await cump.soltar_sin_empezar(session, item)
            elif cumplimiento["tipo"] == "acta":
                try:
                    await cump.vincular_acta(session, caso, item, cumplimiento["compromiso_id"])
                except EvaluacionError:
                    if commit:
                        await session.rollback()
                    raise
            else:
                item.estado = EstadoDemanda.atendida
                await cump.crear(
                    session, caso, item, cumplimiento["texto"], cumplimiento["fecha_limite"]
                )
        else:
            item.estado = cerrado
            await cump.cerrar_demanda(session, item)
    elif (
        era_satisface
        and not valida_satisface
        and item.estado in (cerrado, *abierto_atendida)
        # closed by the analyst with evidence (/cumplir): the evaluation changes, the item stays
        and not (tipo == "compromiso" and item.evidencia_documento_id)
    ):
        if caso.estado == "vigilancia":
            if commit:
                await session.rollback()
            raise EvaluacionError(409, "El caso está en vigilancia: regístrelo como reactivación.")
        await _reabrir(session, item, r.id)
    if tipo == "demanda" and resultado == "parcial" and cumplimiento is not None:
        # A dated promise in a partial reply: watch it as a fulfilment commitment (once per reply).
        if cumplimiento["tipo"] != "pendiente":
            if commit:
                await session.rollback()
            raise EvaluacionError(
                422, "Una respuesta parcial solo puede dejar una promesa pendiente."
            )
        # An existing promise commitment stays as is, even if this reply now states another.
        previa = r.evaluacion.get("promesa_compromiso_id")
        if previa is None or await session.get(Compromiso, uuid.UUID(previa)) is None:
            k = await cump.crear(
                session, caso, item, cumplimiento["texto"], cumplimiento["fecha_limite"]
            )
            r.evaluacion = {**r.evaluacion, "promesa_compromiso_id": str(k.id)}
    await session.flush()
    riesgo_cola.marcar(session, caso_id)
    await recalcular_estado(session, caso_id)
    if resultado != "satisface":  # incomplete answers climb like silence (spec §5)
        from app.services import escalamiento  # noqa: PLC0415

        # One ladder per point: an open one goes on where it stands (B3-01, B3-06).
        await escalamiento.abrir_incompleta(
            session, caso_id, r.id, dates.ahora().astimezone(LA_PAZ)
        )
    await _observar(session, tipo, item, caso, r, resultado)
    unidad = await session.get(Entidad, r.entidad_id) if r.entidad_id else None
    resultado_r = serializar(
        r, {unidad.id: {"id": str(unidad.id), "nombre": unidad.nombre}} if unidad else {}
    )
    if del_sistema is not None:
        await _corregida(session, del_sistema, user, r, resultado, cumplimiento)
    if pendiente is not None:  # else approving it later would overwrite the person's verdict
        await _corregida(session, pendiente, user, r, resultado, cumplimiento, pendiente=True)
    item_estado, caso_estado = item.estado.value, caso.estado
    if commit:
        await session.commit()
    else:
        await session.flush()
    return {"respuesta": resultado_r, "item_estado": item_estado, "caso_estado": caso_estado}
