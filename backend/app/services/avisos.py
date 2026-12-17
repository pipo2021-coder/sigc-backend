"""Aviso text for the escalation ladder: built from data only, no LLM, no personal contacts."""

import logging
from datetime import date, timedelta
from typing import Literal
from urllib.parse import urlsplit

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.agents.llm import quitar_contactos
from app.core import dates
from app.core.config import settings
from app.core.dates import LA_PAZ, hoy_la_paz, plazo_efectivo
from app.models import (
    Acuerdo,
    Alerta,
    Auditoria,
    Cargo,
    Caso,
    CasoActor,
    Compromiso,
    Demanda,
    Entidad,
    Escalamiento,
    Evento,
    MotivoIncumplimiento,
    Municipio,
    Organizacion,
    Respuesta,
    TipoEvento,
    Usuario,
)
from app.models.alerta import NivelAlerta, TipoAlerta
from app.models.base import Rol
from app.models.demanda import EstadoCompromiso, EstadoDemanda
from app.models.escalamiento import Aviso, EstadoAviso, MotivoEscalamiento
from app.models.grupo_whatsapp import GrupoWhatsapp
from app.services import calendario, riesgo_cola
from app.services.asignacion import feriados
from app.services.grupos_whatsapp import claves_para

log = logging.getLogger("sigc.avisos")

_MAX_ANTECEDENTES = 5
_CERRADAS = (EstadoDemanda.atendida, EstadoDemanda.cumplida, EstadoDemanda.rechazada)


def _corto(texto: str, n: int = 80) -> str:
    texto = " ".join(texto.split())
    return texto if len(texto) <= n else texto[: n - 1] + "…"


def _dias(objeto, hoy: date) -> int:
    base = plazo_efectivo(objeto) or objeto.created_at.date()
    return max((hoy - base).days, 0)


def _plural(n: int) -> str:
    return f"{n} día" if n == 1 else f"{n} días"


def _habiles(n: int) -> str:
    return f"{n} día hábil" if n == 1 else f"{n} días hábiles"


RECORDATORIO = "Recordatorio: sin respuesta"  # header the group-copy filter in envio_avisos reads


def canales_configurados() -> dict[str, bool]:
    """Channels this server can actually send through."""
    return {
        "whatsapp": bool(
            settings.evolution_api_url
            and settings.evolution_instance_name
            and settings.evolution_api_key
        ),
        "email": bool(settings.smtp_host),
    }


def _alcanzable(pares) -> bool:
    """Some (canal, destino) pair has a destination on a channel in service. A WhatsApp number
    on a server with no WhatsApp service reaches nobody."""
    configurado = canales_configurados()
    return any(destino and configurado.get(canal) for canal, destino in pares)


async def llegada_de(session: AsyncSession, esc_id, cargo_id) -> list[Aviso]:
    """The avisos that told a rung the ladder reached it, on the channels in service: a cargo's,
    or (cargo_id None) the entity liaisons'."""
    configurado = canales_configurados()
    q = select(Aviso).where(Aviso.escalamiento_id == esc_id, Aviso.llegada)
    q = q.where(Aviso.cargo_id.is_(None) if cargo_id is None else Aviso.cargo_id == cargo_id)
    return [a for a in await session.scalars(q) if configurado.get(a.canal)]


async def _por_que_llega(session: AsyncSession, esc: Escalamiento, anterior: Cargo) -> str:
    """Why the ladder moved past `anterior`. A cargo nobody could tell is not blamed (B3-03/04)."""
    if not (anterior.whatsapp or anterior.email):
        return (
            f"Le llega porque {anterior.nombre} no tiene correo ni WhatsApp registrados "
            "y no se le pudo avisar"
        )
    if not _alcanzable((("email", anterior.email),)):
        return (
            f"Le llega porque a {anterior.nombre} no se le pudo avisar: "
            "su único canal de aviso no está en servicio"
        )
    propios = await llegada_de(session, esc.id, anterior.id)
    if propios and all(a.estado == EstadoAviso.error for a in propios):
        return f"Le llega porque el aviso a {anterior.nombre} no pudo entregarse"
    return (
        f"Le llega porque {anterior.nombre} no actuó en "
        f"{settings.escalamiento_dias_habiles} días hábiles"
    )


async def _antecedentes(
    session: AsyncSession, caso_id, excluir, hoy: date
) -> list[tuple[int, str]]:
    """Demands and commitments of the case that are failed, overdue or unanswered."""
    con_respuesta = set(
        await session.scalars(
            select(Respuesta.demanda_id)
            .join(Demanda, Demanda.id == Respuesta.demanda_id)
            .where(Demanda.caso_id == caso_id)
        )
    )
    filas: list[tuple[int, str]] = []
    for d in await session.scalars(select(Demanda).where(Demanda.caso_id == caso_id)):
        if d.id == excluir or d.estado in (EstadoDemanda.cumplida, EstadoDemanda.rechazada):
            continue
        plazo = plazo_efectivo(d)
        if d.estado == EstadoDemanda.incumplida:
            marca = "incumplida"
        elif d.estado not in _CERRADAS and plazo and plazo < hoy:
            marca = "vencida"
        elif d.id not in con_respuesta and d.estado not in _CERRADAS:
            marca = "sin respuesta"
        else:
            continue
        n = _dias(d, hoy)
        filas.append((n, f"- Demanda {d.numero}: {_corto(d.texto)} ({marca}, hace {_plural(n)})"))
    compromisos = await session.scalars(
        select(Compromiso)
        .join(Acuerdo, Acuerdo.id == Compromiso.acuerdo_id)
        .where(Acuerdo.caso_id == caso_id)
    )
    for c in compromisos:
        if c.id == excluir or c.estado == EstadoCompromiso.cumplido:
            continue
        plazo = plazo_efectivo(c)
        if c.estado == EstadoCompromiso.incumplido:
            marca = "incumplido"
        elif plazo and plazo < hoy:
            marca = "vencido"
        else:
            continue
        n = _dias(c, hoy)
        filas.append((n, f"- Compromiso: {_corto(c.texto)} ({marca}, hace {_plural(n)})"))
    # Oldest first.
    return sorted(filas, key=lambda f: -f[0])[:_MAX_ANTECEDENTES]


async def _objeto(session: AsyncSession, esc: Escalamiento):
    """The demand or commitment behind the escalation (a respuesta points to one of them)."""
    if esc.objeto_tipo == "demanda":
        return await session.get(Demanda, esc.objeto_id)
    if esc.objeto_tipo == "compromiso":
        return await session.get(Compromiso, esc.objeto_id)
    if esc.objeto_tipo == "respuesta":
        r = await session.get(Respuesta, esc.objeto_id)
        if r and r.demanda_id:
            return await session.get(Demanda, r.demanda_id)
        if r and r.compromiso_id:
            return await session.get(Compromiso, r.compromiso_id)
    return None


async def _incumplido(session: AsyncSession, k: Compromiso) -> str:
    """`compromiso incumplido (<reason>), registrado dd/mm/aaaa` from the analyst's audit row."""
    fila = (
        await session.execute(
            select(Auditoria.despues["motivo"].astext, Auditoria.fecha)
            .where(
                Auditoria.accion == "incumplir",
                Auditoria.objeto_tipo == "compromiso",
                Auditoria.despues["objeto_id"].astext == str(k.id),
            )
            .order_by(Auditoria.fecha.desc())
            .limit(1)
        )
    ).first()
    if fila is None:
        return "compromiso incumplido"
    motivo = await session.get(MotivoIncumplimiento, fila[0])
    nombre = motivo.nombre if motivo else fila[0]
    return f"compromiso incumplido ({nombre}), registrado {_fecha(fila[1])}"


def _fuente(f) -> str:
    """A source as people name it: the outlet, or the site of a bare link (press notes)."""
    if isinstance(f, dict):
        f = f.get("nombre") or f.get("fuente") or f.get("medio") or f.get("url") or ""
    f = str(f).strip()
    if f.lower().startswith(("http://", "https://")):
        return (urlsplit(f).hostname or "").removeprefix("www.")
    return f


async def _fecha_incompleta(session: AsyncSession, esc: Escalamiento, objeto) -> date | None:
    """Date of the reply judged incomplete: the escalation's own, else the point's latest one."""
    if esc.objeto_tipo == "respuesta":
        return await session.scalar(select(Respuesta.fecha).where(Respuesta.id == esc.objeto_id))
    col = Respuesta.demanda_id if isinstance(objeto, Demanda) else Respuesta.compromiso_id
    return await session.scalar(
        select(Respuesta.fecha)
        .where(
            col == objeto.id,
            Respuesta.evaluacion["resultado"].astext.in_(("parcial", "no_satisface")),
        )
        .order_by(Respuesta.fecha.desc())
        .limit(1)
    )


async def _primera_linea(
    session: AsyncSession,
    esc: Escalamiento,
    evento: Evento | None,
    objeto,
    hoy: date,
    muni: str,
    cierre: bool = False,
) -> list[str]:
    """What happened first (it is also the e-mail subject), then the source of an event."""
    if evento is not None:
        tipo = await session.get(TipoEvento, evento.tipo_evento_id)
        fuentes = list(dict.fromkeys(filter(None, map(_fuente, evento.fuentes or []))))
        fecha = (evento.inicio.astimezone(LA_PAZ).date() if evento.inicio else hoy).strftime(
            "%d/%m/%Y"
        )
        nombre = tipo.nombre if tipo else evento.tipo_evento_id
        return [
            f"{nombre} en {muni}, {fecha}",
            *([f"Fuente: {', '.join(fuentes)}"] * bool(fuentes)),
        ]
    if objeto is None:
        return ["Hay un asunto sin atender"]
    n = _plural(_dias(objeto, hoy))
    texto = f'"{_corto(objeto.texto)}"'
    sujeto = "Pliego" if isinstance(objeto, Demanda) else "Compromiso"
    if cierre:  # "Resuelto: …" must not go on saying it has no answer
        return [f"{sujeto} {texto}"]
    if esc.motivo == MotivoEscalamiento.respuesta_incompleta:
        # The reply's date, not the days the point is overdue.
        fecha = await _fecha_incompleta(session, esc, objeto)
        return [f"Respuesta incompleta{f' del {fecha:%d/%m/%Y}' if fecha else ''} a {texto}"]
    if esc.motivo == MotivoEscalamiento.compromiso_sin_confirmar:
        return [f"Compromiso vencido sin confirmar {texto} hace {n}"]
    if esc.motivo == MotivoEscalamiento.compromiso_incumplido:
        return [f"Compromiso {texto}: {await _incumplido(session, objeto)}"]
    return [f"{sujeto} {texto} sin respuesta hace {n}"]


async def _avisar_sin_whatsapp(session: AsyncSession, cargo: Cargo) -> None:
    admins = await session.scalars(
        select(Usuario).where(
            Usuario.activo, Usuario.rol == Rol.admin, Usuario.institucion_id == cargo.institucion_id
        )
    )
    destinatarios = [
        {"usuario_id": str(u.id), "email": u.email, "nombre": u.nombre} for u in admins
    ]
    await session.execute(
        pg_insert(Alerta)
        .values(
            tipo=TipoAlerta.sin_whatsapp,
            nivel=NivelAlerta.info,
            objeto_tipo="cargo",
            objeto_id=cargo.id,
            destinatarios=destinatarios,
        )
        # Every aviso lost shows again: unread and sent once more (B3-04).
        .on_conflict_do_update(
            index_elements=["objeto_id", "tipo"],
            set_={
                "destinatarios": destinatarios,
                "enviada_at": None,
                "leida_at": None,
                "leida_por": [],
            },
        )
    )


def _dias_habiles(desde: date, hasta: date) -> int:
    """Business days in (desde, hasta]: sumar_dias_habiles(desde, n) reaches `hasta` after n."""
    f = feriados()
    n, d = 0, desde
    while d < hasta:
        d += timedelta(days=1)
        if d.weekday() < 5 and d not in f:
            n += 1
    return n


async def _bloque_recordatorio(session: AsyncSession, esc: Escalamiento, cargo: Cargo, hoy: date):
    # The unit named is the escalation's own cargo, not the recipient (Gabinete gets the same text).
    propio = (await session.get(Cargo, esc.cargo_id) if esc.cargo_id else None) or cargo
    objeto = await _objeto(session, esc)
    if objeto is None:
        return f"Hay un asunto sin atender — {propio.unidad or propio.nombre}"
    entidad = (
        await session.get(Entidad, objeto.entidad_responsable_id)
        if objeto.entidad_responsable_id
        else None
    )
    unidad = entidad.nombre if entidad else (propio.unidad or propio.nombre)
    es_demanda = isinstance(objeto, Demanda)
    cabeza = f"Punto {objeto.numero}" if es_demanda else "Compromiso"
    cabeza += f': "{_corto(objeto.texto)}" — {unidad} — '
    if esc.motivo == MotivoEscalamiento.respuesta_incompleta:
        return cabeza + f"respuesta incompleta desde {_fecha(esc.iniciado_at)}"
    plazo = plazo_efectivo(objeto) or objeto.created_at.date()
    if esc.motivo == MotivoEscalamiento.compromiso_sin_confirmar:
        return cabeza + f"sin cumplimiento registrado, vencía {plazo:%d/%m/%Y}"
    if esc.motivo == MotivoEscalamiento.compromiso_incumplido:
        return cabeza + await _incumplido(session, objeto)
    return cabeza + f"sin respuesta hace {_habiles(_dias_habiles(plazo, hoy))}"


def _fecha(momento) -> str:
    return momento.astimezone(LA_PAZ).strftime("%d/%m/%Y")


def _no_antes(inmediato: bool = False):
    """When an aviso composed now may leave: at once inside office hours or for a pressure event,
    else at the next opening (B3-07)."""
    return None if inmediato else calendario.proxima_apertura(dates.ahora())


def _crear_avisos(
    session, esc, caso, cargo, asunto, texto, pares, *, llegada=False, inmediato=False
) -> list[Aviso]:
    avisos = []
    for canal, destino in pares:
        if destino:
            a = Aviso(
                escalamiento_id=esc.id,
                caso_id=caso.id,
                cargo_id=cargo.id,
                canal=canal,
                destino=destino,
                asunto=asunto if canal == "email" else None,
                texto=texto,
                llegada=llegada,
                no_antes=_no_antes(inmediato),
            )
            session.add(a)
            avisos.append(a)
    return avisos


async def _avisos_grupo(
    session, caso_id, texto, *, esc=None, cargo=None, entidad_id=None, inmediato=False
) -> list[Aviso]:
    """WhatsApp goes to groups: one pending aviso per group (destino = group key) and text,
    however many people the same notice is addressed to."""
    if entidad_id is None and esc is not None:
        objeto = await _objeto(session, esc)
        entidad_id = getattr(objeto, "entidad_responsable_id", None)
    claves = await claves_para(session, entidad_id=entidad_id, cargo_id=cargo.id if cargo else None)
    con_jid = set(
        await session.scalars(
            select(GrupoWhatsapp.clave).where(GrupoWhatsapp.activo, GrupoWhatsapp.jid.is_not(None))
        )
    )
    avisos = []
    for clave in claves:
        if clave not in con_jid:  # no JID: a row would only burn retries and raise admin alerts
            log.warning("whatsapp group %s has no JID; aviso not created", clave)
            continue
        ya = await session.scalar(
            select(Aviso.id).where(
                Aviso.caso_id == caso_id,
                Aviso.canal == "whatsapp",
                Aviso.destino == clave,
                Aviso.texto == texto,
                Aviso.estado == EstadoAviso.pendiente,
            )
        )
        if ya:
            continue
        a = Aviso(
            escalamiento_id=esc.id if esc else None,
            caso_id=caso_id,
            cargo_id=cargo.id if cargo else None,
            canal="whatsapp",
            destino=clave,
            texto=texto,
            no_antes=_no_antes(inmediato),
        )
        session.add(a)
        avisos.append(a)
    return avisos


async def _componer_recordatorio(
    session: AsyncSession,
    esc: Escalamiento,
    cargo: Cargo,
    hoy: date,
    otros: list[Escalamiento],
    al_enlace: bool,
) -> list[Aviso]:
    caso = await session.get(Caso, esc.caso_id)
    lista = [esc, *otros]
    lineas = [RECORDATORIO, f"Caso {caso.codigo} · {caso.titulo}"]
    lineas += [await _bloque_recordatorio(session, e, cargo, hoy) for e in lista]
    topes = [e.tope_desde for e in lista if e.tope_desde]
    if topes:
        desde = min(topes)
        lineas.append(
            f"Jefatura de Gabinete avisada desde {_fecha(desde)} "
            f"(hace {_habiles(_dias_habiles(desde.astimezone(LA_PAZ).date(), hoy))})"
        )
    lineas.append(
        "Qué hacer: la unidad responsable debe registrar la respuesta (o el cumplimiento) "
        "del punto; el recordatorio se repite cada día hábil hasta entonces."
    )
    texto = quitar_contactos("\n".join(lineas), ci=True)
    texto += f"\nVer caso: {settings.sigc_url}/casos/{caso.id}"
    asunto = quitar_contactos(f"SIGC - Recordatorio: {caso.codigo} · {caso.titulo}"[:150], ci=True)
    pares = (("email", cargo.email),)
    if al_enlace and cargo.enlace_email:
        pares = (("email", cargo.enlace_email),)
    avisos = _crear_avisos(session, esc, caso, cargo, asunto, texto, pares)
    avisos += await _avisos_grupo(session, caso.id, texto, esc=esc, cargo=cargo)
    if not _alcanzable(pares):
        await _avisar_sin_whatsapp(session, cargo)
    return avisos


async def componer_aviso(
    session: AsyncSession,
    esc: Escalamiento,
    cargo: Cargo,
    tipo: Literal["escalamiento", "cierre", "atendido", "recordatorio"],
    evento: Evento | None = None,
    *,
    hoy: date | None = None,
    otros: list[Escalamiento] = (),
    al_enlace: bool = False,
    llegada: bool = False,
) -> list[Aviso]:
    """One pending aviso per channel the cargo has (not committed). `llegada`: it tells the
    cargo the ladder reached its rung (the climb waits for it to get through).

    `cierre` and `atendido` open with their own line. A user has no cargo, so `atendido` names
    nobody. `recordatorio` lists `esc` plus `otros` (same case) and, with `al_enlace`, goes to the
    cargo's liaison channels when it has any."""
    hoy = hoy or hoy_la_paz()
    if tipo == "recordatorio":
        return await _componer_recordatorio(session, esc, cargo, hoy, list(otros), al_enlace)
    caso, asunto, texto = await _texto(session, esc, cargo, tipo, evento, hoy)
    # A fact (climb, conflict, pressure event) leaves at once, office hours or not.
    urgente = evento is not None or tipo == "escalamiento"
    if urgente:
        riesgo_cola.marcar_envio(session)
    avisos = _crear_avisos(
        session,
        esc,
        caso,
        cargo,
        asunto,
        texto,
        (("email", cargo.email),),
        llegada=llegada,
        inmediato=urgente,
    )
    avisos += await _avisos_grupo(session, caso.id, texto, esc=esc, cargo=cargo, inmediato=urgente)
    # E-mail is the ministry's channel: only a cargo without one is worth an alert.
    if not _alcanzable((("email", cargo.email),)):
        await _avisar_sin_whatsapp(session, cargo)
    return avisos


async def componer_aviso_enlace(
    session: AsyncSession, esc: Escalamiento, usuario: Usuario, hoy: date
) -> list[Aviso]:
    """First escalation aviso to a liaison of the entity under tuición (not committed)."""
    caso, asunto, texto = await _texto(session, esc, None, "escalamiento", None, hoy)
    avisos = []
    for canal, destino in (("email", usuario.email),):
        if destino:
            a = Aviso(
                escalamiento_id=esc.id,
                caso_id=caso.id,
                usuario_id=usuario.id,
                canal=canal,
                destino=destino,
                asunto=asunto if canal == "email" else None,
                texto=texto,
                llegada=True,
                no_antes=_no_antes(True),
            )
            session.add(a)
            avisos.append(a)
    riesgo_cola.marcar_envio(session)
    return avisos + await _avisos_grupo(session, caso.id, texto, esc=esc, inmediato=True)


async def _texto(session, esc, cargo, tipo, evento, hoy):
    """(case, subject, body) of an escalation, closing or attended aviso."""
    caso = await session.get(Caso, esc.caso_id)
    objeto = await _objeto(session, esc)
    ine = evento.municipio_ine if evento and evento.municipio_ine else caso.municipio_ine
    muni = await session.get(Municipio, ine) if ine else None
    muni_nombre = muni.nombre if muni else "sin municipio"
    organizaciones = await session.scalars(
        select(Organizacion.nombre_normalizado)
        .join(CasoActor, CasoActor.organizacion_id == Organizacion.id)
        .where(CasoActor.caso_id == caso.id)
    )

    lineas = await _primera_linea(
        session, esc, evento, objeto, hoy, muni_nombre, cierre=tipo == "cierre"
    )
    if tipo != "escalamiento":
        pref = "Resuelto: " if tipo == "cierre" else "Se registró una acción sobre el caso: "
        lineas[0] = pref + lineas[0]
    lineas.append(f"Organización: {', '.join(organizaciones) or 'sin organización'}")
    lineas.append(f"Municipio: {muni_nombre}")
    av = esc.avisados or []
    previos = av[: av.index(str(cargo.id))] if cargo and str(cargo.id) in av else av
    if tipo == "escalamiento" and previos:
        anterior = await session.get(Cargo, previos[-1])
        if anterior:
            lineas.append(await _por_que_llega(session, esc, anterior))
    elif tipo == "escalamiento" and cargo and esc.entidad_id:
        entidad = await session.get(Entidad, esc.entidad_id)
        lineas.append(
            f"Le llega porque {entidad.nombre} no respondió en "
            f"{settings.escalamiento_dias_habiles} días hábiles"
        )
    antecedentes = await _antecedentes(
        session, caso.id, objeto.id if objeto else esc.objeto_id, hoy
    )
    if antecedentes:
        lineas += ["Antecedentes:", *(f for _, f in antecedentes)]
    # The link is appended after sanitizing: a UUID segment can look like a phone number.
    texto = quitar_contactos("\n".join(lineas), ci=True)
    texto += f"\nVer caso: {settings.sigc_url}/casos/{caso.id}"

    prefijo = {"escalamiento": "Escalamiento", "cierre": "Cierre", "atendido": "Atendido"}[tipo]
    asunto = quitar_contactos(f"SIGC - {prefijo}: {lineas[0]}"[:150], ci=True)
    return caso, asunto, texto


async def componer_confirmacion(
    session: AsyncSession, compromiso: Compromiso, usuario: Usuario, hoy: date | None = None
) -> list[Aviso]:
    """Ask an entity user to confirm a commitment on its deadline day (not committed)."""
    caso_id = await session.scalar(
        select(Acuerdo.caso_id).where(Acuerdo.id == compromiso.acuerdo_id)
    )
    limite = compromiso.fecha_limite.strftime("%d/%m/%Y") if compromiso.fecha_limite else "hoy"
    # Asked on the first working day on or after the deadline (B3-07).
    ya = compromiso.fecha_limite is not None and compromiso.fecha_limite < (hoy or hoy_la_paz())
    texto = (
        quitar_contactos(
            f'{"Venció" if ya else "Hoy vence"} el compromiso '
            f'"{_corto(compromiso.texto, 200)}" (plazo {limite}).\n'
            "Confirme su cumplimiento en el SIGC.",
            ci=True,
        )
        + f"\nVer compromiso: {settings.sigc_url}/compromisos/{compromiso.id}"
    )
    asunto = quitar_contactos(
        f"SIGC - Confirme el compromiso: {_corto(compromiso.texto)}", ci=True
    )[:150]
    avisos = []
    for canal, destino in (("email", usuario.email),):
        if destino:
            a = Aviso(
                caso_id=caso_id,
                usuario_id=usuario.id,
                canal=canal,
                destino=destino,
                asunto=asunto if canal == "email" else None,
                texto=texto,
                no_antes=_no_antes(),
            )
            session.add(a)
            avisos.append(a)
    avisos += await _avisos_grupo(
        session, caso_id, texto, entidad_id=compromiso.entidad_responsable_id
    )
    return avisos
