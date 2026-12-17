"""E-mail for alerts (sprint 4): one message per recipient, in Spanish, sent once.

An alert is marked `enviada_at` only after its messages went out; a failed SMTP session leaves it
pending and the next run (Celery Beat) tries again.
"""

import logging
import smtplib
import ssl
import uuid
from datetime import date, datetime, time, timedelta
from email.message import EmailMessage
from pathlib import Path

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.agents.llm import quitar_contactos
from app.core import dates
from app.core.config import settings
from app.core.dates import LA_PAZ, ahora, hoy_la_paz, plazo_efectivo
from app.models import (
    Acuerdo,
    Alerta,
    BorradorRespuesta,
    Caso,
    Compromiso,
    Demanda,
    Entidad,
    EvaluacionRespuesta,
    Evento,
    MotivoDevolucion,
    MotivoIncumplimiento,
    Propuesta,
    Proyecto,
    Seguimiento,
    Usuario,
)
from app.models.alerta import NivelAlerta, TipoAlerta
from app.models.base import Rol
from app.models.propuesta import EstadoPropuesta
from app.services import calendario, medios
from app.services.carga_simat import institucion_simat
from app.services.salud import medir

_CON_MENSAJE = (
    TipoAlerta.por_vencer,
    TipoAlerta.vencido,
    TipoAlerta.asignado,
    TipoAlerta.devuelto,
    TipoAlerta.respondido,
    TipoAlerta.observado,
    TipoAlerta.cerrar_codice,
    TipoAlerta.incumplido,
    TipoAlerta.propuesta_nueva,
    TipoAlerta.inversion_trabada,
    TipoAlerta.riesgo_alto,
    TipoAlerta.aprobacion_apagada,
    TipoAlerta.falta_documento,
    TipoAlerta.resumen_diario,
    TipoAlerta.reporte_urgente,
    TipoAlerta.hr_mal_ruteada,
    TipoAlerta.borrador_revisado,
    TipoAlerta.bloqueo_anunciado,
    TipoAlerta.bloqueo_diario,
    TipoAlerta.bloqueo_levantado,
    TipoAlerta.bloqueo_reanudado,
    TipoAlerta.bloqueo_sin_novedad,
    TipoAlerta.proyecto_en_riesgo,
    TipoAlerta.evento_medios,
    TipoAlerta.bloqueo_abc,
)
# The deadlines agent's alerts: sent on business days in office hours only.
_EN_HORARIO = (TipoAlerta.por_vencer, TipoAlerta.vencido)
_REVISABLES = (EstadoPropuesta.pendiente, EstadoPropuesta.requiere_revision)
log = logging.getLogger("sigc.notificaciones")
# A recipient the mail server refuses is dropped at the third refusal, with a growing wait
# between tries (15 min, 30 min), and the admin is told (B6-01).
_RECHAZOS_MAX, _ESPERA_RECHAZO = 3, timedelta(minutes=15)


def _fecha(d) -> str:
    return d.strftime("%d/%m/%Y") if d else "sin fecha"


def _asunto(texto: str) -> str:
    """One header line: CÓDICE text can carry CR/LF, which EmailMessage refuses."""
    return " ".join(texto.split())[:150]


async def avisar_propuesta_nueva(session: AsyncSession, propuesta: Propuesta) -> None:
    """Tell the ministry's active analysts a CÓDICE petition awaits validation. One alert per
    proposal (the unique objeto/tipo constraint backs the check). None once applied, except a
    case the system opened or reactivated: that alert says so, re-armed if already sent."""
    abierto = _abierto_por_sistema(propuesta)
    if propuesta.estado == EstadoPropuesta.aprobada and not abierto:
        return
    existe = await session.scalar(
        select(Alerta).where(
            Alerta.objeto_id == propuesta.id, Alerta.tipo == TipoAlerta.propuesta_nueva
        )
    )
    if existe and abierto and existe.enviada_at:  # it said "por validar": now it was opened
        existe.enviada_at, existe.leida_at, existe.leida_por = None, None, []
    institucion = await institucion_simat(session)
    if existe or institucion is None:
        return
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
                tipo=TipoAlerta.propuesta_nueva,
                nivel=NivelAlerta.info,
                objeto_tipo="propuesta",
                objeto_id=propuesta.id,
                destinatarios=destinatarios,
            )
        )


def _abierto_por_sistema(p: Propuesta) -> bool:
    return (
        p.objeto_tipo in ("caso_codice", "reactivacion_caso")
        and p.estado == EstadoPropuesta.aprobada and p.aprobada_por_sistema
    )  # fmt: skip


async def _contexto(session: AsyncSession, alerta: Alerta) -> dict | None:
    if alerta.tipo == TipoAlerta.reporte_urgente:
        # stale: armed on an earlier day, or before the retry hour of today and that hour has
        # passed (like the group copy, it is dropped; tomorrow's 07:00 report replaces it)
        creada = alerta.created_at.astimezone(LA_PAZ)
        corte = datetime.combine(creada.date(), time(settings.reporte_reintento_hasta_hora), LA_PAZ)
        if creada.date() < hoy_la_paz() or creada < corte <= dates.ahora():
            return None
        return {"reporte": True}  # the text travels in each recipient entry
    if alerta.tipo == TipoAlerta.resumen_diario:
        from app.services import resumen_diario  # noqa: PLC0415  (cycle)

        u = await session.get(Usuario, alerta.objeto_id)
        # Nothing left by send time: close the alert without mailing.
        resumen = u and u.activo and await resumen_diario.armar(session, u)
        return {"resumen": resumen} if resumen else None
    if alerta.objeto_tipo == "aprobacion_automatica":
        return {"apagada": True}  # what to say is in each recipient entry
    if alerta.objeto_tipo == "borrador":
        b = await session.get(BorradorRespuesta, alerta.objeto_id)
        d = b and await session.get(Demanda, b.demanda_id)
        caso = d and await session.get(Caso, d.caso_id)
        return {"caso": caso} if caso else None
    if alerta.objeto_tipo == "evento":
        from app.services import aviso_bloqueos  # noqa: PLC0415  (cycle)

        e = await session.get(Evento, alerta.objeto_id)
        # Merged by send time (any notice), or lifted (daily notice): close without mailing.
        if (
            e is None
            or e.fusionado_en_id
            or (
                alerta.tipo
                in (
                    TipoAlerta.bloqueo_diario,
                    TipoAlerta.bloqueo_reanudado,
                    TipoAlerta.bloqueo_sin_novedad,
                )
                and e.estado not in aviso_bloqueos._VIVOS
            )
        ):
            return None
        return {"texto": await aviso_bloqueos.texto(session, e, alerta.tipo, hoy_la_paz())}
    if alerta.objeto_tipo == "proyecto":
        p = await session.get(Proyecto, alerta.objeto_id)
        return {"proyecto": p} if p else None
    if alerta.objeto_tipo == "seguimiento":
        seg = await session.get(Seguimiento, alerta.objeto_id)
        caso = seg and await session.get(Caso, seg.caso_id)
        return {"caso": caso} if caso else None
    if alerta.objeto_tipo == "propuesta":
        p = await session.get(Propuesta, alerta.objeto_id)
        hecho = alerta.tipo in (TipoAlerta.evento_medios, TipoAlerta.bloqueo_abc)
        # A press or ABC fact the system applied still needs eyes: it is "sin verificar".
        aplicada = (
            hecho and p is not None and p.estado == EstadoPropuesta.aprobada
            and p.aprobada_por_sistema
        )  # fmt: skip
        if p is not None and alerta.tipo == TipoAlerta.propuesta_nueva and _abierto_por_sistema(p):
            from app.services import carga_codice  # noqa: PLC0415  (cycle)

            reactivado = p.objeto_tipo == "reactivacion_caso"
            caso_id = (
                p.contenido.get("caso_destino") if reactivado
                else await carga_codice.caso_creado(session, p)
            )  # fmt: skip
            caso = caso_id and await session.get(Caso, caso_id)
            if not caso:
                return None
            texto = f"El SIGC {'reactivó' if reactivado else 'abrió'} el caso {caso.codigo}: "
            return {"propuesta": p, "caso": caso, "texto": texto + caso.titulo}
        # Decided before the mail went out (e.g. by batch): close the alert without mailing.
        if p is None or (p.estado not in _REVISABLES and not aplicada):
            return None
        if alerta.tipo == TipoAlerta.evento_medios:
            texto = await medios.texto_alerta(session, p)
            return {"propuesta": p, "texto": texto, "aplicada": aplicada, "enlace": "prensa"}
        if alerta.tipo == TipoAlerta.bloqueo_abc:
            texto = p.contenido["resumen"]
            return {"propuesta": p, "texto": texto, "aplicada": aplicada, "enlace": "bloqueos"}
        return {"propuesta": p}
    if alerta.objeto_tipo == "caso":
        caso = await session.get(Caso, alerta.objeto_id)
        return {"caso": caso} if caso else None
    if alerta.objeto_tipo == "demanda":
        d = await session.get(Demanda, alerta.objeto_id)
        if d is None:
            return None
        caso = await session.get(Caso, d.caso_id)
        return {
            "objeto": f"La demanda N.º {d.numero}",
            "texto": d.texto,
            "plazo": plazo_efectivo(d),
            "plazo_interno": d.plazo_interno,
            "plazo_externo": d.plazo,
            "caso": caso,
            "asunto": "Demanda vencida",
            "asunto_por_vencer": "Demanda por vencer",
            "asunto_asignado": "Se le asignó una demanda",
            "asunto_devuelto": "Devolvieron una demanda",
            "asunto_respondido": "Respondieron una demanda",
        }
    c = await session.get(Compromiso, alerta.objeto_id)
    if c is None:
        return None
    caso = await session.scalar(
        select(Caso).join(Acuerdo, Acuerdo.caso_id == Caso.id).where(Acuerdo.id == c.acuerdo_id)
    )
    return {
        "objeto": "El compromiso",
        "texto": c.texto,
        "plazo": plazo_efectivo(c),
        "plazo_interno": c.plazo_interno,
        "plazo_externo": c.fecha_limite,
        "caso": caso,
        "asunto": "Compromiso vencido",
        "asunto_por_vencer": "Compromiso por vencer",
        "asunto_asignado": "Se le asignó un compromiso",
        "asunto_devuelto": "Devolvieron un compromiso",
        "asunto_respondido": "Respondieron un compromiso",
    }


def _mensaje_asignado(alerta: Alerta, ctx: dict, destinatario: dict) -> EmailMessage:
    caso = ctx["caso"]
    hdr = ""
    if caso.codice_expediente and ":" in caso.codice_expediente:
        nur = caso.codice_expediente.split(":", 1)[1]
        hdr = f"La nota llega por CÓDICE con la hoja de ruta {nur}.\n\n"
    if ctx["plazo_interno"]:
        plazo = f"Plazo interno: {_fecha(ctx['plazo_interno'])}\n\n"
    elif ctx["plazo_externo"]:
        plazo = f"Plazo: {_fecha(ctx['plazo_externo'])} (sin plazo interno)\n\n"
    else:
        plazo = ""
    msg = EmailMessage()
    msg["Subject"] = _asunto(f"[SIGC] {ctx['asunto_asignado']}: {caso.codigo}")
    msg["From"] = settings.smtp_from
    msg["To"] = destinatario["email"]
    msg.set_content(
        f"Hola {destinatario.get('nombre') or ''},\n\n"
        f"Se asignó a su unidad un elemento del caso {caso.codigo} «{caso.titulo}».\n\n"
        f"Texto: {ctx['texto']}\n\n"
        f"{plazo}"
        f"{hdr}"
        f"Ver el caso: {settings.sigc_url}/casos/{caso.id}\n\n"
        "Este aviso lo genera el SIGC automáticamente. No responda a este correo.\n"
    )
    return msg


async def _detalle_devolucion(session: AsyncSession, destinatario: dict) -> dict:
    unidad = await session.scalar(
        select(Entidad.nombre).where(Entidad.id == destinatario.get("unidad_id"))
    )
    motivo = (
        await session.get(MotivoDevolucion, destinatario["motivo"])
        if destinatario.get("motivo")
        else None
    )
    return {"unidad": unidad or "una unidad", "motivo": motivo.nombre if motivo else "sin motivo"}


def _mensaje_devuelto(ctx: dict, destinatario: dict) -> EmailMessage:
    caso = ctx["caso"]
    msg = EmailMessage()
    msg["Subject"] = _asunto(f"[SIGC] {ctx['asunto_devuelto']}: {caso.codigo}")
    msg["From"] = settings.smtp_from
    msg["To"] = destinatario["email"]
    msg.set_content(
        f"Hola {destinatario.get('nombre') or ''},\n\n"
        f"La unidad {ctx['unidad']} devolvió un elemento del caso {caso.codigo} "
        f"«{caso.titulo}».\n\n"
        f"Motivo: {ctx['motivo']}\n\n"
        f"Texto: {ctx['texto']}\n\n"
        f"Ver el caso: {settings.sigc_url}/casos/{caso.id}\n\n"
        "Este aviso lo genera el SIGC automáticamente. No responda a este correo.\n"
    )
    return msg


def _mensaje_respondido(ctx: dict, destinatario: dict) -> EmailMessage:
    caso = ctx["caso"]
    msg = EmailMessage()
    msg["Subject"] = _asunto(f"[SIGC] {ctx['asunto_respondido']}: {caso.codigo}")
    msg["From"] = settings.smtp_from
    msg["To"] = destinatario["email"]
    msg.set_content(
        f"Hola {destinatario.get('nombre') or ''},\n\n"
        f"La unidad {ctx['unidad']} respondió por CÓDICE un elemento del caso {caso.codigo} "
        f"«{caso.titulo}».\n\n"
        f"CITE: {destinatario.get('cite') or 'sin CITE'}\n\n"
        f"Texto: {ctx['texto']}\n\n"
        "Revise la respuesta y evalúe si satisface lo pedido.\n"
        f"Ver el caso: {settings.sigc_url}/casos/{caso.id}\n\n"
        "Este aviso lo genera el SIGC automáticamente. No responda a este correo.\n"
    )
    return msg


def _mensaje_observado(ctx: dict, destinatario: dict) -> EmailMessage:
    caso = ctx["caso"]
    msg = EmailMessage()
    msg["Subject"] = _asunto(f"[SIGC] Respuesta observada: {caso.codigo}")
    msg["From"] = settings.smtp_from
    msg["To"] = destinatario["email"]
    msg.set_content(
        f"Hola {destinatario.get('nombre') or ''},\n\n"
        f"El analista observó la respuesta de su unidad a un elemento del caso {caso.codigo} "
        f"«{caso.titulo}».\n\n"
        f"CITE: {destinatario.get('cite') or 'sin CITE'}\n"
        f"Resultado: {ctx['resultado_nombre']}\n\n"
        f"Texto: {ctx['texto']}\n\n"
        f"Ver el caso: {settings.sigc_url}/casos/{caso.id}\n\n"
        "Este aviso lo genera el SIGC automáticamente. No responda a este correo.\n"
    )
    return msg


def _mensaje_cerrar_codice(ctx: dict, destinatario: dict) -> EmailMessage:
    caso = ctx["caso"]
    msg = EmailMessage()
    msg["Subject"] = _asunto(f"[SIGC] Cerrar en CÓDICE: {caso.codigo}")
    msg["From"] = settings.smtp_from
    msg["To"] = destinatario["email"]
    hdrs = "\n".join(f"- {h}" for h in destinatario.get("hdrs", []))
    msg.set_content(
        f"Hola {destinatario.get('nombre') or ''},\n\n"
        f"Caso {caso.codigo} «{caso.titulo}».\n\n"
        "El caso pasó a vigilancia: todas sus demandas y compromisos están cumplidos. "
        "Cierre sus hojas de ruta en CÓDICE; el caso sigue en vigilancia en el SIGC.\n\n"
        f"Hojas de ruta:\n{hdrs}\n\n"
        f"Ver el caso: {settings.sigc_url}/casos/{caso.id}\n\n"
        "Este aviso lo genera el SIGC automáticamente. No responda a este correo.\n"
    )
    return msg


def _mensaje_inversion_trabada(ctx: dict, destinatario: dict) -> EmailMessage:
    caso = ctx["caso"]
    msg = EmailMessage()
    msg["Subject"] = _asunto(f"[SIGC] Obras trabadas en la zona del caso {caso.codigo}")
    msg["From"] = settings.smtp_from
    msg["To"] = destinatario["email"]
    motivos = "\n".join(f"- {m}: {n}" for m, n in destinatario.get("motivos", {}).items())
    msg.set_content(
        f"Hola {destinatario.get('nombre') or ''},\n\n"
        f"Hay {destinatario.get('n_trabadas', 0)} obras de inversión trabadas en la zona del caso "
        f"{caso.codigo} «{caso.titulo}».\n\n"
        f"Motivos:\n{motivos}\n\n"
        f"Ver el panorama de inversión: {settings.sigc_url}/casos/{caso.id}\n\n"
        "Este aviso lo genera el SIGC automáticamente. No responda a este correo.\n"
    )
    return msg


def _mensaje_proyecto_en_riesgo(ctx: dict, destinatario: dict) -> EmailMessage:
    p = ctx["proyecto"]
    msg = EmailMessage()
    msg["Subject"] = _asunto(f"[SIGC] Proyecto atrasado en zona de riesgo: {p.nombre}")
    msg["From"] = settings.smtp_from
    msg["To"] = destinatario["email"]
    msg.set_content(
        f"Hola {destinatario.get('nombre') or ''},\n\n"
        f"El proyecto «{p.nombre}» está atrasado y su municipio es zona de riesgo "
        f"({destinatario.get('motivo')}). Todavía no hay un caso abierto que lo cubra.\n\n"
        f"Ver el proyecto: {settings.sigc_url}/proyectos?id={p.id}\n\n"
        "Este aviso lo genera el SIGC automáticamente. No responda a este correo.\n"
    )
    return msg


def _mensaje_propuesta_nueva(ctx: dict, destinatario: dict) -> EmailMessage:
    c = ctx["propuesta"].contenido
    msg = EmailMessage()
    if ctx.get("caso"):  # opened or reactivated by the system: nothing to validate
        msg["Subject"] = _asunto(f"[SIGC] {ctx['texto']}")
        msg["From"] = settings.smtp_from
        msg["To"] = destinatario["email"]
        msg.set_content(
            f"Hola {destinatario.get('nombre') or ''},\n\n{ctx['texto']}.\n\n"
            f"Ver el caso: {settings.sigc_url}/casos/{ctx['caso'].id}\n\n"
            "Este aviso lo genera el SIGC automáticamente. No responda a este correo.\n"
        )
        return msg
    referencia = c.get("referencia") or "sin referencia"
    msg["Subject"] = _asunto(f"[SIGC] Pliego nuevo por validar: {referencia}")
    msg["From"] = settings.smtp_from
    msg["To"] = destinatario["email"]
    msg.set_content(
        f"Hola {destinatario.get('nombre') or ''},\n\n"
        "Llegó por CÓDICE un pliego que el SIGC propone registrar y espera su validación.\n\n"
        f"Referencia: {c.get('referencia') or 'sin referencia'}\n"
        f"Hoja de ruta: {c.get('nur') or 'sin hoja de ruta'}\n\n"
        f"Ver la bandeja de validación: {settings.sigc_url}/validacion\n\n"
        "Este aviso lo genera el SIGC automáticamente. No responda a este correo.\n"
    )
    return msg


def _mensaje_evento_medios(ctx: dict, destinatario: dict) -> EmailMessage:
    msg = EmailMessage()
    msg["Subject"] = _asunto(f"[SIGC] {ctx['texto']}")
    msg["From"] = settings.smtp_from
    msg["To"] = destinatario["email"]
    if ctx.get("aplicada"):  # applied by the system (decision 4): an analyst confirms it
        cuerpo = (
            "El SIGC ya lo registró; queda «sin verificar» hasta que un analista lo confirme "
            f"o pasen 24 horas sin corrección.\n\nVer: {settings.sigc_url}/{ctx['enlace']}"
        )
    else:
        cuerpo = (
            "El SIGC propone registrar el evento y espera su validación.\n\n"
            f"Ver la bandeja de validación: {settings.sigc_url}/validacion"
        )
    msg.set_content(
        f"Hola {destinatario.get('nombre') or ''},\n\n{ctx['texto']}. {cuerpo}\n\n"
        "Este aviso lo genera el SIGC automáticamente. No responda a este correo.\n"
    )
    return msg


def _mensaje_falta_documento(alerta: Alerta, ctx: dict, destinatario: dict) -> EmailMessage:
    c = ctx["propuesta"].contenido
    nur = c.get("nur") or "sin hoja de ruta"
    org = (c.get("deteccion") or {}).get("organizacion") or "organización sin identificar"
    critica = alerta.nivel == NivelAlerta.critica
    msg = EmailMessage()
    msg["Subject"] = _asunto(
        f"[SIGC] {'URGENTE: ' if critica else ''}Falta el escaneo de la hoja de ruta {nur}"
    )
    msg["From"] = settings.smtp_from
    msg["To"] = destinatario["email"]
    msg.set_content(
        f"Hola {destinatario.get('nombre') or ''},\n\n"
        f"Suba el escaneo de la hoja de ruta {nur} ({org}) para que el SIGC pueda leerlo.\n"
        + ("Lleva más de 3 días hábiles sin documento.\n" if critica else "")
        + f"\nSubir el documento: {settings.sigc_url}/validacion\n\n"
        "Este aviso lo genera el SIGC automáticamente. No responda a este correo.\n"
    )
    return msg


def _mensaje_hr_mal_ruteada(ctx: dict, destinatario: dict) -> EmailMessage:
    caso = ctx["caso"]
    fecha = date.fromisoformat(destinatario["fecha"])
    msg = EmailMessage()
    msg["Subject"] = _asunto(f"SIGC - Hoja de ruta en otra unidad: {caso.codigo}")
    msg["From"] = settings.smtp_from
    msg["To"] = destinatario["email"]
    msg.set_content(
        f"Hola {destinatario.get('nombre') or ''},\n\n"
        f"La hoja de ruta {destinatario['nur']} del caso {caso.codigo} · {caso.titulo} llegó a "
        f"{', '.join(destinatario['donde'])} el {_fecha(fecha)}. "
        f"Según el SIGC corresponde a {', '.join(destinatario['corresponde'])}. "
        "Si es así, derívela allí.\n\n"
        f"Ver el caso: {settings.sigc_url}/casos/{caso.id}\n\n"
        "Este aviso lo genera el SIGC automáticamente. No responda a este correo.\n"
    )
    return msg


_RESULTADO_BORRADOR = {
    "satisface": "atiende lo pedido",
    "parcial": "atiende lo pedido solo en parte",
    "no_satisface": "no atiende lo pedido",
}


def _mensaje_borrador_revisado(ctx: dict, destinatario: dict) -> EmailMessage:
    caso = ctx["caso"]
    falta = destinatario.get("falta") or []
    msg = EmailMessage()
    msg["Subject"] = _asunto(f"SIGC - Revisión de su borrador: {caso.codigo}")
    msg["From"] = settings.smtp_from
    msg["To"] = destinatario["email"]
    cuerpo = (
        f"Hola {destinatario.get('nombre') or ''},\n\n"
        f"Revisamos su borrador del caso {caso.codigo} · {caso.titulo}: "
        f"{_RESULTADO_BORRADOR.get(destinatario.get('resultado'), 'sin resultado')}.\n\n"
    )
    if falta:
        cuerpo += "Qué le falta:\n" + "\n".join(f"- {f}" for f in falta) + "\n\n"
    msg.set_content(
        quitar_contactos(cuerpo, ci=True)
        + f"Ver la revisión: {settings.sigc_url}/casos/{caso.id}\n\n"
        "Este aviso lo genera el SIGC automáticamente. No responda a este correo.\n"
    )
    return msg


def _mensaje_incumplido(ctx: dict, destinatario: dict) -> EmailMessage:
    caso = ctx["caso"]
    msg = EmailMessage()
    msg["Subject"] = _asunto(f"[SIGC] Elemento no cumplido: {caso.codigo}")
    msg["From"] = settings.smtp_from
    msg["To"] = destinatario["email"]
    msg.set_content(
        f"Hola {destinatario.get('nombre') or ''},\n\n"
        f"El caso {caso.codigo} «{caso.titulo}» se reactivó y un elemento a cargo de su unidad "
        "se marcó como no cumplido. Vuelve a su unidad para que lo atienda.\n\n"
        f"Motivo: {ctx['motivo_nombre']}\n\n"
        f"Texto: {ctx['texto']}\n\n"
        f"Plazo interno: {_fecha(ctx['plazo_interno'])}\n\n"
        f"Ver el caso: {settings.sigc_url}/casos/{caso.id}\n\n"
        "Este aviso lo genera el SIGC automáticamente. No responda a este correo.\n"
    )
    return msg


def texto_riesgo_alto(alerta: Alerta, codigo: str, por: str | None = None) -> str:
    """B3-25: says who set the level; no name means the system applied it."""
    nivel = "Crítico" if alerta.nivel == NivelAlerta.critica else "Alto"
    quien = f"validado por {por}" if por else "aplicado por el sistema"
    return f"Riesgo {nivel} {quien} en el caso {codigo}"


def _mensaje_resumen_diario(ctx: dict, destinatario: dict) -> EmailMessage:
    from app.services.resumen_diario import texto  # noqa: PLC0415  (cycle)

    msg = EmailMessage()
    msg["Subject"] = _asunto("[SIGC] Resumen del día: lo que espera su decisión")
    msg["From"] = settings.smtp_from
    msg["To"] = destinatario["email"]
    msg.set_content(
        f"Hola {destinatario.get('nombre') or ''},\n\n"
        "Esto es lo que hoy espera su decisión:\n\n"
        f"{texto(ctx['resumen'])}\n\n"
        f"Ir a Validación: {ctx['resumen']['enlace']}\n\n"
        "Este aviso lo genera el SIGC automáticamente. No responda a este correo.\n"
    )
    return msg


def _mensaje_riesgo_alto(alerta: Alerta, ctx: dict, destinatario: dict) -> EmailMessage:
    caso = ctx["caso"]
    texto = texto_riesgo_alto(alerta, caso.codigo, destinatario.get("por"))
    msg = EmailMessage()
    msg["Subject"] = _asunto(f"[SIGC] {texto}")
    msg["From"] = settings.smtp_from
    msg["To"] = destinatario["email"]
    msg.set_content(
        f"Hola {destinatario.get('nombre') or ''},\n\n"
        f"{texto} «{caso.titulo}».\n\n"
        "Revise el bloque de riesgo de la ficha: dice por qué y desde cuándo.\n"
        f"Ver el caso: {settings.sigc_url}/casos/{caso.id}\n\n"
        "Este aviso lo genera el SIGC automáticamente. No responda a este correo.\n"
    )
    return msg


def _mensaje_aprobacion_apagada(destinatario: dict) -> EmailMessage:
    from app.services.aprobacion_automatica import texto_apagada  # noqa: PLC0415  (cycle)

    texto = texto_apagada(destinatario.get("agente"), destinatario.get("objeto_tipo"))
    msg = EmailMessage()
    msg["Subject"] = _asunto(f"[SIGC] {texto}")
    msg["From"] = settings.smtp_from
    msg["To"] = destinatario["email"]
    msg.set_content(
        f"Hola {destinatario.get('nombre') or ''},\n\n"
        f"{texto}: sus propuestas vuelven a esperar la validación de un analista.\n\n"
        f"Motivo: {destinatario.get('motivo') or 'sin motivo'}\n\n"
        f"Ver el aprendizaje de los agentes: {settings.sigc_url}/aprendizaje\n\n"
        "Este aviso lo genera el SIGC automáticamente. No responda a este correo.\n"
    )
    return msg


def _mensaje_bloqueo(ctx: dict, destinatario: dict) -> EmailMessage:
    msg = EmailMessage()
    msg["Subject"] = _asunto(f"[SIGC] {ctx['texto'].split(chr(10))[0]}")
    msg["From"] = settings.smtp_from
    msg["To"] = destinatario["email"]
    msg.set_content(
        f"Hola {destinatario.get('nombre') or ''},\n\n{ctx['texto']}\n\n"
        "Este aviso lo genera el SIGC automáticamente. No responda a este correo.\n"
    )
    return msg


def _mensaje_reporte_urgente(alerta: Alerta, destinatario: dict) -> EmailMessage:
    msg = EmailMessage()
    parte = destinatario.get("asunto")  # the "parte de situación" carries its own subject
    msg["Subject"] = parte or _asunto(
        f"[SIGC] Reporte diario del {alerta.created_at.astimezone(LA_PAZ):%d/%m}: lo urgente de hoy"
    )
    msg["From"] = settings.smtp_from
    msg["To"] = destinatario["email"]
    msg.set_content(
        destinatario["texto"]
        if parte
        else f"{destinatario['texto']}\n\n"
        "Este aviso lo genera el SIGC automáticamente. No responda a este correo.\n"
    )
    if destinatario.get("html"):  # REPORTE_URGENTE_FORMATO=html: the text above is its fallback
        msg.add_alternative(destinatario["html"], subtype="html")
    if destinatario.get("pdf"):  # REPORTE_URGENTE_PDF: dashboard + the same three parts
        ruta = Path(settings.documentos_dir) / destinatario["pdf"]
        if ruta.is_file():
            msg.add_attachment(
                ruta.read_bytes(), maintype="application", subtype="pdf",
                filename=f"Reporte-SIGC-{alerta.created_at.astimezone(LA_PAZ):%Y-%m-%d}.pdf",
            )  # fmt: skip
        else:
            log.warning("reporte urgente: falta el PDF %s; sale sin adjunto", destinatario["pdf"])
    return msg


def _mensaje(alerta: Alerta, ctx: dict, destinatario: dict) -> EmailMessage:
    if alerta.tipo == TipoAlerta.reporte_urgente:
        return _mensaje_reporte_urgente(alerta, destinatario)
    if alerta.objeto_tipo == "evento":
        return _mensaje_bloqueo(ctx, destinatario)
    if alerta.tipo == TipoAlerta.proyecto_en_riesgo:
        return _mensaje_proyecto_en_riesgo(ctx, destinatario)
    if alerta.tipo == TipoAlerta.resumen_diario:
        return _mensaje_resumen_diario(ctx, destinatario)
    if alerta.tipo == TipoAlerta.aprobacion_apagada:
        return _mensaje_aprobacion_apagada(destinatario)
    if alerta.tipo == TipoAlerta.riesgo_alto:
        return _mensaje_riesgo_alto(alerta, ctx, destinatario)
    if alerta.tipo == TipoAlerta.inversion_trabada:
        return _mensaje_inversion_trabada(ctx, destinatario)
    if alerta.tipo == TipoAlerta.propuesta_nueva:
        return _mensaje_propuesta_nueva(ctx, destinatario)
    if alerta.tipo in (TipoAlerta.evento_medios, TipoAlerta.bloqueo_abc):
        return _mensaje_evento_medios(ctx, destinatario)
    if alerta.tipo == TipoAlerta.falta_documento:
        return _mensaje_falta_documento(alerta, ctx, destinatario)
    if alerta.tipo == TipoAlerta.hr_mal_ruteada:
        return _mensaje_hr_mal_ruteada(ctx, destinatario)
    if alerta.tipo == TipoAlerta.borrador_revisado:
        return _mensaje_borrador_revisado(ctx, destinatario)
    if alerta.tipo == TipoAlerta.incumplido:
        return _mensaje_incumplido(ctx, destinatario)
    if alerta.tipo == TipoAlerta.cerrar_codice:
        return _mensaje_cerrar_codice(ctx, destinatario)
    if alerta.tipo == TipoAlerta.observado:
        return _mensaje_observado(ctx, destinatario)
    if alerta.tipo == TipoAlerta.respondido:
        return _mensaje_respondido(ctx, destinatario)
    if alerta.tipo == TipoAlerta.asignado:
        return _mensaje_asignado(alerta, ctx, destinatario)
    if alerta.tipo == TipoAlerta.devuelto:
        return _mensaje_devuelto(ctx, destinatario)
    caso = ctx["caso"]
    vencido = alerta.tipo == TipoAlerta.vencido
    cuando = (
        f"venció el {_fecha(ctx['plazo'])} y sigue pendiente"
        if vencido
        else f"vence el {_fecha(ctx['plazo'])}"
    )
    msg = EmailMessage()
    asunto = ctx["asunto"] if vencido else ctx["asunto_por_vencer"]  # Spanish gender agreement
    msg["Subject"] = _asunto(f"[SIGC] {asunto}: {caso.codigo}")
    msg["From"] = settings.smtp_from
    msg["To"] = destinatario["email"]
    msg.set_content(
        f"Hola {destinatario.get('nombre') or ''},\n\n"
        f"{ctx['objeto']} del caso {caso.codigo} «{caso.titulo}» {cuando}.\n\n"
        f"Texto: {ctx['texto']}\n\n"
        f"Ver el caso: {settings.sigc_url}/casos/{caso.id}\n\n"
        "Este aviso lo genera el SIGC automáticamente. No responda a este correo.\n"
    )
    return msg


def _toca(d: dict, ahora_: datetime) -> bool:
    """False while the wait after a refusal has not run out."""
    return not d.get("no_antes") or datetime.fromisoformat(d["no_antes"]) <= ahora_


def _rechazado(d: dict, ahora_: datetime) -> None:
    d["intentos"] = d.get("intentos", 0) + 1
    if d["intentos"] >= _RECHAZOS_MAX:
        d["no_enviado"] = "rechazado"
    else:
        d["no_antes"] = (ahora_ + _ESPERA_RECHAZO * 2 ** (d["intentos"] - 1)).isoformat()


async def _avisar_rechazo(session: AsyncSession, alerta: Alerta, d: dict) -> None:
    """One in-app alert to the admins of the refused recipient's institution (rule 8)."""
    u = await session.get(Usuario, uuid.UUID(d["usuario_id"])) if d.get("usuario_id") else None
    if u is None or u.institucion_id is None:
        return
    admins = await session.scalars(
        select(Usuario).where(
            Usuario.activo, Usuario.rol == Rol.admin, Usuario.institucion_id == u.institucion_id
        )
    )
    detalle = f"El servidor de correo rechazó {d['email']} tras {_RECHAZOS_MAX} intentos"
    await session.execute(
        pg_insert(Alerta)
        .values(
            tipo=TipoAlerta.integracion_caida,
            nivel=NivelAlerta.advertencia,
            objeto_tipo="integracion",
            objeto_id=uuid.uuid5(alerta.id, d["usuario_id"]),
            destinatarios=[
                {
                    "usuario_id": str(a.id),
                    "email": a.email,
                    "nombre": a.nombre,
                    "integracion": "correo",
                    "detalle": detalle,
                }
                for a in admins
            ],  # fmt: skip
        )
        .on_conflict_do_nothing()
    )


async def _con_analistas(
    session: AsyncSession, alerta: Alerta, destinatarios: list[dict]
) -> list[dict]:
    """Every active analyst of the recipients' institution gets a copy of each alert (training:
    they must know everything). The copy reuses the first recipient's extras (cite, motive...).
    The daily report is excluded: generar already writes one per analyst."""
    if alerta.tipo == TipoAlerta.reporte_urgente or not destinatarios:
        return destinatarios
    ids = []
    for d in destinatarios:
        try:
            ids.append(uuid.UUID(str(d["usuario_id"])))
        except (KeyError, ValueError):
            continue
    if not ids:
        return destinatarios
    inst = await session.scalar(select(Usuario.institucion_id).where(Usuario.id.in_(ids)).limit(1))
    if inst is None:
        return destinatarios
    ya = {str(d.get("usuario_id")) for d in destinatarios}
    analistas = await session.execute(
        select(Usuario.id, Usuario.email, Usuario.nombre).where(
            Usuario.activo, Usuario.rol == Rol.analista, Usuario.institucion_id == inst
        )
    )
    extra = [
        {**destinatarios[0], "usuario_id": str(u.id), "email": u.email, "nombre": u.nombre,
         "enviado": False, "no_enviado": None, "grupo": False}
        for u in analistas if str(u.id) not in ya
    ]  # fmt: skip
    return [*destinatarios, *extra]


async def enviar_pendientes(session: AsyncSession, smtp=smtplib.SMTP) -> dict[str, int]:
    from app.services import reporte_grupo  # noqa: PLC0415

    if not settings.smtp_host and not settings.evolution_api_url:
        return {"enviadas": 0}
    enviadas = no_enviadas = 0
    # Deadline alerts keep the ladder's calendar (B3-07): outside office hours they stay pending
    # and go out, once, at the next opening. Everything else (pressure events too) goes at once.
    tipos = _CON_MENSAJE
    if not calendario.en_horario(dates.ahora()):
        tipos = tuple(t for t in _CON_MENSAJE if t not in _EN_HORARIO)
    pendientes = list(
        await session.scalars(
            select(Alerta.id).where(Alerta.enviada_at.is_(None), Alerta.tipo.in_(tipos))
        )
    )
    for alerta_id in pendientes:
        # One transaction per alert; SKIP LOCKED lets two overlapping runs split the work
        # instead of both mailing the same people.
        alerta = await session.scalar(
            select(Alerta)
            .where(Alerta.id == alerta_id, Alerta.enviada_at.is_(None), Alerta.tipo.in_(tipos))
            .with_for_update(skip_locked=True)
        )
        if alerta is None:
            continue
        ctx = await _contexto(session, alerta)
        destinatarios = await _con_analistas(
            session, alerta, [dict(d) for d in alerta.destinatarios]
        )
        ahora_ = dates.ahora()
        faltan = [
            d for d in destinatarios
            if ctx and d.get("email") and not d.get("enviado") and not d.get("no_enviado")
            and _toca(d, ahora_)
        ]  # fmt: skip
        cortados: list[dict] = []
        try:
            if faltan and settings.smtp_host:
                # Our own reads stay out of the measurement: only the mail server is timed and
                # only its failures count against it (B5-40).
                if alerta.tipo in (TipoAlerta.devuelto, TipoAlerta.respondido):
                    # Unit (and motive) are the same for every recipient.
                    ctx = ctx | await _detalle_devolucion(session, faltan[0])
                if alerta.tipo == TipoAlerta.observado:
                    ev = await session.get(EvaluacionRespuesta, faltan[0].get("resultado"))
                    ctx = ctx | {"resultado_nombre": ev.nombre if ev else "sin resultado"}
                if alerta.tipo == TipoAlerta.incumplido:
                    m = await session.get(MotivoIncumplimiento, faltan[0].get("motivo"))
                    ctx = ctx | {"motivo_nombre": m.nombre if m else "sin motivo"}
                # built before the server is opened: a bad header (ValueError) is ours
                mensajes = [(d, _mensaje(alerta, ctx, d)) for d in faltan]
                with medir("smtp"):
                    with smtp(settings.smtp_host, settings.smtp_port, timeout=30) as conexion:
                        if settings.smtp_starttls:
                            conexion.starttls(context=ssl.create_default_context())
                        if settings.smtp_user:
                            conexion.login(settings.smtp_user, settings.smtp_password)
                        for d, mensaje in mensajes:
                            try:
                                conexion.send_message(mensaje)
                                d["enviado"] = True  # never mailed again, even if others fail
                            except smtplib.SMTPRecipientsRefused:
                                log.warning("alerta %s: destinatario rechazado", alerta.id)
                                _rechazado(d, ahora_)
                                if d.get("no_enviado"):
                                    cortados.append(d)
        except (smtplib.SMTPException, OSError, ValueError) as e:  # ValueError: a bad header
            log.warning("alerta %s no enviada: %s", alerta.id, type(e).__name__)
        alerta.destinatarios = destinatarios
        for d in cortados:  # after the mail session: our own writes stay out of its measurement
            await _avisar_rechazo(session, alerta, d)
        completo = all(
            d.get("enviado") or d.get("no_enviado") or not d.get("email") for d in destinatarios
        )
        if not settings.smtp_host:
            completo = True  # no mail channel: the group copy (and the in-app alert) is all
        grupo_hecho = any(d.get("grupo") for d in destinatarios)
        if completo or not ctx:
            if not ctx:  # closed without mailing: on record as not sent, never as «enviada» (B6-15)
                motivo = "vencido" if alerta.tipo == TipoAlerta.reporte_urgente else "sin_contexto"
                for d in destinatarios:
                    if d.get("email") and not d.get("enviado"):
                        d["no_enviado"] = motivo
                log.info("alerta %s no enviada: %s", alerta.id, motivo.replace("_", " "))
                no_enviadas += 1
            else:
                enviadas += 1
            # The group copy goes once, when the alert is closed (Álvaro, 01/11).
            if not grupo_hecho:
                await reporte_grupo.enviar_alerta(session, alerta, ctx)
            alerta.enviada_at = ahora()  # also when nobody has an e-mail: in-app only
        elif not grupo_hecho and destinatarios:
            # The mail keeps retrying, but the group must not wait on the mail server.
            if await reporte_grupo.enviar_alerta(session, alerta, ctx):
                # a new list: autoflush inside enviar_alerta already wrote the old one
                alerta.destinatarios = [{**destinatarios[0], "grupo": True}, *destinatarios[1:]]
        await session.commit()
    return {"enviadas": enviadas, "no_enviadas": no_enviadas}
