"""The case as plain text for the risk agent: organizations as actors (rule 3), full free text
including contacts (Álvaro, 2026-10-30)."""

from datetime import datetime

from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core import dates
from app.core.dates import LA_PAZ
from app.models import (
    Acuerdo,
    Caso,
    CasoActor,
    CasoDocumento,
    Compromiso,
    Demanda,
    Documento,
    Escalamiento,
    Evento,
    Organizacion,
    Respuesta,
    Seguimiento,
)
from app.models.caso import RolActor
from app.services import almacen

MAX_DOCUMENTO = 12_000
DOCUMENTOS = ("pliego", "acta")


async def texto_del_caso(session: AsyncSession, caso: Caso, ahora: datetime | None = None) -> str:
    ahora = ahora or dates.ahora().astimezone(LA_PAZ)
    partes = [f"CASO: {caso.titulo}", f"DESCRIPCIÓN: {caso.descripcion or caso.detalle or '-'}"]

    orgs = await session.scalars(
        select(Organizacion.nombre_normalizado)
        .join(CasoActor, CasoActor.organizacion_id == Organizacion.id)
        .where(CasoActor.caso_id == caso.id, CasoActor.rol == RolActor.demandante)
        .order_by(Organizacion.nombre_normalizado)
    )
    partes.append("ORGANIZACIONES QUE DEMANDAN: " + (", ".join(orgs) or "-"))

    demandas = (
        await session.scalars(
            select(Demanda).where(Demanda.caso_id == caso.id).order_by(Demanda.numero)
        )
    ).all()
    partes.append("DEMANDAS:")
    partes += [
        f"- {d.numero}. {d.texto} [{d.estado.value}, plazo {d.plazo or '-'}]" for d in demandas
    ]

    compromisos = (
        await session.execute(
            select(Compromiso, Acuerdo.fecha_firma)
            .join(Acuerdo, Acuerdo.id == Compromiso.acuerdo_id)
            .where(Acuerdo.caso_id == caso.id)
            .order_by(Acuerdo.fecha_firma, Compromiso.created_at)
        )
    ).all()
    partes.append("ACUERDOS Y COMPROMISOS:")
    partes += [
        f"- (acuerdo {firma or '-'}) {c.texto} [{c.estado.value}, límite {c.fecha_limite or '-'}]"
        for c, firma in compromisos
    ]

    segs = await session.scalars(
        select(Seguimiento)
        .where(Seguimiento.caso_id == caso.id)
        .order_by(Seguimiento.fecha.desc().nulls_last(), Seguimiento.created_at.desc())
        .limit(10)
    )
    partes.append("ÚLTIMOS SEGUIMIENTOS:")
    partes += [
        f"- {s.fecha or '-'}: {s.situacion or '-'} [fase {s.fase or '-'}, tendencia "
        f"{s.tendencia or '-'}, presión {s.medida_presion_id or '-'}]"
        for s in segs
    ]

    eventos = await session.scalars(
        select(Evento)
        .where(Evento.caso_id == caso.id, Evento.fusionado_en_id.is_(None))
        .order_by(Evento.inicio.nulls_last())
    )
    partes.append("EVENTOS:")
    partes += [
        f"- {e.tipo_evento_id} [{e.estado.value}] {e.inicio or '-'} a {e.fin or '-'}, "
        f"ruta {e.ruta or '-'}"
        for e in eventos
    ]

    escs = await session.scalars(
        select(Escalamiento).where(
            Escalamiento.caso_id == caso.id, Escalamiento.resuelto_at.is_(None)
        )
    )
    partes.append("ESCALAMIENTOS ABIERTOS:")
    partes += [
        f"- nivel {e.escalon}, {(ahora - e.iniciado_at).days} días abierto, motivo {e.motivo.value}"
        for e in escs
    ]

    primera = await session.scalar(
        select(func.min(Respuesta.fecha)).where(
            or_(
                Respuesta.demanda_id.in_(select(Demanda.id).where(Demanda.caso_id == caso.id)),
                Respuesta.compromiso_id.in_(
                    select(Compromiso.id)
                    .join(Acuerdo, Acuerdo.id == Compromiso.acuerdo_id)
                    .where(Acuerdo.caso_id == caso.id)
                ),
            )
        )
    )
    partes.append(f"PRIMERA RESPUESTA DEL ESTADO: {primera or 'ninguna'}")

    doc = (
        await session.scalars(
            select(Documento)
            .join(CasoDocumento, CasoDocumento.documento_id == Documento.id)
            .where(CasoDocumento.caso_id == caso.id, Documento.tipo.in_(DOCUMENTOS))
            .order_by(CasoDocumento.created_at.desc())
            .limit(1)
        )
    ).first()
    if doc:
        try:
            cuerpo = (await almacen.texto_de(session, doc)).texto.strip()
        except Exception:  # missing file or OCR failure: the file's data fields still score
            cuerpo = ""
        if cuerpo:
            partes.append(f"DOCUMENTO ({doc.tipo}):\n{cuerpo[:MAX_DOCUMENTO]}")
    return "\n".join(partes)  # full text, contacts included (Álvaro, 2026-10-30)
