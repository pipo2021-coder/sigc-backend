"""Alert and escalation messages for the WhatsApp groups (routing in `grupos_whatsapp`).
AVISO when the message informs, ALERTA when it demands action.
A failed send is logged, never raised."""

import logging
from datetime import date

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.agents.llm import quitar_contactos
from app.core.config import settings
from app.core.dates import hoy_la_paz
from app.integrations.whatsapp import WhatsApp
from app.models import Alerta, Compromiso, Demanda, Entidad
from app.models.alerta import NivelAlerta, TipoAlerta
from app.models.grupo_whatsapp import GrupoWhatsapp
from app.services.grupos_whatsapp import claves_para, enviar_a_grupos_estado

log = logging.getLogger("sigc.reporte_grupo")

ALERTA, AVISO, NOVEDAD = "🔴 ALERTA", "🟡 AVISO", "🟢 AVISO"
_ENCABEZADO = {
    TipoAlerta.por_vencer: (AVISO, "Plazo por vencer"),
    TipoAlerta.vencido: (ALERTA, "Plazo vencido"),
    TipoAlerta.asignado: (NOVEDAD, "Nuevo punto asignado"),
    TipoAlerta.devuelto: (AVISO, "Punto devuelto"),
    TipoAlerta.respondido: (NOVEDAD, "Respuesta registrada"),
    TipoAlerta.observado: (AVISO, "Respuesta observada"),
    TipoAlerta.cerrar_codice: (NOVEDAD, "Caso en vigilancia: cerrar la hoja de ruta"),
    TipoAlerta.incumplido: (ALERTA, "Compromiso no cumplido"),
    TipoAlerta.propuesta_nueva: (AVISO, "Propuesta de la IA por validar"),
    TipoAlerta.inversion_trabada: (ALERTA, "Inversión trabada"),
    TipoAlerta.alerta_conflicto: (ALERTA, "Conflicto"),
    TipoAlerta.escalamiento: (ALERTA, "Escalamiento"),
    TipoAlerta.aprobacion_apagada: (AVISO, "Aprobación automática apagada"),
    TipoAlerta.sin_whatsapp: (AVISO, "Cargo sin WhatsApp"),
    TipoAlerta.integracion_caida: (ALERTA, "Integración caída"),
    TipoAlerta.riesgo_alto: (ALERTA, "Riesgo alto"),
    TipoAlerta.falta_documento: (AVISO, "Falta subir un documento"),
    TipoAlerta.presupuesto_ia: (AVISO, "Presupuesto de IA"),
}
_QUE_HACER = {
    TipoAlerta.por_vencer: "responder el punto antes del plazo.",
    TipoAlerta.vencido: "responder el punto o registrar por qué sigue pendiente.",
    TipoAlerta.asignado: "la unidad responsable debe atenderlo dentro del plazo.",
    TipoAlerta.devuelto: "reasignar el punto a la unidad que corresponde.",
    TipoAlerta.respondido: "evaluar la respuesta en Validación.",
    TipoAlerta.observado: "la unidad debe completar su respuesta.",
    TipoAlerta.cerrar_codice: "cerrar la hoja de ruta en CÓDICE.",
    TipoAlerta.incumplido: "subir la evidencia del cumplimiento o registrar la nueva fecha.",
    TipoAlerta.propuesta_nueva: "revisar la propuesta en Validación.",
    TipoAlerta.falta_documento: "subir el documento desde la ficha del caso.",
    TipoAlerta.riesgo_alto: "revisar el caso y las medidas de atención.",
    TipoAlerta.alerta_conflicto: "revisar el caso: pasó a conflicto.",
}


def _fecha(d) -> str:
    return d.strftime("%d/%m/%Y") if d else "sin fecha"


def _dias(n: int) -> str:
    return "1 día" if abs(n) == 1 else f"{abs(n)} días"


def texto(alerta, ctx: dict | None, hoy: date | None = None, prefijo: str = "") -> str | None:
    """The group message for one alert; None for the types that have no group message."""
    if alerta.tipo not in _ENCABEZADO:
        return None
    hoy = hoy or hoy_la_paz()
    ctx = ctx or {}
    clase, titulo = _ENCABEZADO[alerta.tipo]
    if alerta.tipo == TipoAlerta.riesgo_alto and alerta.nivel == NivelAlerta.critica:
        titulo = "Riesgo crítico"
    lineas = [f"{clase} · {titulo}"]
    caso = ctx.get("caso")
    if caso is not None:
        lineas.append(f"Caso {caso.codigo} · {_sin_contactos(caso.titulo)}")
    if ctx.get("objeto") and ctx.get("texto"):
        lineas.append(f"{ctx['objeto']}: {_corto(_sin_contactos(ctx['texto']))}")
    if ctx.get("propuesta") is not None:
        lineas.append(f"Propuesta: {ctx['propuesta'].objeto_tipo}")
    if ctx.get("responsable"):
        lineas.append(f"Responsable: {ctx['responsable']}")
    plazo = ctx.get("plazo")
    if plazo:
        dias = (plazo - hoy).days
        if alerta.tipo == TipoAlerta.vencido or dias < 0:
            lineas.append(f"Venció: {_fecha(plazo)} (hace {_dias(dias)})")
        elif dias == 0:
            lineas.append(f"Vence: {_fecha(plazo)} (hoy)")
        else:
            lineas.append(f"Vence: {_fecha(plazo)} (en {_dias(dias)})")
    hacer = _QUE_HACER.get(alerta.tipo)
    if alerta.objeto_tipo == "compromiso" and alerta.tipo in (
        TipoAlerta.por_vencer,
        TipoAlerta.vencido,
    ):  # a commitment is not answered, it is fulfilled
        hacer = "subir la evidencia del cumplimiento o registrar la nueva fecha."
    if hacer:
        lineas.append(f"Qué hacer: {hacer}")
    if caso is not None:
        lineas.append(f"Ver: {settings.sigc_url}/casos/{caso.id}")
    elif ctx.get("propuesta") is not None:
        lineas.append(f"Ver: {settings.sigc_url}/validacion?propuesta={ctx['propuesta'].id}")
    cuerpo = "\n".join(lineas)
    return f"{prefijo}\n{cuerpo}" if prefijo else cuerpo


def texto_avisos(caso, avisos, prefijo: str = "") -> str:
    """The escalation notices of one case, merged into one ALERTA."""
    from app.services.envio_avisos import _componer  # noqa: PLC0415

    cuerpo = _componer(caso, list(avisos))
    cuerpo = cuerpo.split("\n", 1)[1].lstrip() if cuerpo.startswith("SIGC — ") else cuerpo
    texto_ = (
        f"{ALERTA} · Escalamiento\nCaso {caso.codigo} · {_sin_contactos(caso.titulo)}\n{cuerpo}"
    )
    return f"{prefijo}\n{texto_}" if prefijo else texto_


def _sin_contactos(texto_: str) -> str:
    """The group is read by people without `ver_contactos` (rule 3, B3-23)."""
    return quitar_contactos(texto_ or "", ci=True)


async def al_grupo(session: AsyncSession, institucion_id) -> bool:
    """Rule 8 as the daily report applies it (B3-23): the group gets copies only while a single
    institution has authorities, and only about that institution's cases."""
    from app.services.reporte_urgente import _instituciones_con_autoridad  # noqa: PLC0415

    instituciones = await _instituciones_con_autoridad(session)
    return len(instituciones) == 1 and institucion_id in (None, instituciones[0])


def _corto(texto_: str, n: int = 220) -> str:
    texto_ = " ".join(texto_.split())
    return texto_ if len(texto_) <= n else texto_[: n - 1] + "…"


async def _entidad_del_objeto(session: AsyncSession, alerta: Alerta):
    modelo = {"demanda": Demanda, "compromiso": Compromiso}.get(alerta.objeto_tipo)
    objeto = await session.get(modelo, alerta.objeto_id) if modelo else None
    return getattr(objeto, "entidad_responsable_id", None)


async def responsable(session: AsyncSession, alerta: Alerta) -> str | None:
    """Name of the unit assigned to the alert's demand or commitment, if any."""
    entidad_id = await _entidad_del_objeto(session, alerta)
    unidad = await session.get(Entidad, entidad_id) if entidad_id else None
    return unidad.nombre if unidad else None


async def hay_grupo(session: AsyncSession, clave: str = "autoridades") -> bool:
    """The group exists, is active and has a JID (the daily post is off otherwise)."""
    return bool(
        await session.scalar(
            select(GrupoWhatsapp.jid).where(GrupoWhatsapp.clave == clave, GrupoWhatsapp.activo)
        )
    )


async def enviar_estado(
    session: AsyncSession,
    texto_: str,
    claves: list[str] | None = None,
    whatsapp: WhatsApp | None = None,
) -> str:
    """Sends to the groups (default: autoridades) and says how it went: "enviado"; "fallo"
    (off, or clearly never left: safe to retry); "incierto" (it may be in a group)."""
    if not texto_:
        return "fallo"
    enviados, inciertos = await enviar_a_grupos_estado(
        session, claves or ["autoridades", "analistas"], texto_, whatsapp
    )
    return "enviado" if enviados else "incierto" if inciertos else "fallo"


async def enviar(
    session: AsyncSession,
    texto_: str,
    claves: list[str] | None = None,
    whatsapp: WhatsApp | None = None,
) -> bool:
    """Sends to the groups (default: autoridades); False when nothing was delivered."""
    return await enviar_estado(session, texto_, claves, whatsapp) == "enviado"


async def enviar_alerta(
    session: AsyncSession, alerta: Alerta, ctx: dict | None, prefijo: str = "", whatsapp=None
) -> bool:
    """The alert goes to its entity's group and to autoridades (admin too for system alerts)."""
    if ctx is None:
        return False
    caso = ctx.get("caso")
    if not await al_grupo(session, caso.institucion_propietaria_id if caso else None):
        return False
    entidad_id = await _entidad_del_objeto(session, alerta)
    claves = await claves_para(session, entidad_id=entidad_id, tipo_alerta=alerta.tipo)
    ctx = ctx | {"responsable": await responsable(session, alerta)}
    return await enviar(session, texto(alerta, ctx, prefijo=prefijo), claves, whatsapp)
