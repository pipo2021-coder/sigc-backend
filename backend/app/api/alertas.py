"""In-app alert inbox: each user sees only the alerts addressed to them."""

import uuid

from fastapi import APIRouter, Depends, HTTPException, Response, status
from sqlalchemy import func, not_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.agents.llm import contactos_para
from app.api.deps import get_current_user
from app.core.dates import LA_PAZ, ahora, hoy_la_paz, plazo_efectivo
from app.core.db import get_session
from app.models import (
    Acuerdo,
    Alerta,
    Aviso,
    BorradorRespuesta,
    Cargo,
    Caso,
    Compromiso,
    Demanda,
    Entidad,
    Evento,
    MotivoDevolucion,
    MotivoIncumplimiento,
    Municipio,
    Propuesta,
    Proyecto,
    Seguimiento,
    Usuario,
)
from app.models.alerta import TipoAlerta
from app.services import aprobacion_automatica, aviso_bloqueos, escalamiento, medios

router = APIRouter(prefix="/alertas", tags=["alertas"])


def _mias(user: Usuario):
    return Alerta.destinatarios.contains([{"usuario_id": str(user.id)}])


def _leida(user: Usuario):
    return Alerta.leida_por.contains([str(user.id)])


async def _detalle(session: AsyncSession, a: Alerta, user: Usuario, unidades: dict) -> dict:
    """Unit/reason (devuelto), unit/CITE (respondido) or reason (incumplido), from this user's own
    recipient entry."""
    if a.tipo == TipoAlerta.cerrar_codice:
        mio = next((d for d in a.destinatarios if d.get("usuario_id") == str(user.id)), {})
        return {"hdrs": mio.get("hdrs", [])}
    if a.tipo == TipoAlerta.inversion_trabada:
        mio = next((d for d in a.destinatarios if d.get("usuario_id") == str(user.id)), {})
        return {"n_trabadas": mio.get("n_trabadas", 0), "motivos": mio.get("motivos", {})}
    if a.tipo == TipoAlerta.proyecto_en_riesgo:
        mio = next((d for d in a.destinatarios if d.get("usuario_id") == str(user.id)), {})
        return {"motivo": mio.get("motivo")}
    if a.tipo == TipoAlerta.alerta_conflicto:
        marca = (await escalamiento.en_conflicto(session, [a.objeto_id])).get(a.objeto_id)
        return {"cargo": marca and marca["cargo"]}
    if a.tipo == TipoAlerta.sin_whatsapp:
        cargo = await session.get(Cargo, a.objeto_id)
        return {"cargo": cargo.nombre if cargo else None}
    if a.tipo == TipoAlerta.escalamiento and a.objeto_tipo == "aviso":
        aviso = await session.get(Aviso, a.objeto_id)
        cargo = aviso and aviso.cargo_id and await session.get(Cargo, aviso.cargo_id)
        return {"cargo": cargo.nombre if cargo else None}
    if a.tipo == TipoAlerta.aprobacion_apagada:
        mio = next((d for d in a.destinatarios if d.get("usuario_id") == str(user.id)), {})
        return {"motivo": mio.get("motivo")}
    if a.tipo == TipoAlerta.integracion_caida:
        mio = next((d for d in a.destinatarios if d.get("usuario_id") == str(user.id)), {})
        return {"integracion": mio.get("integracion"), "detalle": mio.get("detalle")}
    if a.tipo == TipoAlerta.incumplido:
        mio = next((d for d in a.destinatarios if d.get("usuario_id") == str(user.id)), {})
        motivo = mio.get("motivo") and await session.get(MotivoIncumplimiento, mio["motivo"])
        return {"motivo": motivo.nombre if motivo else None}
    if a.tipo not in (TipoAlerta.devuelto, TipoAlerta.respondido, TipoAlerta.observado):
        return {}
    mio = next((d for d in a.destinatarios if d.get("usuario_id") == str(user.id)), {})
    out = {"unidad": unidades.get(mio.get("unidad_id"))}
    if a.tipo == TipoAlerta.observado:
        return {**out, "cite": mio.get("cite"), "resultado": mio.get("resultado")}
    if a.tipo == TipoAlerta.respondido:
        return {**out, "cite": mio.get("cite")}
    motivo = mio.get("motivo") and await session.get(MotivoDevolucion, mio["motivo"])
    return {**out, "motivo": motivo.nombre if motivo else None}


async def _objeto(session: AsyncSession, a: Alerta) -> dict:
    if a.objeto_tipo == "propuesta":
        p = await session.get(Propuesta, a.objeto_id)
        c = p.contenido if p else {}
        de_medios = a.tipo == TipoAlerta.evento_medios and p is not None
        return {
            "propuesta_id": str(a.objeto_id),
            "propuesta_tipo": p.objeto_tipo if p else None,
            "referencia": c.get("referencia"),
            "nur": c.get("nur"),
            "texto": await medios.texto_alerta(session, p)
            if de_medios
            else (c.get("resumen") if a.tipo == TipoAlerta.bloqueo_abc else None),
            "plazo": None, "plazo_externo": None, "caso": None,
        }  # fmt: skip
    if a.objeto_tipo == "aprobacion_automatica":
        d = a.destinatarios[0] if a.destinatarios else {}
        texto = aprobacion_automatica.texto_apagada(d.get("agente"), d.get("objeto_tipo"))
        return {"texto": texto, "plazo": None, "plazo_externo": None, "caso": None}
    if a.objeto_tipo == "evento":  # a blockade: its case, or none
        e = await session.get(Evento, a.objeto_id)
        caso = e and e.caso_id and await session.get(Caso, e.caso_id)
        return {
            "texto": await aviso_bloqueos.texto(session, e, a.tipo, hoy_la_paz()) if e else None,
            "plazo": None, "plazo_externo": None,
            "caso": {"id": str(caso.id), "codigo": caso.codigo, "titulo": caso.titulo}
            if caso else None,
        }  # fmt: skip
    if a.objeto_tipo == "proyecto":  # a delayed project in a risk zone: no case
        p = await session.get(Proyecto, a.objeto_id)
        mun = p and p.municipio_ine and await session.get(Municipio, p.municipio_ine)
        return {
            "texto": p and f"{p.nombre}" + (f" ({mun.nombre})" if mun else ""),
            "plazo": None, "plazo_externo": None, "caso": None,
            "proyecto": {"id": str(p.id), "nombre": p.nombre} if p else None,
        }  # fmt: skip
    if a.objeto_tipo == "usuario":  # the daily report / digest: no case, the text names the day
        dia = a.created_at.astimezone(LA_PAZ)
        texto = (
            f"Reporte diario del {dia:%d/%m}: lo urgente de hoy"
            if a.tipo == TipoAlerta.reporte_urgente
            else None
        )
        return {"texto": texto, "plazo": None, "plazo_externo": None, "caso": None}
    if a.objeto_tipo in ("integracion", "cargo"):
        return {"texto": None, "plazo": None, "plazo_externo": None, "caso": None}
    if a.objeto_tipo in ("caso", "aviso", "seguimiento", "borrador"):
        if a.objeto_tipo == "borrador":
            b = await session.get(BorradorRespuesta, a.objeto_id)
            d = b and await session.get(Demanda, b.demanda_id)
            caso = d and await session.get(Caso, d.caso_id)
        elif a.objeto_tipo in ("aviso", "seguimiento"):
            obj = await session.get(Aviso if a.objeto_tipo == "aviso" else Seguimiento, a.objeto_id)
            caso = obj and await session.get(Caso, obj.caso_id)
        else:
            caso = await session.get(Caso, a.objeto_id)
        texto, plazo, externo = (None,) * 3
    elif a.objeto_tipo == "demanda":
        d = await session.get(Demanda, a.objeto_id)
        caso = d and await session.get(Caso, d.caso_id)
        texto, plazo, externo = (d.texto, plazo_efectivo(d), d.plazo) if d else (None,) * 3
    else:
        c = await session.get(Compromiso, a.objeto_id)
        caso = c and await session.scalar(
            select(Caso).join(Acuerdo, Acuerdo.caso_id == Caso.id).where(Acuerdo.id == c.acuerdo_id)
        )
        texto, plazo, externo = (c.texto, plazo_efectivo(c), c.fecha_limite) if c else (None,) * 3
    return {
        "texto": texto,
        "plazo": plazo.isoformat() if plazo else None,
        "plazo_externo": externo.isoformat() if externo else None,
        "caso": (
            {"id": str(caso.id), "codigo": caso.codigo, "titulo": caso.titulo} if caso else None
        ),
    }


@router.get("")
async def listar(
    solo_no_leidas: bool = False,
    limit: int = 50,
    session: AsyncSession = Depends(get_session),
    user: Usuario = Depends(get_current_user),
):
    filtro = [_mias(user)] + ([not_(_leida(user))] if solo_no_leidas else [])
    alertas = await session.scalars(
        select(Alerta).where(*filtro).order_by(Alerta.created_at.desc()).limit(min(limit, 200))
    )
    alertas = list(alertas)
    ids = {
        uuid.UUID(d["unidad_id"])
        for a in alertas
        if a.tipo in (TipoAlerta.devuelto, TipoAlerta.respondido, TipoAlerta.observado)
        for d in a.destinatarios
        if d.get("usuario_id") == str(user.id) and d.get("unidad_id")
    }
    unidades = {
        str(i): n
        for i, n in (
            await session.execute(select(Entidad.id, Entidad.nombre).where(Entidad.id.in_(ids)))
        ).all()
    }
    items = [
        {
            "id": str(a.id),
            "tipo": a.tipo.value,
            "nivel": a.nivel.value,
            "objeto_tipo": a.objeto_tipo,
            "leida": str(user.id) in a.leida_por,
            "created_at": a.created_at.isoformat(),
            **await _objeto(session, a),
            **await _detalle(session, a, user, unidades),
        }
        for a in alertas
    ]
    return contactos_para(user.rol, {"items": items})  # rule 3 (B2-01): item and case texts


@router.get("/contador")
async def contador(
    session: AsyncSession = Depends(get_session), user: Usuario = Depends(get_current_user)
):
    total = await session.scalar(
        select(func.count()).select_from(Alerta).where(_mias(user), not_(_leida(user)))
    )
    return {"no_leidas": total}


@router.post("/{alerta_id}/leida", status_code=status.HTTP_204_NO_CONTENT)
async def marcar_leida(
    alerta_id: uuid.UUID,
    session: AsyncSession = Depends(get_session),
    user: Usuario = Depends(get_current_user),
):
    alerta = await session.scalar(
        select(Alerta).where(Alerta.id == alerta_id, _mias(user)).with_for_update()
    )
    if alerta is None:
        raise HTTPException(404, "Alerta no encontrada.")
    if str(user.id) not in alerta.leida_por:
        alerta.leida_por = [*alerta.leida_por, str(user.id)]
        alerta.leida_at = alerta.leida_at or ahora()
        await session.commit()
    return Response(status_code=status.HTTP_204_NO_CONTENT)
