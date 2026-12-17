"""Routes a notification to the WhatsApp groups of the entity it belongs to."""

import logging
import uuid

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.integrations.whatsapp import WhatsApp, WhatsAppError, WhatsAppIncierto
from app.models import Cargo, Entidad
from app.models.alerta import TipoAlerta
from app.models.grupo_whatsapp import GrupoWhatsapp
from app.services.cargos_core import _norm
from app.services.tuicion import VICEMINISTERIOS, clave_sigla

log = logging.getLogger(__name__)

SISTEMA = {
    TipoAlerta.integracion_caida,
    TipoAlerta.presupuesto_ia,
    TipoAlerta.aprobacion_apagada,
    TipoAlerta.propuesta_nueva,
}
MAX_TEXTO = 4000


async def _clave_vm(session: AsyncSession, cargo_id: uuid.UUID | None) -> str | None:
    """Climbs superior_id to the viceministerio and maps its unit name to vm:<SIGLA>."""
    vistos: set[uuid.UUID] = set()
    while cargo_id and cargo_id not in vistos:
        vistos.add(cargo_id)
        cargo = await session.get(Cargo, cargo_id)
        if cargo is None:
            return None
        if cargo.nivel == "viceministerio":
            unidad = _norm(cargo.unidad or "")
            for sigla, prefijo in VICEMINISTERIOS.items():
                if unidad.startswith(prefijo):
                    return f"vm:{sigla}"
            return None
        cargo_id = cargo.superior_id
    return None


async def claves_para(
    session: AsyncSession,
    *,
    entidad_id: uuid.UUID | None = None,
    cargo_id: uuid.UUID | None = None,
    tipo_alerta: TipoAlerta | None = None,
) -> list[str]:
    """Group keys for a message: authorities always, the entity's (or its viceministerio's)
    group when known, and administrators for system alerts."""
    claves = ["autoridades", "analistas"]
    if tipo_alerta in SISTEMA:
        claves.append("admin")
    cargo = await session.get(Cargo, cargo_id) if cargo_id else None
    if entidad_id is None and cargo is not None:
        entidad_id = cargo.institucion_id
    entidad = await session.get(Entidad, entidad_id) if entidad_id else None
    destino = None
    if entidad is not None and entidad.sigla:
        propia = clave_sigla(entidad.sigla)
        existentes = await session.scalars(
            select(GrupoWhatsapp.clave).where(GrupoWhatsapp.clave.like("ent:%"))
        )
        destino = next((c for c in existentes if _norm(c[4:]) == propia), None)
    if destino is None and entidad is not None:
        destino = await _clave_vm(session, entidad.cargo_tutor_id)
    if destino is None and entidad is not None:
        # an office unit (CÓDICE) is linked to its cargo by oficina id
        for col in ("codice_v2_oficina_id", "codice_oficina_id"):
            oficina = getattr(entidad, col)
            if oficina is not None and destino is None:
                hijo = await session.scalar(
                    select(Cargo.id).where(getattr(Cargo, col) == oficina).limit(1)
                )
                destino = await _clave_vm(session, hijo)
    if destino is None:
        destino = await _clave_vm(session, cargo_id)
    if destino:
        claves.insert(1, destino)
    return claves


def _recortar(texto: str) -> str:
    if len(texto) <= MAX_TEXTO:
        return texto
    cuerpo, _, ver = texto.rpartition("\n")
    if not ver.startswith("Ver:"):
        return texto[: MAX_TEXTO - 1] + "…"
    return cuerpo[: MAX_TEXTO - len(ver) - 2] + "…\n" + ver


async def enviar_a_grupos_estado(
    session: AsyncSession, claves: list[str], texto: str, whatsapp: WhatsApp | None = None
) -> tuple[int, int]:
    """Sends to each group that has a JID; returns (received, unconfirmed). One failure
    never stops the others; "unconfirmed" = it left and no clear answer came back."""
    whatsapp = whatsapp or WhatsApp()
    grupos = {
        g.clave: g
        for g in await session.scalars(select(GrupoWhatsapp).where(GrupoWhatsapp.clave.in_(claves)))
    }
    texto = _recortar(texto)
    enviados = inciertos = 0
    for clave in claves:
        g = grupos.get(clave)
        if g is None or not g.activo or not g.jid:
            log.warning("whatsapp group %s has no JID; message not sent", clave)
            continue
        try:
            await whatsapp.enviar(g.jid, texto)
            enviados += 1
        except WhatsAppIncierto as e:
            inciertos += 1
            log.warning("whatsapp group %s unconfirmed: %s", clave, e)
        except WhatsAppError as e:
            log.warning("whatsapp group %s failed: %s", clave, e)
    return enviados, inciertos


async def enviar_a_grupos(
    session: AsyncSession, claves: list[str], texto: str, whatsapp: WhatsApp | None = None
) -> int:
    """How many groups received it."""
    return (await enviar_a_grupos_estado(session, claves, texto, whatsapp))[0]
