"""Blockade notices: one when announced, one when lifted (again after a reopening), one when a
lifted blockade resumes, one a day while it lasts (every calendar day), the question "is it
still on?" after N days without news, and ONE combined WhatsApp group message a day.

`Alerta` is unique on (objeto_id, tipo), so the daily notice is one row per blockade that is
refreshed each day (new recipients, unsent, unread) and guarded by `Evento.ultimo_aviso_diario`."""

import logging
from contextlib import asynccontextmanager
from datetime import date, datetime, time, timedelta

from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.agents.llm import quitar_contactos
from app.core.audit import audit_bulk
from app.core.config import settings
from app.core.context import user_id_var
from app.core.dates import LA_PAZ
from app.core.dates import ahora as _ahora
from app.core.permissions import PERMISOS
from app.models import Alerta, Caso, Entidad, Evento, Usuario
from app.models.alerta import NivelAlerta, TipoAlerta
from app.models.base import Origen, Rol
from app.models.evento import EstadoEvento
from app.services import bloqueos, reporte_grupo

log = logging.getLogger("sigc.aviso_bloqueos")
_VIVOS = (EstadoEvento.activo, EstadoEvento.intermitente)
MAX_GRUPO = 10  # blockades listed in the group message; the rest as "y N bloqueos más"


def _plural(n: int, uno: str, varios: str) -> str:
    return f"{n} {uno if n == 1 else varios}"


async def _fuente(session: AsyncSession, e: Evento, ahora_: datetime) -> str:
    """Where the blockade comes from, and "sin verificar" while nobody confirmed what the system
    registered (B3-39): the group reads it as the TV shows it."""
    notas = sum(1 for f in e.fuentes or [] if isinstance(f, str) and f.startswith("http"))
    if e.origen == Origen.ia:
        de = f"prensa ({_plural(notas, 'nota', 'notas')})" if notas else "prensa"
    elif e.origen == Origen.abc:
        de = "ABC"
    else:
        de = "registrado por el ministerio"
        if e.confirmado_abc_at:
            de += ", confirmado por la ABC"
    sistema = await bloqueos.aplicado_por_sistema(session, e, ahora_)
    pendiente = bloqueos.sin_verificar(sistema)
    return f"Fuente: {de}" + (" · sin verificar" if pendiente else "")


async def texto(session: AsyncSession, e: Evento, tipo: TipoAlerta, hoy: date) -> str:
    """The notice, without contacts. Daily: state and day, place, source, case, projects, map
    link. The question (`bloqueo_sin_novedad`) leads with what the reader has to answer."""
    if tipo == TipoAlerta.bloqueo_levantado:
        if e.inicio is None:
            return "Bloqueo levantado"
        return f"Bloqueo levantado tras {_plural(bloqueos.dia_n(e, hoy), 'día', 'días')}"
    estado = "anunciado" if tipo == TipoAlerta.bloqueo_anunciado else e.estado.value
    if tipo == TipoAlerta.bloqueo_reanudado:
        estado = "reanudado"
    dia = "" if tipo == TipoAlerta.bloqueo_anunciado else f" · {bloqueos.texto_dias(e, hoy)}"
    lineas = [f"Bloqueo {estado}{dia}"]
    if tipo == TipoAlerta.bloqueo_sin_novedad:
        quieto = bloqueos.dias_sin_novedad(e, _ahora()) or 0
        lineas = [
            f"¿Sigue el bloqueo? Sin novedades hace {_plural(quieto, 'día', 'días')}",
            f"Bloqueo {estado}{dia}",
        ]
    if ubicacion := await bloqueos.lugar(session, e):
        lineas.append(ubicacion)
    else:
        lineas.append("Lugar sin registrar")
    lineas.append(await _fuente(session, e, _ahora()))
    imp = await bloqueos.impacto(session, e, hoy)
    caso = await session.get(Caso, e.caso_id) if e.caso_id else None
    if caso is None:
        lineas.append("Sin caso vinculado")
    else:
        venc = [
            _plural(imp["puntos_vencidos"], "punto vencido", "puntos vencidos"),
            _plural(imp["compromisos_vencidos"], "compromiso vencido", "compromisos vencidos"),
        ]
        cuentas = (imp["puntos_vencidos"], imp["compromisos_vencidos"])
        hay = [v for v, n in zip(venc, cuentas, strict=True) if n]
        lineas.append(" · ".join([f"Caso: {caso.codigo} {caso.titulo}", *hay]))
    if imp["proyectos_total"]:
        nombres = ", ".join(
            p["nombre"]
            + (
                f" (avance {p['avance_fisico']:g} %)" if p["avance_fisico"] is not None else ""
            )  # fmt: skip
            for p in imp["proyectos"]
        )
        mas = imp["proyectos_total"] - len(imp["proyectos"])
        proyectos = _plural(imp["proyectos_total"], "proyecto", "proyectos")
        lineas.append(
            f"{proyectos} del ministerio en la zona: {nombres}"
            + (f" y {mas} más" if mas > 0 else "")  # fmt: skip
        )
    # The link goes after the scrub: a UUID's digit runs would read as a phone number.
    if tipo == TipoAlerta.bloqueo_sin_novedad:
        enlace = f"Responder (sigue o se levantó): {settings.sigc_url}/bloqueos/{e.id}"
    else:
        enlace = f"Ver en el mapa: {settings.sigc_url}/mapa?bloqueo={e.id}"
    return quitar_contactos("\n".join(lineas), ci=True) + "\n" + enlace


async def _destinatarios(session: AsyncSession, e: Evento) -> list[dict]:
    """The institution's analysts; with a case, also the liaisons of the units responsible for
    its open points (the same resolution the route-sheet alerts use)."""
    from app.services import avances_hdr  # noqa: PLC0415  (heavy, avoids a cycle)
    from app.services.respuestas import _abiertos  # noqa: PLC0415

    caso = await session.get(Caso, e.caso_id) if e.caso_id else None
    if caso is None:
        analistas = await session.scalars(
            select(Usuario).where(
                Usuario.activo,
                Usuario.institucion_id == e.institucion_id,
                Usuario.rol == Rol.analista,
            )
        )
        return [{"usuario_id": str(u.id), "email": u.email, "nombre": u.nombre} for u in analistas]
    ids = set()
    for q in _abiertos():
        filas = await session.execute(q.where(q.selected_columns.caso_id == caso.id))
        ids |= {f.entidad_responsable_id for f in filas}
    unidades = list(await session.scalars(select(Entidad).where(Entidad.id.in_(ids))))
    return await avances_hdr._destinatarios(session, caso, unidades)


def _nivel(tipo: TipoAlerta) -> NivelAlerta:
    return NivelAlerta.info if tipo == TipoAlerta.bloqueo_levantado else NivelAlerta.advertencia


async def _quien_responde(session: AsyncSession, e: Evento) -> list[dict]:
    """Who can answer "is it still on?": the owner institution's users allowed to edit a
    blockade (permission `registrar`)."""
    usuarios = await session.scalars(
        select(Usuario).where(
            Usuario.activo,
            Usuario.institucion_id == e.institucion_id,
            Usuario.rol.in_(PERMISOS["registrar"]),
        )
    )
    return [{"usuario_id": str(u.id), "email": u.email, "nombre": u.nombre} for u in usuarios]


@asynccontextmanager
async def _como_sistema(session: AsyncSession):
    """The daily run's own writes (markers, alerts) are audited as the system user, not as
    nobody (rule 5)."""
    from app.services.aprobacion_automatica import usuario_sistema  # noqa: PLC0415  (cycle)

    token = user_id_var.set((await usuario_sistema(session)).id)
    try:
        yield
    finally:
        user_id_var.reset(token)


async def _alertar(
    session: AsyncSession, e: Evento, tipo: TipoAlerta, refrescar: bool, tope_diario: bool = False
) -> None:
    """`refrescar`: the one row per blockade and type goes out again (unsent, unread).
    `tope_diario`: at most once a La Paz day, for changes the system makes on its own: a source
    that comes and goes moves the blockade each time, but does not mail each time."""
    fila = {
        "tipo": tipo, "nivel": _nivel(tipo), "objeto_tipo": "evento", "objeto_id": e.id,
        "destinatarios": await (
            _quien_responde if tipo == TipoAlerta.bloqueo_sin_novedad else _destinatarios
        )(session, e),
    }  # fmt: skip
    ins = pg_insert(Alerta).values(fila)
    if refrescar:  # unsent and unread again, so the e-mail and the bell repeat each day
        ins = ins.on_conflict_do_update(
            index_elements=[Alerta.objeto_id, Alerta.tipo],
            set_={
                "destinatarios": ins.excluded.destinatarios, "enviada_at": None, "leida_at": None,
                "leida_por": [], "nivel": ins.excluded.nivel, "updated_at": func.now(),
            },
            where=(
                Alerta.updated_at
                < datetime.combine(_ahora().astimezone(LA_PAZ).date(), time(), LA_PAZ)
            )
            if tope_diario
            else None,
        )  # fmt: skip
    else:
        ins = ins.on_conflict_do_nothing()
    r = await session.execute(ins.returning(Alerta.id))
    if (fila_id := r.scalar()) is not None:
        audit_bulk(
            session, "alerta", {"agente": "bloqueos", "tipo": tipo.value, "id": str(fila_id)}
        )


def _alertable(e: Evento) -> bool:
    return e.tipo_evento_id == "bloqueo" and e.fusionado_en_id is None


async def avisar_cambio(
    session: AsyncSession, e: Evento, ahora: datetime, *, tope_diario: bool = False
) -> None:
    """Announced on create (once), lifted each time it is lifted: a blockade reopened and lifted
    again tells again (B3-42; the row is unique per blockade and type, so it is refreshed).
    The caller commits (same transaction as the change)."""
    del ahora  # the text is built at send time
    if not _alertable(e):
        return
    tipo = {
        EstadoEvento.anunciado: TipoAlerta.bloqueo_anunciado,
        EstadoEvento.levantado: TipoAlerta.bloqueo_levantado,
    }.get(e.estado)
    if tipo is not None:
        await _alertar(
            session, e, tipo, refrescar=tipo == TipoAlerta.bloqueo_levantado,
            tope_diario=tope_diario,
        )  # fmt: skip


async def avisar_reanudado(session: AsyncSession, e: Evento, *, tope_diario: bool = False) -> None:
    """A lifted blockade is on again: one notice per reopening by a person; once a day at most
    when the system reopens it (`tope_diario`)."""
    if _alertable(e) and e.estado in _VIVOS:
        await _alertar(
            session, e, TipoAlerta.bloqueo_reanudado, refrescar=True, tope_diario=tope_diario
        )


async def preguntar_sin_novedad(session: AsyncSession, ahora: datetime) -> int:
    """Álvaro, 11/11/2026 (B3-36): after N days without news the system asks whoever can answer
    "is the blockade still on?". It never lifts it. Asked again every N days while nobody
    answers; an answer, a new source or any edit restarts the count. Commits by itself."""
    ahora = ahora.astimezone(LA_PAZ)
    if ahora.hour < settings.escalamiento_recordatorio_hora:  # same hour gate as the daily notice
        return 0
    hoy, dias = ahora.date(), settings.bloqueo_sin_novedad_dias
    async with _como_sistema(session):
        quietos = await session.scalars(
            select(Evento)
            .where(
                Evento.tipo_evento_id == "bloqueo", Evento.estado.in_(_VIVOS),
                Evento.fusionado_en_id.is_(None),
                func.coalesce(Evento.novedad_at, Evento.created_at) <= ahora - timedelta(days=dias),
                (Evento.sigue_preguntado.is_(None))
                | (Evento.sigue_preguntado <= hoy - timedelta(days=dias)),
            )
            .order_by(Evento.id)
            .with_for_update(skip_locked=True)
        )  # fmt: skip
        n = 0
        for e in list(quietos):
            await _alertar(session, e, TipoAlerta.bloqueo_sin_novedad, refrescar=True)
            e.sigue_preguntado = hoy
            n += 1
        await session.commit()
    return n


async def avisar_diario(session: AsyncSession, ahora: datetime, whatsapp=None) -> int:
    """From the configured hour, once a day per active/intermittent blockade. Returns how many
    were notified. Commits by itself: markers and alerts first, THEN the one group message, so
    a failed commit never sends it twice. At most once: a failed send is logged and lost."""
    ahora = ahora.astimezone(LA_PAZ)
    if ahora.hour < settings.escalamiento_recordatorio_hora:
        return 0
    hoy = ahora.date()
    async with _como_sistema(session):
        vivos = await session.scalars(
            select(Evento)
            .where(
                Evento.tipo_evento_id == "bloqueo", Evento.estado.in_(_VIVOS),
                Evento.fusionado_en_id.is_(None),
                (Evento.ultimo_aviso_diario.is_(None)) | (Evento.ultimo_aviso_diario < hoy),
            )
            .order_by(Evento.inicio, Evento.id)  # most days first
            .with_for_update(skip_locked=True)
        )  # fmt: skip
        por_institucion: dict = {}
        for e in list(vivos):
            eid, inst = (
                e.id,
                e.institucion_id,
            )  # before the savepoint: a rollback expires the instance
            try:
                async with session.begin_nested():  # one failing blockade never stops the rest
                    await _alertar(session, e, TipoAlerta.bloqueo_diario, refrescar=True)
                    t = await texto(session, e, TipoAlerta.bloqueo_diario, hoy)
                    e.ultimo_aviso_diario = hoy
                por_institucion.setdefault(inst, []).append(t)
            except Exception:
                log.exception("bloqueos: fallo al avisar el bloqueo %s", eid)
        avisados = sum(len(t) for t in por_institucion.values())
        textos = await _para_el_grupo(session, por_institucion)
        await session.commit()
    if textos:
        resto = len(textos) - MAX_GRUPO
        cuerpo = textos[:MAX_GRUPO]
        if resto > 0:
            cuerpo.append(f"y {_plural(resto, 'bloqueo', 'bloqueos')} más")
        cabecera = f"🟡 AVISO · Bloqueos vigentes ({len(textos)})"
        mensaje = cabecera + "\n\n" + "\n\n".join(cuerpo)
        await reporte_grupo.enviar(session, mensaje, whatsapp=whatsapp)
    return avisados


async def _para_el_grupo(session: AsyncSession, por_institucion: dict) -> list[str]:
    """Rule 8 (B3-39, B3-23): every copy to the one group goes through `reporte_grupo.al_grupo`,
    the gate of the 07:00 report. The group gets the blockades of the only institution with
    authorities, never another's and never two mixed; without such an institution nothing goes
    out (each analyst still has the alert)."""
    for institucion_id, textos in por_institucion.items():
        if await reporte_grupo.al_grupo(session, institucion_id):
            return textos
    if por_institucion:
        log.warning("bloqueos: ningún bloqueo es de la institución del grupo; no se le avisa")
    return []
