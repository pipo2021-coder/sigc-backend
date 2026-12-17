"""Delivers pending avisos (WhatsApp via Evolution API, e-mail via SMTP).

One message per (caso, destino, canal): pending avisos of the same case merge so the recipient
is not flooded. A failure counts an attempt on every aviso of the group and makes it wait longer
each time (15 min, 30 min, 1 h… 6 h at most); at `avisos_max_intentos` they turn `error` and the
case's admins get one alert. An aviso is never sent before its `no_antes` (office hours).
WhatsApp goes to group keys (never phones).
"""

import logging
import smtplib
import ssl
from datetime import timedelta
from email.message import EmailMessage
from itertools import groupby

from sqlalchemy import or_, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.agents.llm import quitar_contactos
from app.core import dates
from app.core.config import settings
from app.integrations.whatsapp import WhatsApp, WhatsAppError
from app.models import Alerta, Aviso, Caso, Escalamiento, Usuario
from app.models.alerta import NivelAlerta, TipoAlerta
from app.models.base import Rol
from app.models.escalamiento import EstadoAviso
from app.models.grupo_whatsapp import GrupoWhatsapp
from app.services.avisos import canales_configurados
from app.services.salud import medir

log = logging.getLogger("sigc.avisos")
_LINK = "Ver caso:"
_MAX_WHATSAPP = 4000  # long merged messages get cut; the case link always survives
_ESPERA, _ESPERA_MAX = timedelta(minutes=15), timedelta(hours=6)


async def _jid(session: AsyncSession, clave: str) -> str:
    """WhatsApp avisos address a group key; the JID comes from `grupo_whatsapp`."""
    jid = await session.scalar(
        select(GrupoWhatsapp.jid).where(GrupoWhatsapp.clave == clave, GrupoWhatsapp.activo)
    )
    if not jid:
        raise WhatsAppError(f"grupo {_etiqueta('whatsapp', clave)} sin JID")
    return jid


def _componer(caso: Caso, avisos: list[Aviso], limite: int | None = None) -> str:
    """Case title, each aviso's text, and the case link once at the end (within `limite`)."""
    cuerpos, link = [], None
    for a in avisos:
        lineas = a.texto.split("\n")
        link = next((x for x in lineas if x.startswith(_LINK)), link)
        cuerpos.append("\n".join(x for x in lineas if not x.startswith(_LINK)).strip())
    cuerpo = "\n\n".join([f"SIGC — {quitar_contactos(caso.titulo, ci=True)}", *cuerpos])
    cola = f"\n\n{link}" if link else ""
    if limite and len(cuerpo) + len(cola) > limite:
        cuerpo = cuerpo[: limite - len(cola) - 1] + "…"
    return cuerpo + cola


def _enviar_correo(smtp, caso: Caso, avisos: list[Aviso], texto: str) -> None:
    msg = EmailMessage()
    asunto = (
        avisos[0].asunto
        if len(avisos) == 1 and avisos[0].asunto
        else f"SIGC - {len(avisos)} avisos del caso {caso.codigo}"
    )
    msg["Subject"] = " ".join(asunto.split())[:150]
    msg["From"] = settings.smtp_from
    msg["To"] = avisos[0].destino
    msg.set_content(texto + "\n\nEste aviso lo genera el SIGC automáticamente. No responda.\n")
    # a refused address is the server answering, not the server down (B5-40)
    with medir("smtp", ok_si=(smtplib.SMTPRecipientsRefused,)):
        with smtp(settings.smtp_host, settings.smtp_port, timeout=30) as conexion:
            if settings.smtp_starttls:
                conexion.starttls(context=ssl.create_default_context())
            if settings.smtp_user:
                conexion.login(settings.smtp_user, settings.smtp_password)
            conexion.send_message(msg)


async def _alertar_error(session: AsyncSession, caso: Caso, primero: Aviso) -> None:
    admins = await session.scalars(
        select(Usuario).where(
            Usuario.activo,
            Usuario.rol == Rol.admin,
            Usuario.institucion_id == caso.institucion_propietaria_id,
        )
    )
    await session.execute(
        pg_insert(Alerta)
        .values(
            tipo=TipoAlerta.escalamiento,
            nivel=NivelAlerta.advertencia,
            objeto_tipo="aviso",
            objeto_id=primero.id,
            destinatarios=[
                {"usuario_id": str(u.id), "email": u.email, "nombre": u.nombre} for u in admins
            ],
        )
        .on_conflict_do_nothing()
    )


def _etiqueta(canal: str, destino: str) -> str:
    """Log label: group keys are safe, anything else (a legacy phone number) is masked."""
    if canal != "whatsapp":
        return "correo"
    return (
        destino
        if destino == "admin" or destino.split(":")[0] in ("autoridades", "analistas", "vm", "ent")
        else "grupo-desconocido"
    )


async def _registrar_fallo(
    session: AsyncSession, caso_id, ids: list, canal: str, destino: str, motivo: str
) -> None:
    """Fresh transaction: count the attempt on every pending aviso of the group."""
    avisos = list(
        await session.scalars(
            select(Aviso)
            .where(Aviso.id.in_(ids), Aviso.estado == EstadoAviso.pendiente)
            .order_by(Aviso.id)
            .with_for_update(skip_locked=True)
        )
    )
    if not avisos:
        return
    for a in avisos:
        a.intentos += 1
        a.error = motivo[:200]
        # A short outage must not burn every attempt within the hour (B3-03).
        a.no_antes = dates.ahora() + min(_ESPERA * 2 ** (a.intentos - 1), _ESPERA_MAX)
    final = avisos[0].intentos >= settings.avisos_max_intentos
    if final:
        for a in avisos:
            a.estado = EstadoAviso.error
        await _alertar_error(session, await session.get(Caso, caso_id), avisos[0])
    log.warning(
        "aviso no enviado canal=%s destino=%s intentos=%s final=%s: %s",
        canal,
        _etiqueta(canal, destino),
        avisos[0].intentos,
        final,
        motivo,
    )
    await session.commit()


async def enviar_avisos(
    session: AsyncSession, whatsapp: WhatsApp | None = None, smtp=smtplib.SMTP
) -> dict[str, int]:
    whatsapp = whatsapp or WhatsApp()
    configurado = canales_configurados()
    momento = dates.ahora()
    filas = (
        await session.execute(
            select(Aviso.caso_id, Aviso.destino, Aviso.canal, Aviso.id)
            .where(
                Aviso.estado == EstadoAviso.pendiente,
                or_(Aviso.no_antes.is_(None), Aviso.no_antes <= momento),
            )
            .order_by(Aviso.caso_id, Aviso.canal, Aviso.destino, Aviso.id)
        )
    ).all()
    resultado = {"enviados": 0, "fallidos": 0}
    for (caso_id, destino, canal), grupo in groupby(filas, key=lambda f: f[:3]):
        if not configurado.get(canal):
            continue  # stays pending, no attempt spent, until the channel is configured
        ids = [f.id for f in grupo]
        # SKIP LOCKED: an overlapping run splits the work instead of sending twice.
        avisos = list(
            await session.scalars(
                select(Aviso)
                .where(Aviso.id.in_(ids), Aviso.estado == EstadoAviso.pendiente)
                .order_by(Aviso.id)
                .with_for_update(skip_locked=True)
            )
        )
        if not avisos:
            continue
        caso = await session.get(Caso, caso_id)
        texto = _componer(caso, avisos, _MAX_WHATSAPP if canal == "whatsapp" else None)
        # At-least-once: if the commit after a successful send fails, the avisos stay pending
        # and the next tick sends the message again. Preferable to losing an escalation.
        try:
            if canal == "whatsapp":
                await whatsapp.enviar(await _jid(session, destino), texto)
            else:
                _enviar_correo(smtp, caso, avisos, texto)
            # An arrival aviso that got through late: its rung gets the full interval from now,
            # so the next cargo is not told "no actuó" about days the aviso spent failing.
            # Not when another channel of the same rung already got through on time.
            tardios = []
            for a in avisos:
                if a.llegada and a.intentos and a.escalamiento_id not in (None, *tardios):
                    mismo = Aviso.cargo_id == a.cargo_id if a.cargo_id else Aviso.cargo_id.is_(None)
                    if not await session.scalar(
                        select(Aviso.id)
                        .where(
                            Aviso.escalamiento_id == a.escalamiento_id,
                            Aviso.llegada,
                            Aviso.estado == EstadoAviso.enviado,
                            mismo,
                        )
                        .limit(1)
                    ):
                        tardios.append(a.escalamiento_id)
            for a in avisos:
                a.estado = EstadoAviso.enviado
                a.enviado_at = momento
                a.error = None
            for esc_id in sorted(tardios):
                esc = await session.get(Escalamiento, esc_id, with_for_update=True)
                if esc is not None and esc.resuelto_at is None and esc.tope_desde is None:
                    esc.ultimo_aviso_at = momento
            await session.commit()
        except Exception as e:  # one bad group must not block the groups after it
            await session.rollback()
            motivo = str(e) if isinstance(e, WhatsAppError) else type(e).__name__
            try:
                await _registrar_fallo(session, caso_id, ids, canal, destino, motivo)
            except Exception:
                await session.rollback()
                log.exception("no se pudo registrar el fallo de un grupo de avisos")
            resultado["fallidos"] += len(ids)
        else:
            log.info(
                "aviso enviado canal=%s destino=%s avisos=%s",
                canal,
                _etiqueta(canal, destino),
                len(avisos),
            )
            resultado["enviados"] += len(avisos)
    return resultado
