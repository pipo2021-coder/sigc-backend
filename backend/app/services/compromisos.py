"""Demands and commitments by deadline: the Compromisos page and the room agenda (TV 3)."""

import uuid
from datetime import date

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.agents.deadlines.agent import evaluar
from app.api.deps import filtrar_casos, unidades_bajo
from app.core.config import settings
from app.core.dates import plazo_efectivo
from app.core.texto import normalizar
from app.models import Acuerdo, Caso, Compromiso, Demanda, Entidad, Municipio, Usuario
from app.models.base import Rol
from app.services.estados import (
    CASO_CERRADO,
    COMPROMISO_CERRADO,
    DEMANDA_SIN_RESPUESTA_PENDIENTE,
)

_CERRADO = {*DEMANDA_SIN_RESPUESTA_PENDIENTE, *COMPROMISO_CERRADO}


def situacion(estado, plazo, hoy) -> str:
    """Same rule as the deadlines agent, so the screen and the alerts never disagree."""
    if estado in _CERRADO:
        return "cerrado"
    if plazo is None:
        return "sin_plazo"
    tipo = evaluar(plazo, hoy, settings.alertas_dias_aviso)
    return tipo.value if tipo else "en_plazo"


# shortcut: filters and the summary run in Python over every visible item (hundreds today);
# move them to SQL with limit/offset if the commitments of many thousands of cases are listed.
async def listar(
    session: AsyncSession,
    user: Usuario,
    hoy: date,
    situacion_: str | None = None,
    entidad_id: uuid.UUID | None = None,
    tipo: str | None = None,
    q: str | None = None,
    devueltos: bool = False,
    departamento: str | None = None,
) -> dict:
    casos = filtrar_casos(select(Caso.id), user)
    if departamento is not None:  # the case's, as on the Tablero (B4-34)
        casos = casos.join(Municipio, Municipio.codigo_ine == Caso.municipio_ine).where(
            Municipio.departamento == departamento
        )
    casos = casos.scalar_subquery()
    demandas = await session.execute(
        select(Demanda, Caso, Entidad)
        .join(Caso, Caso.id == Demanda.caso_id)
        .outerjoin(Entidad, Entidad.id == Demanda.entidad_responsable_id)
        .where(Demanda.caso_id.in_(casos))
    )
    compromisos = await session.execute(
        select(Compromiso, Caso, Entidad, Acuerdo.es_cumplimiento)
        .join(Acuerdo, Acuerdo.id == Compromiso.acuerdo_id)
        .join(Caso, Caso.id == Acuerdo.caso_id)
        .outerjoin(Entidad, Entidad.id == Compromiso.entidad_responsable_id)
        .where(Acuerdo.caso_id.in_(casos))
    )
    filas = [("demanda", d, plazo_efectivo(d), d.plazo, c, e, False) for d, c, e in demandas] + [
        ("compromiso", k, plazo_efectivo(k), k.fecha_limite, c, e, f) for k, c, e, f in compromisos
    ]
    buscado = normalizar(q.strip()) if q and q.strip() else None

    orden = {"vencido": 0, "por_vencer": 1, "en_plazo": 2, "sin_plazo": 3, "cerrado": 4}
    items, resumen = [], dict.fromkeys(orden, 0)
    visibles = None  # a liaison sees only what is assigned to their unit or below
    if user.rol == Rol.entidad:
        visibles = set(await session.scalars(unidades_bajo(user.entidad_id)))
    for tipo_, obj, plazo, externo, caso, entidad, es_cumpl in filas:
        if visibles is not None and obj.entidad_responsable_id not in visibles:
            continue
        if entidad_id and obj.entidad_responsable_id != entidad_id:
            continue
        if tipo and tipo_ != tipo:
            continue
        # returned = sent back by its unit and not yet reassigned
        devuelto = obj.devuelto_at is not None and obj.entidad_responsable_id is None
        if devueltos and not devuelto:
            continue
        if buscado and buscado not in normalizar(f"{obj.texto} {caso.codigo} {caso.titulo}"):
            continue
        # A closed case's pendings are no longer overdue nor due (B4-01): they read as closed.
        s = "cerrado" if caso.estado == CASO_CERRADO else situacion(obj.estado, plazo, hoy)
        resumen[s] += 1
        if situacion_ and s != situacion_:
            continue
        items.append(
            {
                "id": str(obj.id),
                "tipo": tipo_,
                "texto": obj.texto,
                "estado": obj.estado.value,
                "situacion": s,
                "plazo": plazo.isoformat() if plazo else None,
                "plazo_externo": externo.isoformat() if externo else None,
                "entidad": {"id": str(entidad.id), "nombre": entidad.nombre} if entidad else None,
                "caso": {"id": str(caso.id), "codigo": caso.codigo, "titulo": caso.titulo},
                "es_cumplimiento": es_cumpl,
                "devuelto": {
                    "motivo": obj.devuelto_motivo,
                    "fecha": obj.devuelto_at.isoformat(),
                }
                if devuelto
                else None,
            }
        )
    items.sort(key=lambda i: (orden[i["situacion"]], i["plazo"] or "9999"))
    return {"resumen": resumen, "items": items}


async def unidades(session: AsyncSession, user: Usuario) -> list[dict]:
    """Units answerable for some point or commitment of the visible cases (filter options)."""
    casos = filtrar_casos(select(Caso.id), user).scalar_subquery()
    ids = select(Demanda.entidad_responsable_id).where(Demanda.caso_id.in_(casos)).union(
        select(Compromiso.entidad_responsable_id)
        .join(Acuerdo, Acuerdo.id == Compromiso.acuerdo_id)
        .where(Acuerdo.caso_id.in_(casos))
    )  # fmt: skip
    stmt = select(Entidad.id, Entidad.nombre, Entidad.sigla).where(Entidad.id.in_(ids))
    if user.rol == Rol.entidad:
        stmt = stmt.where(Entidad.id.in_(unidades_bajo(user.entidad_id)))
    filas = await session.execute(stmt.order_by(Entidad.nombre))
    return [{"id": str(i), "nombre": n, "sigla": g} for i, n, g in filas]
