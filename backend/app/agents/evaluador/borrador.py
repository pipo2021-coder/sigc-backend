"""Draft-reply review: a unit's draft vs. what the demand asks, before it goes out by CÓDICE.

Advice only (spec 2026-11-02): it never proposes, answers, escalates or touches the demand; the
result lives in its own table and the author gets an alert (+ e-mail).
"""

import logging
import uuid
from pathlib import Path

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.agents import llm
from app.agents.evaluador.agent import MAX_TEXTO
from app.agents.evaluador.schema import RevisionBorrador
from app.core import dates
from app.core.audit import audit_bulk
from app.models import Alerta, BorradorRespuesta, Demanda, Documento, Usuario
from app.models.alerta import NivelAlerta, TipoAlerta
from app.models.borrador import EstadoBorrador
from app.services import almacen, gasto_ia

log = logging.getLogger("sigc.agents.evaluador")
AGENTE = "evaluador_borrador"
PROMPT_VERSION = "prompt_borrador_v1"
PROMPT_BORRADOR = (Path(__file__).parent / f"{PROMPT_VERSION}.md").read_text(encoding="utf-8")


def armar_usuario(pedido: str, texto: str, comentario: str | None) -> str:
    nota = f"\n\nCOMENTARIO DE LA UNIDAD:\n{comentario[:MAX_TEXTO]}" if comentario else ""
    return f"LO PEDIDO:\n{pedido[:MAX_TEXTO]}\n\nEL BORRADOR:\n{texto[:MAX_TEXTO]}{nota}"


async def _texto(session: AsyncSession, b: BorradorRespuesta) -> str:
    doc = await session.get(Documento, b.documento_id)
    return (await almacen.texto_de(session, doc)).texto.strip()


async def revisar_borrador(
    session: AsyncSession, borrador_id: uuid.UUID
) -> BorradorRespuesta | None:
    b = await session.scalar(
        select(BorradorRespuesta).where(BorradorRespuesta.id == borrador_id).with_for_update()
    )
    if b is None or b.estado != EstadoBorrador.revisando:
        return None  # a task retry must not review (or alert) twice
    try:
        if not await gasto_ia.presupuesto_disponible(session):
            raise ValueError("presupuesto de IA agotado")
        texto = await _texto(session, b)
        if not texto:
            raise ValueError("sin texto legible")
        demanda = await session.get(Demanda, b.demanda_id)
        res = await llm.completar_json(
            PROMPT_BORRADOR, armar_usuario(demanda.texto, texto, b.comentario),
            RevisionBorrador, agente=AGENTE,
        )  # fmt: skip
        if res.datos is None:
            raise ValueError("la salida no validó")
        revision = res.datos.model_dump(mode="json")
        b.revision, b.version_prompt = revision, PROMPT_VERSION
        b.estado, b.revisado_at = EstadoBorrador.listo, dates.ahora()
        autor = await session.get(Usuario, b.autor_id)
        r = await session.execute(
            pg_insert(Alerta)
            .values(
                tipo=TipoAlerta.borrador_revisado,
                nivel=NivelAlerta.info,
                objeto_tipo="borrador",
                objeto_id=b.id,
                destinatarios=[
                    {
                        "usuario_id": str(autor.id),
                        "email": autor.email,
                        "nombre": autor.nombre,
                        "resultado": revision["resultado"],
                        "falta": revision["falta"],
                    }
                ],
            )  # fmt: skip
            .on_conflict_do_nothing()
            .returning(Alerta.id)
        )
        if (fila := r.first()) is not None:
            audit_bulk(session, "alerta", {"agente": AGENTE, "borrador_revisado": [str(fila[0])]})
        await session.commit()
    except Exception as e:  # no text in the log; the unit sees "No se pudo revisar"
        log.warning(
            "evaluador borrador: %s", type(e).__name__, extra={"borrador": str(borrador_id)}
        )
        await session.rollback()
        b = await session.get(BorradorRespuesta, borrador_id)
        b.estado = EstadoBorrador.error
        await session.commit()
    return b
