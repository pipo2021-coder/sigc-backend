"""Automático con muestreo (spec 2026-11-10): the system user applies every live proposal at
once, one in ten of each type goes to a review sample (always the low-confidence, marked and
failed ones), and a dropping sample switches the type off until a person approves again.

Only five reasons make a proposal wait for a person (`motivo_espera`); a type switched off by its
sample waits too. The analyst corrects from the sample or the ficha.
"""

import logging
import random
import types
import uuid
from collections import Counter
from datetime import date

from sqlalchemy import and_, delete, func, or_, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.audit import audit_bulk
from app.core.context import audit_rows_var, con_propuesta, user_id_var
from app.core.dates import ahora, hoy_la_paz
from app.models import (
    Alerta,
    AprobacionAutomatica,
    Auditoria,
    Caso,
    MuestraRevision,
    Propuesta,
    Respuesta,
    Seguimiento,
    Usuario,
)
from app.models.alerta import NivelAlerta, TipoAlerta
from app.models.aprendizaje import FuenteEtiqueta
from app.models.base import Calidad, Rol
from app.models.propuesta import EstadoPropuesta
from app.services import avances_hdr, carga_simat, reversion, riesgo_caso
from app.services.etiquetas import _guardar, etiquetar_analista
from app.services.precision import UMBRAL
from app.services.propuestas import (
    RESULTADO_PUNTO,
    REVISABLES,
    RevisionError,
    _decidir,
    _otro_de_la_organizacion,
    caso_institucion,
    validar_correccion,
)

log = logging.getLogger("sigc.aprobacion_automatica")
SISTEMA_EMAIL = "sistema@sigc.local"
MUESTREO = 0.1
VENTANA, MINIMO_MUESTRA = 50, 20  # spec decision 3
MOTIVO_APAGADO = "La muestra bajó del 95%"
NADA_QUE_APLICAR = "Nada que aplicar: una persona ya evaluó o no quedan puntos abiertos."
ANTERIORES = ("caso_codice", "clasificacion_caso")  # spec decision 6: a person decides
EVALUACIONES = ("evaluacion_respuesta", "evaluacion_seguimiento")
CONFIANZA_ATENDIDO = 0.85  # an `atendido` below this, or not to the organization, is sampled
CONFIANZA_BAJA = 0.6  # the agents' own threshold
# Normalizer rows: applied with their case, never alone.
COMO_PARTE = frozenset({
    "staging_simat_caso", "staging_simat_seguimiento", "staging_simat_punto",
    "staging_simat_punto_seguimiento",
})  # fmt: skip
# Ministry-wide: no case yet, so the system user acts inside the SIMAT owner (rule 8).
DEL_MINISTERIO = (
    "clasificacion_caso", "caso_codice", "filtro_detector", "organizacion", "actor_posible_persona",
)  # fmt: skip
SOLO_PERSONA = ("filtro_detector",)  # ruling 12/11/2026 (B5-59): the administrator approves
_RNG = random.Random()  # noqa: S311 (sampling for review, not security)
# Same names as the frontend (sigc-frontend src/app/core/nombres.ts); keep both in step.
NOMBRES = {
    "clasificacion_caso": "Clasificación de casos",
    "caso_codice": "Casos nuevos (CÓDICE o carga manual)",
    "asociacion_hdr": "Asociar hoja de ruta",
    "clasificacion_caso_existente": "Clasificación de casos existentes",
    "pliego_caso": "Pliegos sobre un caso",
    "acta_caso": "Actas sobre un caso",
    "reactivacion_caso": "Unir a un caso existente",
    "evaluacion_respuesta": "Evaluación de respuesta",
    "evaluacion_seguimiento": "Evaluación de avance de hoja de ruta",
    "escalado_caso": "Pase a «escalado»",
    "competencia_demanda": "Competencia de un punto",
    "riesgo_caso": "Riesgo",
    "arbol_causas_caso": "Árbol de causas",
    "fusion_bloqueo": "Bloqueos duplicados",
    "evento_medios": "Evento de medios",
    "bloqueo_abc": "Bloqueo de la ABC",
    "levantamiento_abc": "Levantamiento de la ABC",
    "organizacion": "Organizaciones",
    "actor_posible_persona": "Posibles personas",
    "filtro_detector": "Agregar palabras al detector",
}  # by type alone: the agent never changes what the type is called


def texto_apagada(agente: str | None, objeto_tipo: str | None) -> str:
    """The bell and e-mail line of an `aprobacion_apagada` alert."""
    nombre = NOMBRES.get(objeto_tipo, "Otra propuesta")
    return f"Se apagó la aprobación automática de «{nombre}»"


async def id_sistema(session: AsyncSession) -> uuid.UUID | None:
    """The system user's id, without creating it (None: it never acted)."""
    return await session.scalar(
        select(Usuario.id).where(func.lower(Usuario.email) == SISTEMA_EMAIL)
    )


def evaluada_por_persona(evaluacion: dict | None, sistema_id) -> bool:
    """A reply's evaluation in force was a person's: the system never overrides it."""
    ev = evaluacion or {}
    return bool(ev.get("resultado")) and ev.get("usuario_id") != str(sistema_id)


async def usuario_sistema(session: AsyncSession) -> Usuario:
    """The inactive, passwordless "Sistema SIGC" (the seed creates it; tests do not)."""
    u = await session.scalar(select(Usuario).where(func.lower(Usuario.email) == SISTEMA_EMAIL))
    if u is None:
        u = Usuario(email=SISTEMA_EMAIL, nombre="Sistema SIGC", rol=Rol.admin, activo=False)
        session.add(u)
        await session.flush()
    return u


async def motivo_espera(session: AsyncSession, p: Propuesta) -> str | None:
    """Spec decision 2: the only reasons a proposal waits for a person."""
    c = p.contenido or {}
    revision = c.get("revision") or []
    if "salida_invalida" in revision or (
        p.objeto_tipo == "evento_medios" and c.get("evento") is None
    ):
        return "salida_invalida"
    if c.get("falta_documento"):
        return "falta_documento"
    escaneo = c.get("escaneo")
    if (
        p.objeto_tipo == "caso_codice" and c.get("fuente") != "manual"
        and (escaneo is None or escaneo.get("error"))
    ) or (
        p.objeto_tipo in ("caso_codice", "pliego_caso", "acta_caso")
        and {"escaneo_error", "escaneo_vacio"} & set(revision)
    ):  # fmt: skip
        return "sin_escaneo"
    if p.objeto_tipo == "caso_codice" and (
        {"hdr_con_caso", "documento_con_caso", "posible_duplicado"} & set(revision)
        or await _otro_de_la_organizacion(session, p)  # only with no stored mark: inbox cost
    ):  # first: an illegible duplicate still gets its mark (ruling 11/11)
        return "posible_duplicado"
    if "manuscrito_ilegible" in revision:  # OCR and model both failed: a person reads it
        return "manuscrito_ilegible"
    return None


def _aprobable(p: Propuesta) -> bool:
    """False exactly where approving answers 409/422 up front (`propuestas._revisar`, and
    `carga_codice.cargar_caso_codice` without a detection or for a response)."""
    c = p.contenido or {}
    return not (
        c.get("falta_documento")
        or "respuesta_sin_caso" in (c.get("revision") or ())
        or (
            p.objeto_tipo == "caso_codice"
            and (not c.get("deteccion") or (c.get("fuente") != "manual" and "escaneo" not in c))
        )
    )


async def por_que_espera(
    session: AsyncSession, p: Propuesta, apagados: dict | None = None
) -> dict | None:
    """B1-06: why a live proposal waits for a person, for the inbox (None: it does not wait).
    `apagados` caches the switch per (agente, objeto_tipo) across one listing."""
    if p.historica or p.estado not in REVISABLES:
        return None
    c = p.contenido or {}
    clave, apagados = (p.agente, p.objeto_tipo), {} if apagados is None else apagados
    if clave not in apagados:
        apagados[clave] = await apagado(session, *clave)
    detalle = None
    if "fallo_aplicar" in (c.get("revision") or ()):
        codigo, motivo = "fallo_aplicar", c.get("fallo_aplicar_motivo")
        # B1-23: an exception's class name says nothing to a person
        detalle = motivo if isinstance(motivo, str) and " " in motivo.strip() else None
    elif apagados[clave]:
        codigo = "apagado"
    elif c.get("fuera_competencia"):
        codigo = "fuera_competencia"
    elif c.get("anterior"):
        codigo = "anterior"
    elif "respuesta_sin_caso" in (c.get("revision") or ()):  # parked: a person picks the case
        codigo = "sin_caso"
    else:
        codigo = await motivo_espera(session, p)
        if codigo == "falta_documento":
            detalle = c.get("nur")
        sin_escaneo_codice = codigo == "sin_escaneo" and c.get("fuente") != "manual"
        if (
            p.objeto_tipo == "caso_codice" and not c.get("deteccion")
            and codigo not in ("salida_invalida", "falta_documento") and not sin_escaneo_codice
        ):  # fmt: skip
            codigo = "sin_deteccion"  # an unread manual upload, or no detection at all
        if codigo is None and p.confianza is not None and p.confianza < CONFIANZA_BAJA:
            codigo = "confianza_baja"
    if codigo is None:
        return None
    return {"codigo": codigo, "aprobar": _aprobable(p), "detalle": detalle}


def prioridad(p: Propuesta) -> str | None:
    """Why an applied proposal always goes to the sample (None: only by chance)."""
    c = p.contenido or {}
    revision = c.get("revision") or []
    if "fallo_aplicar" in revision:
        return "fallo_aplicar"
    baja = p.confianza is not None and p.confianza < CONFIANZA_BAJA
    if baja or (
        p.objeto_tipo in EVALUACIONES
        and any(x.get("estado") == "atendido" for x in c.get("puntos") or ())
        and ((p.confianza or 0) < CONFIANZA_ATENDIDO or c.get("destinatario") != "organizacion")
    ):
        return "confianza_baja"
    return "revision" if revision else None


def _marcar(p: Propuesta, marca: str, **extra) -> None:
    revision = (p.contenido or {}).get("revision") or []
    if marca not in revision:  # a retry adds no second mark
        revision = [*revision, marca]
    p.contenido = {**(p.contenido or {}), "revision": revision, **extra}


async def _muestrear(session: AsyncSession, p: Propuesta, usuario_id: uuid.UUID) -> None:
    """One sample row per proposal, even across retries; audited by hand (Core insert, rule 5)."""
    nueva = await session.scalar(
        insert(MuestraRevision)
        .values(propuesta_id=p.id)
        .on_conflict_do_nothing()
        .returning(MuestraRevision.propuesta_id)
    )
    if nueva is not None:
        session.add(
            Auditoria(
                usuario_id=usuario_id, accion="crear", objeto_tipo="muestra_revision",
                objeto_id=str(p.id), despues={"propuesta_id": str(p.id)},
            )
        )  # fmt: skip


async def _sin_validar(session: AsyncSession, filas: list[Auditoria]) -> None:
    """What the system wrote stays `original` until a person validates it (spec objective 1):
    each record goes back to its calidad before the first row of this application."""
    previa: dict[tuple, str | None] = {}
    for f in filas:
        if f.accion in ("crear", "actualizar"):
            antes = Calidad.original if f.accion == "crear" else (f.antes or {}).get("calidad")
            previa.setdefault((f.objeto_tipo, f.objeto_id), antes)
    for (tabla, objeto_id), antes in previa.items():
        modelo = reversion._MODELOS.get(tabla)
        if modelo is None or "calidad" not in modelo.__table__.columns:
            continue
        (pk,) = modelo.__mapper__.primary_key
        obj = await session.get(modelo, reversion._valor(pk, objeto_id))
        if obj is not None and obj.calidad == Calidad.validado:
            obj.calidad = Calidad(antes or Calidad.original)


async def validar_aplicado(session: AsyncSession, p: Propuesta, analista: Usuario) -> int:
    """Rule 7: an analyst's go-ahead validates every record the system's approval of `p` created
    or changed, as a plain `calidad` update audited under the analyst. Returns how many."""
    claves = dict.fromkeys(
        (f.objeto_tipo, f.objeto_id)
        for f in await reversion.filas_de(session, p) or []
        if f.accion in ("crear", "actualizar")
    )
    token = user_id_var.set(analista.id)
    try:
        n = 0
        for tabla, objeto_id in claves:
            modelo = reversion._MODELOS.get(tabla)
            if modelo is None or "calidad" not in modelo.__table__.columns:
                continue
            (pk,) = modelo.__mapper__.primary_key
            obj = await session.get(modelo, reversion._valor(pk, objeto_id))
            if obj is not None and obj.calidad != Calidad.validado:
                obj.calidad, n = Calidad.validado, n + 1
        await session.flush()  # audited here, while the analyst is the user
        return n
    finally:
        user_id_var.reset(token)


def _cumplimiento(promesa: dict | None, satisface: bool) -> dict | None:
    """A dated promise still ahead becomes a watched commitment; else `satisface` is on the spot."""
    try:
        vigente = date.fromisoformat(promesa["fecha"]) >= hoy_la_paz() and bool(
            promesa["texto"].strip()
        )
    except (KeyError, TypeError, ValueError, AttributeError):
        vigente = False
    if vigente:
        return {"tipo": "pendiente", "texto": promesa["texto"], "fecha_limite": promesa["fecha"]}
    return {"tipo": "en_el_acto"} if satisface else None


async def _plan_evaluacion(session: AsyncSession, p: Propuesta) -> dict | None:
    """The correction that applies the verdict point by point ({}: as proposed), or None:
    nothing to apply."""
    c = p.contenido or {}
    sistema = await id_sistema(session)
    if p.objeto_tipo == "evaluacion_respuesta":
        # fresh: an analyst may have evaluated it while the model was reading
        r = await session.get(Respuesta, p.objeto_id, populate_existing=True)
        if r is None or evaluada_por_persona(r.evaluacion, sistema):
            return None
        if c.get("resultado") != "satisface":
            return {}  # as proposed: _evaluar_respuesta watches a parcial's promise itself
        return {"resultado": "satisface", "cumplimiento": _cumplimiento(c.get("promesa"), True)}
    abiertos = {
        x.get("demanda_id") or x.get("compromiso_id")
        for x in await avances_hdr.puntos_abiertos(session, uuid.UUID(c["caso_id"]))
    }
    # Converted already (by the system, or since re-evaluated by a person): never again.
    hechos = set(c.get("aplicados") or {}) | {
        str(d or k)
        for d, k in await session.execute(
            select(Respuesta.demanda_id, Respuesta.compromiso_id).where(
                Respuesta.evaluacion["propuesta_id"].astext == str(p.id)
            )
        )
    }
    puntos = []
    for x in c.get("puntos") or ():
        clave = "demanda_id" if x.get("demanda_id") else "compromiso_id"
        item = x.get(clave)
        if x.get("estado") == "no_trata" or item in hechos or item not in abiertos:
            continue
        punto = {clave: item, "resultado": RESULTADO_PUNTO.get(x["estado"], "no_satisface")}
        if punto["resultado"] == "satisface" and x.get("compromiso_acta_id"):
            # E12: the acta's own commitment fulfils it (no promise, no duplicate commitment)
            punto["cumplimiento"] = {"tipo": "acta", "compromiso_id": x["compromiso_acta_id"]}
        elif punto["resultado"] != "no_satisface":
            cump = _cumplimiento(x.get("promesa"), punto["resultado"] == "satisface")
            if cump:
                punto["cumplimiento"] = cump
        puntos.append(punto)
    return {"puntos": puntos} if puntos else None


async def _como_sistema(session: AsyncSession, sistema: Usuario, p: Propuesta):
    """The system user acting inside the proposal's institution (rule 8): it belongs to none, and
    `filtrar_casos`, `cargar_caso` and `registrar_evento` scope by the user's."""
    if p.objeto_tipo in DEL_MINISTERIO:
        institucion = await carga_simat.institucion_simat(session)
    elif (p.contenido or {}).get("institucion_id"):  # medios, abc, fusión: no case yet
        institucion = uuid.UUID(p.contenido["institucion_id"])
    else:
        institucion = await caso_institucion(session, p)
    return types.SimpleNamespace(
        id=sistema.id, rol=sistema.rol, email=sistema.email, nombre=sistema.nombre,
        entidad_id=None, institucion_id=institucion,
    )  # fmt: skip


async def _anotar_aplicados(session: AsyncSession, p: Propuesta) -> None:
    """{item id: converted response id} of a seguimiento's points, for the ficha and reruns."""
    seg = await session.get(Seguimiento, p.objeto_id)
    filas = await session.execute(
        select(Respuesta.id, Respuesta.demanda_id, Respuesta.compromiso_id).where(
            Respuesta.documento_id == seg.documento_id,
            Respuesta.evaluacion["propuesta_id"].astext == str(p.id),
        )
    )
    p.contenido = {
        **p.contenido,
        "aplicados": {str(d or k): str(i) for i, d, k in filas},
    }


async def _nada_que_aplicar(session: AsyncSession, p: Propuesta) -> None:
    """The system rejects it as a person's rejection would, without `_decidir` (that also
    applies) and without a label (it says nothing about the agent): an open
    `respuesta_incompleta` closes unless a person judged the reply incomplete, and an
    unreviewed sample row goes, so it never counts against the type (as `_anular_caso` does)."""
    from app.services import escalamiento  # noqa: PLC0415 (escalamiento imports this module)

    sistema = await usuario_sistema(session)
    token = user_id_var.set(sistema.id)  # audited as the system
    try:
        if p.objeto_tipo == "evaluacion_respuesta":
            await escalamiento.cerrar_incompleta(
                session, p.objeto_id, p.contenido["caso_id"], ahora()
            )
        await session.execute(
            delete(MuestraRevision).where(
                MuestraRevision.propuesta_id == p.id, ~MuestraRevision.revisada
            )
        )
        p.estado, p.motivo = EstadoPropuesta.rechazada, NADA_QUE_APLICAR
        p.revisor_id, p.revisado_at = sistema.id, ahora()
        await session.flush()
    finally:
        user_id_var.reset(token)


async def intentar(session: AsyncSession, p: Propuesta, rng: random.Random = _RNG) -> bool:
    """Applies a live proposal at once as the system user, unless its type is switched off or it
    has a `motivo_espera`; one in ten, and every `prioridad` one, goes to the sample.

    Runs inside the agent's transaction, after the flush; a failure leaves it `requiere_revision`
    with a `fallo_aplicar` mark, in the sample."""
    if p.historica or p.estado not in REVISABLES or p.objeto_tipo in COMO_PARTE:
        return False
    if p.objeto_tipo in SOLO_PERSONA:
        return False
    if (p.contenido or {}).get("fuera_competencia"):  # another ministry's: only a person decides
        return False
    if (p.contenido or {}).get("anterior"):  # spec decision 6: from before automatic mode
        return False
    if await apagado(session, p.agente, p.objeto_tipo):
        return False
    espera = await motivo_espera(session, p)
    if espera == "posible_duplicado":  # an analyst decides beside the organization's other case
        _marcar(p, espera)
        p.estado = EstadoPropuesta.requiere_revision
        await session.flush()
    if espera:
        return False
    correccion = None
    if p.objeto_tipo in EVALUACIONES:
        correccion = await _plan_evaluacion(session, p)
        if correccion is None:  # B1-20: closed, not left waiting with nothing to decide
            await _nada_que_aplicar(session, p)
            return False
        correccion = correccion or None  # {}: applies as proposed
    if p.objeto_tipo == "riesgo_caso" and await riesgo_caso.no_sube(session, p):
        _marcar(p, "no_sube")  # lower than a person's level: applies, and always reviewed
    filas: list[Auditoria] = []
    with con_propuesta(p.id):
        try:
            async with session.begin_nested():
                sistema = await usuario_sistema(session)
                token_u = user_id_var.set(sistema.id)
                try:
                    token_f = audit_rows_var.set(filas)
                    try:
                        actor = await _como_sistema(session, sistema, p)
                        if correccion is not None:  # same trust boundary as an analyst's
                            correccion = validar_correccion(p.objeto_tipo, correccion)
                        await _decidir(session, p, actor, EstadoPropuesta.aprobada, correccion)
                        p.aprobada_por_sistema = True
                        if p.objeto_tipo == "evaluacion_seguimiento":
                            await _anotar_aplicados(session, p)
                        await session.flush()
                        await _sin_validar(session, filas)
                        await session.flush()
                    finally:
                        audit_rows_var.reset(token_f)  # the sample row is not undone by a revert
                    session.add(
                        Auditoria(
                            usuario_id=sistema.id,
                            accion=reversion.MARCA,
                            objeto_tipo="propuesta",
                            objeto_id=str(p.id),
                            despues={
                                "aprobada_por_sistema": p.aprobada_por_sistema,
                                "auditoria": [str(f.id) for f in filas],
                            },
                        )
                    )
                    if rng.random() < MUESTREO or prioridad(p):
                        await _muestrear(session, p, sistema.id)
                    await session.flush()
                finally:
                    user_id_var.reset(token_u)
        except Exception as e:
            await session.refresh(p)
            log.warning("aplicación automática fallida; queda para revisión", exc_info=True)
            # B1-23: CargaError carries a message for the analyst; other raw text may carry data
            motivo = getattr(e, "detail", None) or (
                str(e) if isinstance(e, carga_simat.CargaError) else type(e).__name__
            )
            _marcar(p, "fallo_aplicar", fallo_aplicar_motivo=motivo)
            p.estado = EstadoPropuesta.requiere_revision
            sistema = await usuario_sistema(session)  # its creation may have been rolled back
            token_u = user_id_var.set(sistema.id)
            try:
                await _muestrear(session, p, sistema.id)
                await session.flush()
            finally:
                user_id_var.reset(token_u)
            return False
        log.info("propuesta aprobada por el sistema")
    return True


async def aplicar_pendientes(session: AsyncSession, *, contar: bool = False) -> dict[str, int]:
    """Run once by hand (`scripts.aplicar_anteriores`): `intentar` over every live proposal still
    waiting from before automatic mode. Case creation (`ANTERIORES`) gets the `anterior` mark
    (migration 0077 sets it too) and stays for a person, as does whatever `intentar` leaves.
    Commits each proposal on its own; `contar` writes nothing."""
    filas = (
        await session.execute(
            select(Propuesta.id, Propuesta.objeto_tipo)
            .where(
                Propuesta.estado.in_(REVISABLES),
                Propuesta.historica.is_(False),
                Propuesta.objeto_tipo.not_in(COMO_PARTE),
            )
            .order_by(Propuesta.created_at)
        )
    ).all()
    if contar:
        por_tipo = Counter(tipo for _, tipo in filas)
        for tipo, n in sorted(por_tipo.items()):
            print({tipo: n})
        return {"candidatas": len(filas), "anteriores": sum(por_tipo[t] for t in ANTERIORES)}
    res = {"aplicadas": 0, "esperan": 0, "anteriores": 0, "fallidas": 0, "cerradas": 0}
    for pid, tipo in filas:
        try:
            p = await session.get(Propuesta, pid, with_for_update=True, populate_existing=True)
            if tipo in ANTERIORES:
                if not (p.contenido or {}).get("anterior"):
                    p.contenido = {**(p.contenido or {}), "anterior": True}
                res["anteriores"] += 1
            elif await intentar(session, p):
                res["aplicadas"] += 1
            elif p.estado == EstadoPropuesta.requiere_revision and "fallo_aplicar" in (
                (p.contenido or {}).get("revision") or ()
            ):
                res["fallidas"] += 1
            elif p.estado == EstadoPropuesta.rechazada:  # B1-20: nothing to apply, closed
                res["cerradas"] += 1
            else:
                res["esperan"] += 1
            await session.commit()
        except Exception:  # one proposal never costs the others
            await session.rollback()
            res["fallidas"] += 1
            with con_propuesta(pid):
                log.exception("aplicar_pendientes: fallida; sigue esperando, sin cambios")
    return res


async def apagado(session: AsyncSession, agente: str, objeto_tipo: str) -> bool:
    """On by default: only an explicit row with `activa` false is off."""
    return (
        await session.scalar(
            select(AprobacionAutomatica.activa).where(
                AprobacionAutomatica.agente == agente,
                AprobacionAutomatica.objeto_tipo == objeto_tipo,
            )
        )
    ) is False


async def encender(session: AsyncSession, agente: str, objeto_tipo: str, admin: Usuario) -> None:
    if admin.rol != Rol.admin:
        raise RevisionError(403, "Solo el administrador enciende la aprobación automática.")
    fila = await session.get(AprobacionAutomatica, (agente, objeto_tipo), with_for_update=True)
    if fila is None:
        fila = AprobacionAutomatica(agente=agente, objeto_tipo=objeto_tipo)
        session.add(fila)
    fila.activa, fila.encendida_por, fila.encendida_at = True, admin.id, ahora()
    fila.apagada_motivo = None
    await session.flush()


async def apagar(
    session: AsyncSession,
    agente: str,
    objeto_tipo: str,
    motivo: str,
    usuario: Usuario | None = None,
) -> None:
    """Back to manual approval; `usuario` None means the system switched it off."""
    if usuario is not None and usuario.rol != Rol.admin:
        raise RevisionError(403, "Solo el administrador apaga la aprobación automática.")
    fila = await session.get(AprobacionAutomatica, (agente, objeto_tipo), with_for_update=True)
    if fila is None:
        fila = AprobacionAutomatica(agente=agente, objeto_tipo=objeto_tipo)
        session.add(fila)
    elif not fila.activa:
        return
    fila.activa, fila.apagada_motivo = False, motivo
    await session.flush()


async def _cerrar_muestra(
    session: AsyncSession, m: MuestraRevision, acierto: bool, analista: Usuario
) -> None:
    m.revisada, m.acierto = True, acierto
    m.revisor_id, m.revisada_at = analista.id, ahora()
    await session.flush()


async def revisar_muestra(
    session: AsyncSession,
    propuesta_id: uuid.UUID,
    acierto: bool,
    analista: Usuario,
    motivo: str | None = None,
) -> dict:
    """An analyst's verdict on a sampled proposal. A wrong one is reverted when it can be; when
    it cannot, it still closes and counts as an error (the detail says where to fix). No commit."""
    m = await session.get(MuestraRevision, propuesta_id, with_for_update=True)
    if m is None:
        raise RevisionError(404, "La propuesta no está en la muestra.")
    if m.revisada:
        raise RevisionError(409, "Esta muestra ya fue revisada.")
    p = await session.get(Propuesta, propuesta_id, with_for_update=True, populate_existing=True)
    await reversion.no_cerrado(session, p)  # B2-08: either verdict validates or undoes on the case
    agente, objeto_tipo = p.agente, p.objeto_tipo
    revertida, detalle = False, None
    if p.estado in REVISABLES and "fallo_aplicar" in (p.contenido or {}).get("revision", []):
        raise RevisionError(409, "No se pudo aplicar: decídala en Validación.")
    if p.estado != EstadoPropuesta.aprobada or not p.aprobada_por_sistema:
        acierto = False  # reverted elsewhere already: it was wrong, nothing left to undo
        revertida = p.estado == EstadoPropuesta.rechazada
    elif not acierto:
        try:
            async with session.begin_nested():  # a refused revert leaves no partial writes
                await reversion.revertir(
                    session, p, analista, motivo or "Incorrecta en la muestra."
                )
            revertida = True
            # The sample counts toward the type's precision (spec decision 3).
            await _guardar(session, p, FuenteEtiqueta.analista, False, {"muestra": True})
        except RevisionError as e:
            if e.status_code != 409:
                raise
            detalle = e.detail
            await session.refresh(p)
            await _guardar(
                session, p, FuenteEtiqueta.analista, False,
                {"muestra": True, "no_revertida": detalle},
            )  # fmt: skip
    else:
        await _guardar(session, p, FuenteEtiqueta.analista, True, {"muestra": True})
        await validar_aplicado(session, p, analista)
        if p.objeto_tipo == "caso_codice":
            await confirmar(session, p, analista)
    await _cerrar_muestra(session, m, acierto, analista)
    apagado = texto_apagada(agente, objeto_tipo) if await evaluar_apagado(
        session, agente, objeto_tipo
    ) else None  # fmt: skip
    return {"acierto": acierto, "revertida": revertida, "detalle": detalle, "apagado": apagado}


CONFIRMABLES = ("riesgo_caso", "arbol_causas_caso", "competencia_demanda")
CONFIRMAR_APLICADO = "confirmar_aplicado"


def confirmacion(p: Propuesta) -> tuple:
    """The `where` of a person's confirmation of what the system applied (its audit row)."""
    return (
        Auditoria.accion == CONFIRMAR_APLICADO,
        Auditoria.objeto_tipo == "propuesta",
        Auditoria.objeto_id == str(p.id),
    )


async def confirmada(session: AsyncSession, p: Propuesta) -> bool:
    return bool(await session.scalar(select(Auditoria.id).where(*confirmacion(p)).limit(1)))


async def _arbol_vigente(session: AsyncSession, p: Propuesta) -> bool:
    """An older tree stays `aprobada` after «Generar de nuevo»: only the case's own is in force."""
    caso = await session.get(Caso, p.objeto_id)
    return bool(caso and (caso.arbol_causas or {}).get("propuesta_id") == str(p.id))


async def confirmar_aplicado(session: AsyncSession, p: Propuesta, analista: Usuario) -> None:
    """A person's go-ahead on a risk level, cause tree or assigned unit the system applied: it
    stays `aprobada` by the system, is labelled right, closes its pending sample, and the audit
    row says who validated it. No commit."""
    # one at once, and decided on the locked fresh row (not a stale copy)
    p = await session.get(Propuesta, p.id, with_for_update=True, populate_existing=True)
    if p is None:
        raise RevisionError(409, "La propuesta no está aplicada.")
    if p.objeto_tipo not in CONFIRMABLES:
        raise RevisionError(409, "Este tipo de propuesta no se confirma.")
    await reversion.no_cerrado(session, p)  # a closed case is read-only (B2-08)
    if p.estado in (*REVISABLES, EstadoPropuesta.rechazada, EstadoPropuesta.reemplazada) or (
        p.objeto_tipo == "arbol_causas_caso" and not await _arbol_vigente(session, p)
    ):
        raise RevisionError(409, "La propuesta no está aplicada.")
    if (
        not p.aprobada_por_sistema
        or p.estado != EstadoPropuesta.aprobada
        or (await confirmada(session, p))
    ):  # a person already decided or confirmed it
        raise RevisionError(409, "Ya fue validado.")
    await _guardar(session, p, FuenteEtiqueta.analista, True, {"confirmada": True})
    m = await session.get(MuestraRevision, p.id, with_for_update=True)
    if m is not None and not m.revisada:
        await _cerrar_muestra(session, m, True, analista)
    await evaluar_apagado(session, p.agente, p.objeto_tipo)
    session.add(
        Auditoria(
            usuario_id=analista.id, accion=CONFIRMAR_APLICADO, objeto_tipo="propuesta",
            objeto_id=str(p.id), despues={"objeto_tipo": p.objeto_tipo},
        )
    )  # fmt: skip
    await session.flush()


async def corregir_aplicado(
    session: AsyncSession, p: Propuesta, analista: Usuario, motivo: str,
    correccion: dict | None = None,
) -> None:  # fmt: skip
    """A person replaced what the system applied (a unit reassigned, a tree edited from the
    ficha): it turns `corregida`, is labelled wrong and answers its pending sample wrong, as
    Validación would. `correccion` only when it is an answer the agent gives (the tree's, already
    validated and applied by the caller); a unit is not: what the person chose is in `motivo`.
    No commit."""
    with con_propuesta(p.id):
        p.correccion, p.estado, p.motivo = correccion, EstadoPropuesta.corregida, motivo
        p.revisor_id, p.revisado_at = analista.id, ahora()
        await session.flush()
        await etiquetar_analista(session, p)
        m = await session.get(MuestraRevision, p.id, with_for_update=True)
        if m is not None and not m.revisada:
            await _cerrar_muestra(session, m, False, analista)
        await evaluar_apagado(session, p.agente, p.objeto_tipo)


def _iso(d):
    return d.isoformat() if d else None


async def validado_por(session: AsyncSession, p: Propuesta | None) -> tuple[str | None, str | None]:
    """Name and date of the person who validated what a proposal put in force (None: nobody):
    their confirmation (or later Corregir riesgo), a sample they judged right, or their decision."""
    if p is None or p.estado not in (EstadoPropuesta.aprobada, EstadoPropuesta.corregida):
        return None, None
    fila = (
        await session.execute(
            select(Usuario.nombre, Auditoria.fecha)
            .join(Usuario, Usuario.id == Auditoria.usuario_id)
            .where(
                or_(
                    and_(*confirmacion(p)),
                    # a later Corregir riesgo on a decided one: the level in force is theirs
                    and_(
                        Auditoria.accion == "corregir_riesgo",
                        Auditoria.objeto_tipo == "caso",
                        Auditoria.objeto_id == str(p.objeto_id),
                        Auditoria.despues["propuesta_id"].astext == str(p.id),
                    ),
                )
            )
            .order_by(Auditoria.fecha.desc())
            .limit(1)
        )
    ).first()
    if fila:
        return fila.nombre, _iso(fila.fecha)
    if p.estado == EstadoPropuesta.aprobada:  # judged right in the sample: validated too
        muestra = (
            await session.execute(
                select(Usuario.nombre, MuestraRevision.revisada_at)
                .join(Usuario, Usuario.id == MuestraRevision.revisor_id)
                .where(
                    MuestraRevision.propuesta_id == p.id,
                    MuestraRevision.revisada,
                    MuestraRevision.acierto.is_(True),
                    func.lower(Usuario.email) != SISTEMA_EMAIL,
                )
            )
        ).first()
        if muestra:
            return muestra.nombre, _iso(muestra.revisada_at)
    nombre = p.revisor_id and await session.scalar(
        select(Usuario.nombre).where(
            Usuario.id == p.revisor_id, func.lower(Usuario.email) != SISTEMA_EMAIL
        )
    )
    return (nombre, _iso(p.revisado_at)) if nombre else (None, None)


async def confirmar(session: AsyncSession, p: Propuesta, analista: Usuario) -> None:
    """An analyst's go-ahead on something the system created. A case reaches the SIMAT without
    waiting (spec B.6): kept as an audit row on the case, read by sync_simat. A press or ABC fact
    is labelled right and closes its pending sample. A risk, tree or unit: `confirmar_aplicado`.
    No commit."""
    if p.objeto_tipo in CONFIRMABLES:
        await confirmar_aplicado(session, p, analista)
        return
    # B3-34: a merge or an ABC lift the system applied on a blockade is confirmed the same way.
    hecho = p.objeto_tipo in (
        "evento_medios", "bloqueo_abc", "fusion_bloqueo", "levantamiento_abc"
    )  # fmt: skip
    if (hecho or p.objeto_tipo == "caso_codice") and p.aprobada_por_sistema:
        # one at once, on the locked fresh row; then the case it filed under (B2-08)
        p = await session.get(Propuesta, p.id, with_for_update=True, populate_existing=True)
        await reversion.no_cerrado(session, p)
    if hecho and p.aprobada_por_sistema and p.estado == EstadoPropuesta.aprobada:
        await _guardar(session, p, FuenteEtiqueta.analista, True, {"confirmada": True})
        await validar_aplicado(session, p, analista)
        m = await session.get(MuestraRevision, p.id, with_for_update=True)
        if m is not None and not m.revisada:
            await _cerrar_muestra(session, m, True, analista)
        await evaluar_apagado(session, p.agente, p.objeto_tipo)
        return
    if not (p.objeto_tipo == "caso_codice" and p.aprobada_por_sistema
            and p.estado == EstadoPropuesta.aprobada):  # fmt: skip
        raise RevisionError(
            409,
            "Solo se confirma un caso, un hecho de prensa o un bloqueo de la ABC creados "
            "por el sistema.",
        )
    caso_id = reversion.caso_creado(await reversion.filas_de(session, p) or [])
    if caso_id is None or await session.get(Caso, caso_id) is None:
        raise RevisionError(409, "El caso ya no existe.")
    await validar_aplicado(session, p, analista)
    if await session.scalar(
        select(Auditoria.id).where(
            Auditoria.objeto_tipo == "caso",
            Auditoria.objeto_id == str(caso_id),
            Auditoria.accion == reversion.CONFIRMAR,
        )
    ):
        return  # already confirmed
    session.add(
        Auditoria(
            usuario_id=analista.id, accion=reversion.CONFIRMAR, objeto_tipo="caso",
            objeto_id=str(caso_id), despues={"propuesta_id": str(p.id)},
        )
    )  # fmt: skip
    await session.flush()


async def revertir_manual(
    session: AsyncSession, p: Propuesta, analista: Usuario, motivo: str
) -> None:
    """An analyst's own revert counts as an error of the type (spec section 2); no commit."""
    await reversion.revertir(session, p, analista, motivo)
    await _guardar(session, p, FuenteEtiqueta.analista, False, {"revertida": True})
    m = await session.get(MuestraRevision, p.id, with_for_update=True)
    if m is not None and m.acierto is not False:  # pending, or confirmed right and now undone
        m.revisada, m.acierto = True, False
        m.revisor_id, m.revisada_at = analista.id, ahora()
        await session.flush()
    await evaluar_apagado(session, p.agente, p.objeto_tipo)


async def evaluar_apagado(session: AsyncSession, agente: str, objeto_tipo: str) -> bool:
    """Switches the type off when the last 50 reviewed since it was switched on fall below 95%."""
    fila = await session.get(AprobacionAutomatica, (agente, objeto_tipo))
    if fila is not None and not fila.activa:
        return False
    aciertos = await ventana_muestra(session, agente, objeto_tipo, fila)
    if len(aciertos) < MINIMO_MUESTRA or sum(aciertos) / len(aciertos) >= UMBRAL:
        return False
    await _apagado_por_sistema(session, agente, objeto_tipo, MOTIVO_APAGADO)
    return True


async def ventana_muestra(
    session: AsyncSession, agente: str, objeto_tipo: str, fila: AprobacionAutomatica | None
) -> list[bool]:
    """The verdicts the switch-off rule reads (B5-64: Aprendizaje shows this same window)."""
    # no row: the type has been on since the start, so every reviewed sample counts
    desde = fila.encendida_at if fila is not None else None
    return list(
        await session.scalars(
            select(MuestraRevision.acierto)
            .join(Propuesta, Propuesta.id == MuestraRevision.propuesta_id)
            .where(
                Propuesta.agente == agente,
                Propuesta.objeto_tipo == objeto_tipo,
                MuestraRevision.revisada,
                *([MuestraRevision.revisada_at >= desde] if desde else []),  # this period only
            )
            .order_by(MuestraRevision.revisada_at.desc())
            .limit(VENTANA)
        )
    )


async def _apagado_por_sistema(
    session: AsyncSession, agente: str, objeto_tipo: str, motivo: str
) -> None:
    token = user_id_var.set((await usuario_sistema(session)).id)  # audited as the system
    try:
        await apagar(session, agente, objeto_tipo, motivo)
        await _avisar_admins(session, agente, objeto_tipo, motivo)
        await session.flush()
    finally:
        user_id_var.reset(token)


async def _avisar_admins(session: AsyncSession, agente: str, objeto_tipo: str, motivo: str) -> None:
    admins = await session.scalars(select(Usuario).where(Usuario.activo, Usuario.rol == Rol.admin))
    alerta = insert(Alerta).values(
        tipo=TipoAlerta.aprobacion_apagada,
        nivel=NivelAlerta.advertencia,
        objeto_tipo="aprobacion_automatica",
        # shortcut: global switch (decision 9), so one alert per type for every admin.
        objeto_id=uuid.uuid5(uuid.NAMESPACE_URL, f"sigc:aprobacion:{agente}:{objeto_tipo}"),
        destinatarios=[
            {
                "usuario_id": str(u.id),
                "email": u.email,
                "nombre": u.nombre,
                "agente": agente,
                "objeto_tipo": objeto_tipo,
                "motivo": motivo,
            }
            for u in admins
        ],  # fmt: skip
    )
    # Reused per type: a new switch-off shows as new and is sent again.
    await session.execute(
        alerta.on_conflict_do_update(
            index_elements=["objeto_id", "tipo"],
            set_={
                "destinatarios": alerta.excluded.destinatarios,
                "created_at": ahora(),
                "enviada_at": None,
                "leida_at": None,
                "leida_por": [],
            },
        )
    )
    audit_bulk(session, "alerta", {"aprobacion_apagada": f"{agente}/{objeto_tipo}"})
