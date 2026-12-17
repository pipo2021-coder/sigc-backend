"""ABC transitabilidad: reads 'no transitable por conflictos sociales' reports, confirms the
blockades they match and flags the rest (proposals: see proponer_*). Read-only on the service."""

import json
import logging
import math
import os
import uuid
from datetime import UTC, datetime, timedelta

from geoalchemy2 import WKTElement
from geoalchemy2.types import Geography
from pydantic import ValidationError
from sqlalchemy import and_, cast, delete, func, or_, select
from sqlalchemy.dialects.postgresql import ARRAY, array
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.types import Text

from app.core.context import user_id_var
from app.core.dates import LA_PAZ, ahora, hoy_la_paz
from app.integrations.abc import cliente
from app.integrations.abc.cliente import AbcError
from app.models import Alerta, Caso, Evento, MuestraRevision, Municipio, Propuesta, Usuario
from app.models.abc import ReporteAbc
from app.models.alerta import NivelAlerta, TipoAlerta
from app.models.base import Origen, Rol
from app.models.evento import EstadoEvento
from app.models.propuesta import EstadoPropuesta
from app.schemas.seguimiento import EventoIn
from app.services import riesgo_cola
from app.services.bloqueos import (
    RADIO_FUSION_M,
    TIPO,
    completar_municipio,
    municipio_de_punto,
    reabrir,
    ubicar_evento,
    vista,
)
from app.services.carga_simat import institucion_simat
from app.services.medios import AplicarError, _crear_caso, vincular
from app.services.red_vial import ubicar
from app.services.riesgo import recalcular_riesgo
from app.services.seguimiento import editar_evento, registrar_evento

log = logging.getLogger(__name__)

FUENTE = "https://transitabilidad.abc.gob.bo"
DIAS_LEVANTADO = 2
OBJETO_BLOQUEO = "bloqueo_abc"
OBJETO_LEVANTAMIENTO = "levantamiento_abc"
LOCK_ABC = 4_200_131  # ..121 is the case classifier's
MAX_EDAD_S = 1800
ABSENCIA_MIN = timedelta(minutes=15)  # one glitchy payload is not a lift


_REVISABLES = (EstadoPropuesta.pendiente, EstadoPropuesta.requiere_revision)
AGENTE = "abc"
PROMPT = "sin_prompt"  # deterministic agent: no LLM, so no prompt version


def _embedder():
    from app.agents.normalizer.__main__ import build_embedder  # noqa: PLC0415

    return build_embedder()


async def _municipio(session: AsyncSession, r: ReporteAbc) -> str | None:
    return await municipio_de_punto(session, r.lon, r.lat)


async def proponer_bloqueo(session: AsyncSession, r: ReporteAbc, ahora_: datetime):
    """One pending proposal per unmatched report, plus an alert to the owner's analysts."""
    previa = r.propuesta_id and await session.get(Propuesta, r.propuesta_id)
    if previa is not None and previa.estado in _REVISABLES:
        return None
    institucion = await institucion_simat(session)
    if institucion is None:
        log.warning("abc: no existe la institución dueña; no se propone el bloqueo")
        return None
    ine = await _municipio(session, r)
    tramo = f"{r.inicio_seccion} – {r.fin_seccion}"
    resumen = f"Bloqueo reportado por la ABC en Ruta {r.ruta or 'sin identificar'}, {tramo}"
    p = Propuesta(
        agente=AGENTE, version_prompt=PROMPT, objeto_tipo=OBJETO_BLOQUEO, objeto_id=uuid.uuid4(),
        contenido={
            "institucion_id": str(institucion), "reporte_id": str(r.id),
            "id_registro": r.id_registro,
            "evento": {
                "tipo_evento": TIPO, "estado": "activo", "inicio": r.fecha_registro.isoformat(),
                "municipio_ine": ine, "ruta": r.ruta, "lat": r.lat, "lon": r.lon,
            },
            "descripcion": r.descripcion, "tramo": tramo, "resumen": resumen,
            "caso_sugerido": await vincular(session, institucion, ine, None, resumen, _embedder()),
            "motivo": "Reporte de la ABC sin un bloqueo registrado que coincida",
        },
        justificacion=resumen, estado=EstadoPropuesta.pendiente,
    )  # fmt: skip
    session.add(p)
    await session.flush()
    r.propuesta_id = p.id
    from app.services import aprobacion_automatica  # noqa: PLC0415  (cycle via propuestas)

    await aprobacion_automatica.intentar(session, p)
    analistas = await session.scalars(
        select(Usuario).where(
            Usuario.activo, Usuario.rol == Rol.analista, Usuario.institucion_id == institucion
        )
    )
    destinatarios = [
        {"usuario_id": str(u.id), "email": u.email, "nombre": u.nombre} for u in analistas
    ]
    if destinatarios:
        session.add(
            Alerta(
                tipo=TipoAlerta.bloqueo_abc, nivel=NivelAlerta.advertencia,
                objeto_tipo="propuesta", objeto_id=p.id, destinatarios=destinatarios,
            )
        )  # fmt: skip
    return p


async def _sigue_cerrado(session: AsyncSession, ev: Evento) -> bool:
    """A listed (not liberated) report still links this survivor or an event merged into it."""
    cadena = select(Evento.id).where(Evento.id == ev.id).cte(recursive=True)
    cadena = cadena.union(select(Evento.id).where(Evento.fusionado_en_id == cadena.c.id))
    ids = [str(i) for i in await session.scalars(select(cadena.c.id))]
    return bool(
        await session.scalar(
            select(ReporteAbc.id)
            .where(
                ReporteAbc.liberado_at.is_(None),
                ReporteAbc.evento_ids.has_any(cast(array(ids), ARRAY(Text))),
            )
            .limit(1)
        )
    )


async def proponer_levantamiento(session: AsyncSession, r: ReporteAbc, ev: Evento):
    """The report is gone: propose lifting the blockade it confirmed (the survivor if merged)."""
    vistos = {ev.id}
    while ev.fusionado_en_id and ev.fusionado_en_id not in vistos:
        sig = await session.get(Evento, ev.fusionado_en_id)
        if sig is None:
            break
        vistos.add(sig.id)
        ev = sig
    if ev.estado == EstadoEvento.levantado or await _sigue_cerrado(session, ev):
        return None
    existe = await session.scalar(
        select(Propuesta.id).where(
            Propuesta.objeto_tipo == OBJETO_LEVANTAMIENTO,
            Propuesta.objeto_id == ev.id,
            Propuesta.estado.in_(_REVISABLES),
        )
    )
    if existe:
        return None
    desde = r.liberado_at.astimezone(LA_PAZ).strftime("%H:%M")
    resumen = (
        f"La ABC reporta transitable Ruta {r.ruta or ev.ruta or 'sin identificar'} desde {desde}"
    )
    p = Propuesta(
        agente=AGENTE, version_prompt=PROMPT, objeto_tipo=OBJETO_LEVANTAMIENTO, objeto_id=ev.id,
        contenido={
            "institucion_id": str(ev.institucion_id), "reporte_id": str(r.id),
            "liberado_at": r.liberado_at.isoformat(), "resumen": resumen,
        },
        justificacion=resumen, estado=EstadoPropuesta.pendiente,
    )  # fmt: skip
    session.add(p)
    await session.flush()
    from app.services import aprobacion_automatica  # noqa: PLC0415  (cycle via propuestas)

    await aprobacion_automatica.intentar(session, p)
    return p


async def aplicar(
    session: AsyncSession, p: Propuesta, usuario: Usuario, correccion: dict | None
) -> None:
    if p.objeto_tipo == OBJETO_LEVANTAMIENTO:
        return await _aplicar_levantamiento(session, p)
    c, corr = p.contenido, correccion or {}
    institucion = uuid.UUID(c["institucion_id"])
    r = await session.get(ReporteAbc, uuid.UUID(c["reporte_id"]))
    datos = {**c["evento"], **{k: v for k, v in corr.items() if k == "municipio_ine" and v}}
    inicio = datetime.fromisoformat(datos["inicio"])
    if corr.get("crear_caso"):
        dia = inicio.astimezone(LA_PAZ).date().isoformat()
        caso = await _crear_caso(
            session, usuario, {"municipio_ine": datos["municipio_ine"], "inicio": dia},
            c["resumen"], None,
        )  # fmt: skip
    else:
        pedido = corr["caso_id"] if "caso_id" in corr else (c.get("caso_sugerido") or {}).get("id")
        caso = pedido and await session.scalar(
            select(Caso)
            .where(Caso.id == pedido, Caso.institucion_propietaria_id == institucion)
            .with_for_update()
        )
        if pedido and "caso_id" in corr and caso is None:
            raise AplicarError("El caso no existe o no es de su institución.")
        if caso and caso.estado == "cerrado":
            if "caso_id" in corr:
                raise AplicarError("El caso está cerrado.")
            caso = None  # the suggestion went stale: the event stays loose
    lifted = r is not None and r.liberado_at is not None  # never an 'activo' ghost
    estado = "levantado" if lifted else corr.get("estado") or datos["estado"]
    try:
        datos_evento = EventoIn(
            tipo_evento=TIPO, estado=estado, inicio=inicio,
            fin=max(r.liberado_at, inicio) if lifted else None,
            municipio_ine=datos["municipio_ine"], ruta=datos["ruta"],
            lat=datos["lat"], lon=datos["lon"], fuente=FUENTE,
        )  # fmt: skip
    except ValidationError as e:
        raise AplicarError("Datos del evento no válidos.") from e
    ev = await registrar_evento(
        session, usuario, caso or None, datos_evento, origen=Origen.abc, fuentes=[FUENTE]
    )
    ev.confirmado_abc_at = ahora()
    if r is not None:
        r.evento_ids = [*r.evento_ids, str(ev.id)]
    if corr.get("crear_caso"):
        await recalcular_riesgo(session, caso)
        riesgo_cola.marcar(session, caso.id)
    await session.flush()


async def _aplicar_levantamiento(session: AsyncSession, p: Propuesta) -> None:
    ev = await session.get(Evento, p.objeto_id)
    vistos = set()
    while ev is not None and ev.fusionado_en_id and ev.id not in vistos:
        vistos.add(ev.id)
        ev = await session.get(Evento, ev.fusionado_en_id)
    if ev is None or str(ev.institucion_id) != p.contenido["institucion_id"]:
        raise AplicarError("El bloqueo ya no existe.", 409)
    if ev.estado == EstadoEvento.levantado:
        raise AplicarError("El bloqueo ya está levantado.", 409)
    if await _sigue_cerrado(session, ev):
        raise AplicarError("La ABC todavía reporta cerrado este bloqueo en otro tramo.", 409)
    fin = datetime.fromisoformat(p.contenido["liberado_at"])
    await editar_evento(
        session, ev, {"estado": "levantado", "fin": max(fin, ev.inicio or fin)}, tope_diario=True
    )


async def contexto(session: AsyncSession, p: Propuesta) -> dict:
    """What the inbox shows beside the proposal: suggested case and the place's name; for a
    lift, the surviving blockade it would lift."""
    c = p.contenido
    ine = (c.get("evento") or {}).get("municipio_ine")
    mun = ine and await session.get(Municipio, ine)
    sug = c.get("caso_sugerido")
    out = {
        "caso_sugerido": sug and {k: sug[k] for k in ("id", "codigo", "titulo", "motivo")},
        "municipio": mun.nombre if mun else None,
    }
    if p.objeto_tipo == OBJETO_LEVANTAMIENTO:
        ev, vistos = await session.get(Evento, p.objeto_id), set()
        while ev is not None and ev.fusionado_en_id and ev.id not in vistos:
            vistos.add(ev.id)
            ev = await session.get(Evento, ev.fusionado_en_id)
        # Proposals reach analysts only, so the sources are visible (as in fusion_bloqueo).
        out["bloqueo"] = ev and await vista(session, ev, hoy_la_paz(), con_fuentes=True)
    return out


def _ruta(raw) -> str | None:
    try:
        return str(int(raw))  # "0006" -> "6"
    except (TypeError, ValueError):
        return None


async def cruzar(
    session: AsyncSession, r: ReporteAbc, ahora_: datetime | None = None
) -> list[Evento]:
    """Nearest open (or lifted < 2 days before the run) blockade per institution that this
    report confirms. The report's own end is open, so only the candidate's `fin` is compared."""
    ahora_ = ahora_ or ahora()
    await session.flush()
    punto = WKTElement(f"POINT({r.lon} {r.lat})", srid=4326)
    ine = await _municipio(session, r)
    pg = cast(punto, Geography)
    dist = func.ST_Distance(cast(Evento.geom, Geography), pg)
    por_ruta = and_(
        Evento.geom.is_not(None), Evento.ruta.is_not(None), Evento.ruta == r.ruta,
        func.ST_DWithin(cast(Evento.geom, Geography), pg, RADIO_FUSION_M),
    )  # fmt: skip
    por_municipio = and_(Evento.geom.is_(None), Evento.municipio_ine == ine)
    stmt = (
        select(Evento)
        .where(
            Evento.tipo_evento_id == TIPO,
            Evento.fusionado_en_id.is_(None),
            or_(por_ruta, por_municipio if ine else por_ruta),
            or_(
                Evento.estado != EstadoEvento.levantado,
                Evento.fin >= ahora_ - timedelta(days=DIAS_LEVANTADO),
            ),
        )
        .distinct(Evento.institucion_id)
        .order_by(Evento.institucion_id, dist.nullslast())
    )  # fmt: skip
    return list((await session.scalars(stmt)).all())


async def confirmar(
    session: AsyncSession, ev: Evento, r: ReporteAbc, ahora_: datetime | None = None,
    *, reaparecido: bool = False,
) -> None:  # fmt: skip
    """Never overwrites a typed point or km; audit via the session hook. A lifted blockade the
    ABC lists as closed again is the same blockade, alive again, with its notice (Álvaro,
    11/11/2026, B3-28; until then a re-report only confirmed)."""
    # Only a match by route and distance says "the same road": one by municipality alone (a
    # blockade without a point) confirms, but never reopens.
    por_punto = ev.geom is not None
    if ev.confirmado_abc_at is None:
        ev.confirmado_abc_at = ahora_ or ahora()
    if FUENTE not in (ev.fuentes or []):
        ev.fuentes = [*(ev.fuentes or []), FUENTE]
    if ev.geom is None and ev.progresiva_km is None:
        await ubicar_evento(session, ev, r.lon, r.lat)
        await completar_municipio(session, ev)
    # What the report is news since: the moment it was listed AGAIN, else the ABC's own date.
    # A closure the ABC registered before a person lifted the blockade does not override them.
    desde = (ahora_ or ahora()) if reaparecido else r.fecha_registro
    reabierto = por_punto and await reabrir(session, ev, fuente=FUENTE, desde=desde)
    if not reabierto and ev.estado != EstadoEvento.levantado:
        ev.novedad_at = ahora_ or ahora()  # the ABC naming it is news (B3-36)
    if str(ev.id) not in r.evento_ids:
        r.evento_ids = [*r.evento_ids, str(ev.id)]
    await session.flush()


def _parsear(e: dict) -> dict | None:
    try:
        lat, lon = float(e["latitud_inicio_seccion"]), float(e["longitud_inicio_seccion"])
        if not (math.isfinite(lat) and math.isfinite(lon)):  # NaN would fail PostGIS for all
            raise ValueError("coordenadas no finitas")
        return {
            "id_registro": int(e["id_registro"]),
            "lat": lat,
            "lon": lon,
            "fecha": datetime.strptime(e["fecha_registro_hora"], "%Y-%m-%d %H:%M:%S").replace(
                tzinfo=LA_PAZ
            ),
            "ruta_raw": e.get("ruta"),
            "seccion": e.get("seccion") or None,
            "inicio_seccion": e.get("inicio_seccion"),
            "fin_seccion": e.get("fin_seccion"),
            "descripcion": e.get("descr_sector"),
        }
    except (KeyError, TypeError, ValueError):
        log.warning("abc_report_skipped", extra={"id_registro": e.get("id_registro")})
        return None


async def leer(session: AsyncSession, http, ahora_: datetime) -> dict:
    from app.services.aprobacion_automatica import usuario_sistema  # noqa: PLC0415  (cycle)

    token = user_id_var.set((await usuario_sistema(session)).id)  # audited as the system
    try:
        return await _leer(session, http, ahora_)
    finally:
        user_id_var.reset(token)


async def _retirar_levantamientos(session: AsyncSession, r: ReporteAbc, ahora_: datetime) -> None:
    """The ABC lists the stretch as closed again: pending lift proposals for its events are moot."""
    for eid in r.evento_ids:
        ev = await session.get(Evento, uuid.UUID(eid))
        vistos = set()
        while ev is not None and ev.fusionado_en_id and ev.id not in vistos:
            vistos.add(ev.id)
            ev = await session.get(Evento, ev.fusionado_en_id)
        if ev is None:
            continue
        for p in await session.scalars(
            select(Propuesta).where(
                Propuesta.objeto_tipo == OBJETO_LEVANTAMIENTO,
                Propuesta.objeto_id == ev.id,
                Propuesta.estado.in_(_REVISABLES),
            )
        ):
            p.estado = EstadoPropuesta.rechazada
            p.motivo = "La ABC volvió a reportar el tramo como cerrado."
            p.revisado_at = ahora_
            await _sin_muestra(session, p)


async def _sigue_listado(session: AsyncSession, r: ReporteAbc, ahora_: datetime) -> None:
    """The ABC still lists the stretch as closed: news for its live blockades, written at most
    once a day each (the run is every 15 minutes), so nobody is asked "is it still on?"."""
    if r.liberado_at is not None:
        return
    for eid in r.evento_ids:
        ev = await session.get(Evento, uuid.UUID(eid))
        vistos = set()
        while ev is not None and ev.fusionado_en_id and ev.id not in vistos:
            vistos.add(ev.id)
            ev = await session.get(Evento, ev.fusionado_en_id)
        if (
            ev is not None
            and ev.estado != EstadoEvento.levantado
            and (ev.novedad_at is None or ahora_ - ev.novedad_at >= timedelta(days=1))
        ):
            ev.novedad_at = ahora_


async def _descartar_propuesta(session: AsyncSession, r: ReporteAbc, ahora_: datetime) -> None:
    """A blockade now matches the report: its still-pending 'bloqueo_abc' proposal is moot."""
    p = r.propuesta_id and await session.get(Propuesta, r.propuesta_id)
    if p and p.objeto_tipo == OBJETO_BLOQUEO and p.estado in _REVISABLES:
        p.estado = EstadoPropuesta.rechazada
        p.motivo = "Descartada: un bloqueo registrado coincide con el reporte de la ABC"
        p.revisado_at = ahora_
        await _sin_muestra(session, p)


async def _sin_muestra(session: AsyncSession, p: Propuesta) -> None:
    """A rejected proposal leaves nothing to decide: its unreviewed sample goes (as reversion)."""
    await session.execute(
        delete(MuestraRevision).where(
            MuestraRevision.propuesta_id == p.id, ~MuestraRevision.revisada
        )
    )


async def _leer(session: AsyncSession, http, ahora_: datetime) -> dict:
    out = {"nuevos": 0, "liberados": 0, "confirmados": 0, "propuestos": 0, "omitido": None}
    lectura = cliente.Lectura()  # one row of Integraciones per reading, good only if usable
    try:
        est = await cliente.estado(http)
        if not est.sesion_valida or est.antiguedad_s is None or est.antiguedad_s > MAX_EDAD_S:
            out["omitido"] = "datos_vencidos"  # stale: no matching, proposals or lifts
            log.warning("abc_skipped", extra=out)
            await lectura.cerrar(
                "La ABC respondió con la sesión inválida: la lectura se descartó."
                if not est.sesion_valida
                else "La ABC respondió con datos vencidos: la lectura se descartó."
            )
            return out
        eventos = await cliente.eventos_conflicto(http)
    except AbcError as e:
        out["omitido"] = str(e)
        log.warning("abc_error", extra={"error": str(e)})
        await lectura.cerrar(f"AbcError: {e}")
        return out
    await lectura.cerrar()

    # Still listed = any raw id, even if its row is unparseable: a bad row is not a lift.
    vistos = set()
    for e in eventos:
        try:
            vistos.add(int(e["id_registro"]))
        except (KeyError, TypeError, ValueError):
            pass
    filas = list({p["id_registro"]: p for p in map(_parsear, eventos) if p}.values())
    previos = {
        r.id_registro: r
        for r in (
            await session.scalars(select(ReporteAbc).where(ReporteAbc.id_registro.in_(vistos)))
        ).all()
    }
    for r in previos.values():  # listed again, even as an unparseable row
        r.ausente_desde = None
        await _sigue_listado(session, r, ahora_)
    nuevos: list[ReporteAbc] = []
    reaparecidos: set[int] = set()  # id_registro of reports listed again after being gone
    for p in filas:
        r = previos.get(p["id_registro"])
        if r is None:
            u = await ubicar(session, p["lon"], p["lat"])
            r = ReporteAbc(
                id_registro=p["id_registro"], lat=p["lat"], lon=p["lon"],
                ruta=str(u.ruta) if u else _ruta(p["ruta_raw"]),
                seccion=p["seccion"], inicio_seccion=p["inicio_seccion"],
                fin_seccion=p["fin_seccion"], descripcion=p["descripcion"],
                fecha_registro=p["fecha"], visto_primero=ahora_, visto_ultimo=ahora_,
                evento_ids=[],
            )  # fmt: skip
            session.add(r)
            nuevos.append(r)
        else:
            r.visto_ultimo = ahora_
            if r.liberado_at is not None:  # reappeared: counts as new
                r.liberado_at = None
                await _retirar_levantamientos(session, r, ahora_)
                nuevos.append(r)
                reaparecidos.add(r.id_registro)
    await session.flush()
    out["nuevos"] = len(nuevos)

    for r in nuevos:
        evs = await cruzar(session, r, ahora_)
        for ev in evs:
            await confirmar(session, ev, r, ahora_, reaparecido=r.id_registro in reaparecidos)
        out["confirmados"] += len(evs)
        if evs:  # a reappearing report may still have its old proposal pending
            await _descartar_propuesta(session, r, ahora_)
        if not evs and await proponer_bloqueo(session, r, ahora_):
            out["propuestos"] += 1

    # Never proposed (e.g. no owner institution then): retry. A reviewed or system-retired
    # proposal leaves `propuesta_id` set, so an analyst's rejection is never reopened.
    sin_propuesta = await session.scalars(
        select(ReporteAbc).where(
            ReporteAbc.liberado_at.is_(None),
            ReporteAbc.id_registro.in_(vistos),
            ReporteAbc.propuesta_id.is_(None),
            ReporteAbc.evento_ids == [],
        )
    )
    for r in sin_propuesta.all():
        if r.id in {n.id for n in nuevos}:
            continue
        evs = await cruzar(session, r, ahora_)
        for ev in evs:
            await confirmar(session, ev, r, ahora_)
        out["confirmados"] += len(evs)
        if not evs and await proponer_bloqueo(session, r, ahora_):
            out["propuestos"] += 1

    # A pending proposal whose report is still listed: a blockade registered since may match now.
    ya = {r.id for r in nuevos}
    pendientes = await session.scalars(
        select(ReporteAbc)
        .join(Propuesta, Propuesta.id == ReporteAbc.propuesta_id)
        .where(
            ReporteAbc.liberado_at.is_(None),
            ReporteAbc.id_registro.in_(vistos),
            Propuesta.estado.in_(_REVISABLES),
            Propuesta.objeto_tipo == OBJETO_BLOQUEO,
        )
    )
    for r in pendientes.all():
        if r.id in ya:
            continue
        evs = await cruzar(session, r, ahora_)
        for ev in evs:
            await confirmar(session, ev, r, ahora_)
        if evs:
            out["confirmados"] += len(evs)
            await _descartar_propuesta(session, r, ahora_)

    desaparecidos = (
        await session.scalars(
            select(ReporteAbc).where(
                ReporteAbc.liberado_at.is_(None), ReporteAbc.id_registro.not_in(vistos)
            )
        )
    ).all()
    liberados = 0
    for r in desaparecidos:
        r.ausente_desde = r.ausente_desde or ahora_
        if ahora_ - r.ausente_desde < ABSENCIA_MIN:
            continue
        r.liberado_at = ahora_
        r.ausente_desde = None
        liberados += 1
        for eid in r.evento_ids:
            ev = await session.get(Evento, uuid.UUID(eid))
            if ev is not None:
                await proponer_levantamiento(session, r, ev)
    out["liberados"] = liberados
    await session.commit()
    log.info("abc_leer", extra=out)
    return out


_PUNTOS = {"retenes": "retenes.geojson", "estaciones_servicio": "gasolineras.geojson"}


async def refrescar_puntos(capas_dir: str, http) -> dict:
    """Refreshes the retenes and gas-station map layers from the ABC service. Any error keeps
    the files already there (both are written only once both downloads are fine)."""
    from pathlib import Path  # noqa: PLC0415

    from app.core import db  # noqa: PLC0415
    from app.services.capas import archivo_capa, simplificar  # noqa: PLC0415

    try:
        salida = {}
        async with db.SessionLocal() as s:
            for capa, ruta in _PUNTOS.items():
                salida[capa] = await simplificar(s, await cliente.geojson(http, ruta), "punto")
        tmps = []
        try:
            for capa, fc in salida.items():  # both temps exist before either file is replaced
                destino = Path(archivo_capa(capas_dir, capa))
                tmp = destino.with_name(destino.name + ".tmp")
                tmps.append((tmp, destino))
                tmp.write_text(json.dumps(fc, ensure_ascii=False, separators=(",", ":")))
            for tmp, destino in tmps:
                os.replace(tmp, destino)
        finally:
            for tmp, _ in tmps:
                tmp.unlink(missing_ok=True)
    except Exception as e:  # noqa: BLE001 - the daily run must never break Beat
        log.error("abc.capas: no se actualizaron los puntos: %s", e)
        return {"error": str(e)}
    return {capa: len(fc["features"]) for capa, fc in salida.items()}


async def estado_fuente(session: AsyncSession, usuario: Usuario) -> dict:
    """Calidad row: what the last scheduled reading left (every 10 minutes) and what it brought.
    Never a live call: opening a screen must not send traffic to an external system (B5-55)."""
    from app.core.config import settings  # noqa: PLC0415
    from app.services import salud  # noqa: PLC0415

    fila = await salud.estado_de(session, "abc")
    out = {"configurada": bool(settings.abc_api_url), "activo": settings.abc_activo,
           "estado": fila["estado"], "ultima_lectura_at": fila["ultima_consulta_at"],
           "sesion_valida": None, "antiguedad_s": None, "error": None}  # fmt: skip
    if fila["estado"] in ("arriba", "parcial", "con_error", "atrasada"):
        fallo = fila["ultimo_error"]
        # the reading says when the session was lost (cliente.descartar): someone must solve
        # the captcha in the transitabilidad service
        out["sesion_valida"] = "sesión inválida" not in fallo if fallo else True
        if fallo and out["sesion_valida"]:
            out["sesion_valida"] = None  # it failed for another reason: the session is unknown
        out["error"] = fallo
        if buena := fila["ultima_buena_at"]:  # how old what the SIGC holds is
            out["antiguedad_s"] = int((datetime.now(UTC) - buena).total_seconds())
    activos = ReporteAbc.liberado_at.is_(None)
    out["activos"] = await session.scalar(
        select(func.count()).where(activos).select_from(ReporteAbc)
    )
    out["confirmados"] = await session.scalar(
        select(func.count()).where(activos, func.jsonb_array_length(ReporteAbc.evento_ids) > 0)
        .select_from(ReporteAbc)
    )  # fmt: skip
    out["pendientes"] = await session.scalar(
        select(func.count()).where(
            Propuesta.objeto_tipo == OBJETO_BLOQUEO, Propuesta.estado == EstadoPropuesta.pendiente,
            Propuesta.contenido["institucion_id"].astext == str(usuario.institucion_id),
        )
    )  # fmt: skip
    return out
