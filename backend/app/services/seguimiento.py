"""Follow-ups and events written by hand from the case file (always manual and validated)."""

import logging

from fastapi import HTTPException
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.dates import LA_PAZ, ahora, hoy_la_paz
from app.models import (
    Caso,
    Escalamiento,
    Evento,
    FuenteSeguimiento,
    MedidaPresion,
    Municipio,
    Seguimiento,
    TipoEvento,
    Usuario,
)
from app.models.base import Calidad, Origen
from app.schemas.seguimiento import EventoIn, SeguimientoIn
from app.services import aviso_bloqueos, bloqueos, riesgo_cola
from app.services.consultas import validar_catalogo
from app.services.edicion import CATALOGOS, _bloquear, _no_cerrado
from app.services.estados import TransicionInvalida, cambiar_estado
from app.services.riesgo import recalcular_riesgo

log = logging.getLogger("sigc.services.seguimiento")

_MANUAL = {"origen": Origen.manual, "calidad": Calidad.validado}


async def registrar_seguimiento(
    session: AsyncSession,
    user: Usuario,
    caso: Caso,
    datos: SeguimientoIn,
    *,
    origen: Origen = Origen.manual,
) -> Seguimiento:
    await validar_catalogo(session, "fuente", FuenteSeguimiento.codigo, datos.fuente_tipo)
    for campo in ("fase", "tendencia"):
        if getattr(datos, campo) is not None:
            nombre, col = CATALOGOS[campo]
            await validar_catalogo(session, nombre, col, getattr(datos, campo))
    if datos.medida_presion is not None:
        await validar_catalogo(
            session, "medida de presión", MedidaPresion.codigo, datos.medida_presion
        )
    seguimiento = Seguimiento(
        caso_id=caso.id,
        fecha=datos.fecha,
        situacion=datos.situacion,
        fuente_tipo=datos.fuente_tipo,
        fase=datos.fase,
        tendencia=datos.tendencia,
        medida_presion_id=datos.medida_presion,
        tipo_dialogo=datos.tipo_dialogo,
        autor_id=user.id,
        **{**_MANUAL, "origen": origen},
    )
    session.add(seguimiento)
    await _bloquear(session, caso)
    # The case takes the phase / trend the analyst reports (plan ruling 2).
    cambios = {c: getattr(datos, c) for c in ("fase", "tendencia") if getattr(datos, c)}
    reales = {k: v for k, v in cambios.items() if getattr(caso, k) != v}
    for k, v in reales.items():
        setattr(caso, k, v)
    if reales:
        caso.calidad = Calidad.validado
    await session.flush()
    await recalcular_riesgo(session, caso)
    riesgo_cola.marcar(session, caso.id)
    return seguimiento


async def registrar_evento(
    session: AsyncSession,
    user: Usuario,
    caso: Caso | None,
    datos: EventoIn,
    *,
    origen: Origen = Origen.manual,
    fuentes: list[str] | None = None,
) -> Evento:
    """`caso` None: a loose blockade, owned by the user's institution (rule 8). `origen` and
    `fuentes` let an approved agent proposal be born as the agent's, with all its sources."""
    if caso is not None:
        _no_cerrado(caso)  # medios and abc already turn a closed suggestion into a loose event
    institucion_id = caso.institucion_propietaria_id if caso else user.institucion_id
    if institucion_id is None:
        raise HTTPException(403, "El usuario no tiene institución.")
    await validar_catalogo(session, "tipo de evento", TipoEvento.codigo, datos.tipo_evento)
    ine = datos.municipio_ine
    if ine is not None and await session.get(Municipio, ine) is None:
        raise HTTPException(422, "Municipio no encontrado en el catálogo INE.")
    # The point comes from a person; it is only snapped to the road network (rule 2).
    evento = Evento(
        caso_id=caso.id if caso else None,
        institucion_id=institucion_id,
        fuentes=fuentes or ([datos.fuente] if datos.fuente else None),
        tipo_evento_id=datos.tipo_evento,
        estado=datos.estado,
        inicio=datos.inicio,
        fin=datos.fin,
        municipio_ine=datos.municipio_ine,
        personas_estimadas=datos.personas_estimadas,
        ruta=datos.ruta,
        progresiva_km=datos.progresiva_km,
        **{**_MANUAL, "origen": origen},
    )
    if origen == Origen.manual:
        validar_inicio(datos.estado, datos.inicio)
    evento.novedad_at = ahora()
    session.add(evento)
    await session.flush()
    await bloqueos.ubicar_evento(session, evento, datos.lon, datos.lat)
    await bloqueos.completar_municipio(session, evento, caso)  # from its point, else its case
    await bloqueos.proponer_fusion(session, evento)
    if evento.estado != "levantado":  # only transitions notify, not a lifted birth
        await aviso_bloqueos.avisar_cambio(session, evento, ahora())
    if caso is not None:
        await efectos_de_caso(session, caso, evento)
    return evento


async def efectos_de_caso(session: AsyncSession, caso: Caso, evento: Evento) -> None:
    """What an event does to its case: pressure types raise the case and its escalation; the
    risk is re-evaluated. Also run when a loose blockade is linked to a case later."""
    tipo = await session.get(TipoEvento, evento.tipo_evento_id)
    if tipo is not None and tipo.escala:
        # Under watch, reactivation decides; a closed case stays closed.
        if caso.estado not in ("vigilancia", "cerrado"):
            await _bloquear(session, caso)
            cambiar_estado(caso, "conflicto")
        # Local import: escalamiento imports this module. The savepoint keeps a failing
        # escalation from losing the event the analyst just registered.
        from app.services import escalamiento

        if caso.estado != "cerrado":
            try:
                async with session.begin_nested():
                    await escalamiento.subir_evento(
                        session, caso.id, evento.id, ahora().astimezone(LA_PAZ)
                    )
            except Exception:
                log.exception("escalamiento: fallo al subir el evento %s", evento.id)
    riesgo_cola.marcar(session, caso.id)


def validar_inicio(estado, inicio, *, existente: bool = False) -> None:
    """A person's entry: a blockade that is on cannot start in the future (B3-35). `existente`:
    it is being edited, so the advice is about its start date, not about how to register it."""
    if estado in ("activo", "intermitente") and inicio is not None and inicio > ahora():
        if existente:
            cuando = inicio.astimezone(LA_PAZ)
            raise HTTPException(
                422,
                f"El inicio de este bloqueo es el {cuando:%d/%m/%Y %H:%M}, en el futuro: corrija "
                "la fecha de inicio para pasarlo a activo, o déjelo como anunciado.",
            )
        raise HTTPException(
            422, "Un bloqueo activo no puede empezar en el futuro: regístrelo como anunciado."
        )


async def _municipio_del_punto(
    session: AsyncSession, evento: Evento, ine: str, lon: float | None, lat: float | None
) -> None:
    """A typed municipality cannot contradict the blockade's point (the one sent in this edit,
    else the one it has): the map would show it in one place and the text name another. A point
    outside every municipality (a border, the lake) accepts any."""
    if lon is None or lat is None:
        lon, lat = (
            await session.execute(
                select(func.ST_X(Evento.geom), func.ST_Y(Evento.geom)).where(Evento.id == evento.id)
            )
        ).one()
    if lon is None:
        return
    del_punto = await bloqueos.municipio_de_punto(session, lon, lat)
    if del_punto is not None and del_punto != ine:
        nombre = (await session.get(Municipio, del_punto)).nombre
        raise HTTPException(
            422,
            f"El punto del bloqueo está en {nombre}: mueva el punto o deje ese municipio.",
        )


async def editar_evento(
    session: AsyncSession, evento: Evento, cambios: dict, *, tope_diario: bool = False
) -> Evento:
    """`tope_diario`: the change is the system's own (an ABC lift): its notice goes out once a
    day at most."""
    for campo in ("inicio", "municipio_ine"):  # sent as null: left as it is, never blanked
        if campo in cambios and cambios[campo] is None:
            del cambios[campo]
    inicio = cambios.get("inicio", evento.inicio)
    fin = cambios.get("fin", evento.fin)
    if fin and inicio and fin < inicio and ("fin" in cambios or "inicio" in cambios):
        raise HTTPException(422, "El fin no puede ser anterior al inicio.")
    if "inicio" in cambios:
        validar_inicio(cambios.get("estado", evento.estado), cambios["inicio"], existente=True)
    ine = cambios.get("municipio_ine")
    if ine is not None and await session.get(Municipio, ine) is None:
        raise HTTPException(422, "Municipio no encontrado en el catálogo INE.")
    lat, lon = cambios.pop("lat", None), cambios.pop("lon", None)
    if ine is not None:
        await _municipio_del_punto(session, evento, ine, lon, lat)
    levanta = cambios.get("estado") == "levantado" and evento.estado != "levantado"
    reabre = evento.estado == "levantado" and cambios.get("estado") in (
        "activo", "intermitente", "anunciado"
    )  # fmt: skip
    if cambios.get("estado") == "levantado" and "fin" not in cambios and evento.fin is None:
        cambios["fin"] = ahora()  # a lifted blockade always has its end
    if cambios.get("estado") in ("activo", "intermitente", "anunciado"):
        if evento.estado == "levantado":
            cambios["fin"] = None  # reopened: no end any more, even if the form resent the old one
    for k, v in cambios.items():
        setattr(evento, k, v)
    evento.calidad = Calidad.validado
    evento.novedad_at, evento.sigue_preguntado = ahora(), None  # any edit is news (B3-36)
    await session.flush()
    await bloqueos.ubicar_evento(session, evento, lon, lat)
    if lat is not None:
        # the municipality follows the new point, unless this same edit names one
        await bloqueos.completar_municipio(session, evento, del_punto=ine is None)
        await bloqueos.proponer_fusion(session, evento)
    if levanta:
        await aviso_bloqueos.avisar_cambio(session, evento, ahora(), tope_diario=tope_diario)
    elif reabre and evento.estado != "anunciado":  # B3-42: reopening tells, as lifting does
        await aviso_bloqueos.avisar_reanudado(session, evento)
    return evento


async def cerrar_caso(session: AsyncSession, user: Usuario, caso: Caso, motivo: str) -> None:
    """Manual close, only from vigilancia; leaves a follow-up with the reason."""
    await _bloquear(session, caso)
    try:
        cambiar_estado(caso, "cerrado")
    except TransicionInvalida:
        raise HTTPException(409, "Solo se puede cerrar un caso en vigilancia.") from None
    datos = SeguimientoIn(
        fecha=hoy_la_paz(), situacion=f"Caso cerrado: {motivo}", fuente_tipo="unidad"
    )
    await registrar_seguimiento(session, user, caso, datos)
    # Closing is the analyst's act: open escalations end silently.
    from app.services import escalamiento

    abiertas = await session.scalars(
        select(Escalamiento)
        .where(Escalamiento.caso_id == caso.id, Escalamiento.resuelto_at.is_(None))
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    for esc in abiertas.all():
        await escalamiento.resolver(session, esc, ahora().astimezone(LA_PAZ), avisar=False)
    await session.commit()
