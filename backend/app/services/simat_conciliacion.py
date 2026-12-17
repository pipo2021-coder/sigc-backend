"""Daily SIGC <-> SIMAT comparison. Read-only against the SIMAT (rule 6); the result replaces
`simat_diferencia` on every run and nothing is ever fixed on its own."""

import logging
import re
from datetime import date, datetime

import pymysql
from sqlalchemy import delete, func, insert, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.agents.llm import quitar_contactos
from app.core.audit import audit_bulk
from app.core.config import settings
from app.core.dates import LA_PAZ
from app.integrations.simat.escritura import connect_escritura
from app.models import Caso, SimatDiferencia, SimatVinculo, SyncSimat, SyncSimatEnvio
from app.models.sync import EstadoSync
from app.services.simat_envio import PK, _clave, _clave_principal, _objetos
from app.services.simat_mapeo import registros

log = logging.getLogger("sigc.simat_conciliacion")
# Assigned by the SIMAT or by the sender, never compared.
IGNORAR = frozenset({"idusuario", "fecharegistro", "identificadorcda", "alarmfecha"})
_FECHA = re.compile(r"^(\d{4}-\d\d-\d\d)( 00:00:00)?$")
_LOTE = 500


def _norm(valor) -> str:
    """Whitespace collapsed, dates as ISO (midnight times as plain dates), contacts blanked."""
    if valor is None:
        return ""
    if isinstance(valor, datetime):
        valor = valor.strftime("%Y-%m-%d %H:%M:%S")
    elif isinstance(valor, date):
        valor = valor.isoformat()
    texto = " ".join(quitar_contactos(str(valor)).split())
    return m.group(1) if (m := _FECHA.match(texto)) else texto


def _solo_lectura(conexion) -> None:
    with conexion.cursor() as cur:
        cur.execute("START TRANSACTION READ ONLY")


def _leer(conexion, vinculos: list[SimatVinculo]) -> dict:
    """(tabla, simat id) -> the SIMAT row, for every linked row that still exists."""
    por_tabla: dict = {}
    for v in vinculos:
        por_tabla.setdefault(v.tabla, set()).add(v.simat_id)
    filas = {}
    _solo_lectura(conexion)
    with conexion.cursor() as cur:
        for tabla, ids in por_tabla.items():
            ids = sorted(ids)
            for i in range(0, len(ids), _LOTE):
                lote = ids[i : i + _LOTE]
                marcas = ", ".join(["%s"] * len(lote))
                cur.execute(
                    f"SELECT * FROM `{tabla}` WHERE `{PK[tabla]}` IN ({marcas})",  # noqa: S608
                    lote,
                )
                filas.update({(tabla, r[PK[tabla]]): r for r in cur.fetchall()})
    conexion.rollback()
    return filas


async def _enviado(session, caso_id) -> tuple[dict, datetime] | None:
    """What was actually sent: the last `enviado` row's payload and its send time."""
    fila = (
        await session.execute(
            select(SyncSimat, func.max(SyncSimatEnvio.fecha))
            .join(SyncSimatEnvio, SyncSimatEnvio.sync_id == SyncSimat.id)
            .where(
                SyncSimat.objeto_tipo == "caso",
                SyncSimat.objeto_id == caso_id,
                SyncSimat.estado == EstadoSync.enviado,
                SyncSimatEnvio.resultado == "ok",
            )
            .group_by(SyncSimat.id)
            .order_by(SyncSimat.created_at.desc())
            .limit(1)
        )
    ).first()
    return (fila[0].payload, fila[1]) if fila else None


async def _esperado(session, caso_id, vinculos: list[SimatVinculo]) -> dict:
    """Link id -> the column values of the last send (its payload mapped at its send time).
    Empty when the case was never sent or vanished."""
    if await session.get(Caso, caso_id) is None or not (env := await _enviado(session, caso_id)):
        return {}
    foto, momento = env
    ahora = momento.astimezone(LA_PAZ).replace(tzinfo=None)
    regs = registros(foto, ahora, settings.simat_usuario_id, settings.simat_institucion_texto)
    objetos = _objetos(foto)
    por_clave = {_clave(v.tabla, v.objeto_tipo, v.objeto_id, v.simat_tipo): v for v in vinculos}
    esperado = {}
    for reg in regs:
        clave = _clave_principal(reg, caso_id, objetos, por_clave)
        if clave in por_clave:
            esperado[por_clave[clave].id] = reg.principal
        for h in reg.hijas:
            v = por_clave.get(_clave(h.tabla, h.objeto_tipo, h.objeto_id))
            if v:
                esperado[v.id] = h.valores
    return esperado


def _dif(caso_id, v, tipo, columna=None, sigc=None, simat=None) -> dict:
    cortar = lambda x: None if x is None else x[:200]  # noqa: E731
    return {
        "caso_id": caso_id, "tabla": v.tabla, "simat_id": v.simat_id, "tipo": tipo,
        "columna": columna, "valor_sigc": cortar(sigc), "valor_simat": cortar(simat),
    }  # fmt: skip


CONCILIAR_FALLIDA = "conciliar_fallida"  # auditoria.accion of a comparison the SIMAT did not answer


async def conciliar(session: AsyncSession, conexion_factory=connect_escritura) -> dict:
    vinculos = list(
        await session.scalars(
            select(SimatVinculo).where(
                SimatVinculo.simat_id.is_not(None), SimatVinculo.tabla.in_(tuple(PK))
            )
        )
    )
    try:
        conexion = conexion_factory()
        try:
            filas = _leer(conexion, vinculos)
        finally:
            conexion.close()
    except pymysql.err.MySQLError as e:  # the previous result stays
        log.warning("simat.conciliar omitido: SIMAT no disponible (%s)", e)
        # Its own trace: sends open the SIMAT through the same measured connection, so the last
        # row of that connection does not say whether the comparison ran (Calidad de datos).
        audit_bulk(
            session, "simat_diferencia", {"error": type(e).__name__}, accion=CONCILIAR_FALLIDA
        )
        await session.commit()
        return {"omitido": 1}

    difs: list[dict] = []
    propios: dict = {}
    for v in vinculos:
        if (v.tabla, v.simat_id) not in filas:
            difs.append(_dif(v.caso_id, v, "falta_en_simat"))
        elif v.origen == "sigc":  # migrated links only check existence
            propios.setdefault(v.caso_id, []).append(v)
    for caso_id, vs in propios.items():
        esperado = await _esperado(session, caso_id, vs)
        for v in vs:
            for col, valor in (esperado.get(v.id) or {}).items():
                sigc, simat = _norm(valor), _norm(filas[(v.tabla, v.simat_id)].get(col))
                if col not in IGNORAR and sigc != simat:
                    difs.append(_dif(caso_id, v, "campo_distinto", col, sigc, simat))
    pendientes = await session.scalars(
        select(SyncSimat.objeto_id)
        .where(
            SyncSimat.objeto_tipo == "caso",
            SyncSimat.estado.in_((EstadoSync.pendiente, EstadoSync.error)),
        )
        .distinct()
    )
    for caso_id in pendientes:
        difs.append(
            {"caso_id": caso_id, "tabla": "sync_simat", "simat_id": None,
             "tipo": "pendiente_de_envio"}
        )  # fmt: skip

    existentes = set(await session.scalars(select(Caso.id)))
    difs = [d for d in difs if d["caso_id"] in existentes]  # a case deleted meanwhile
    await session.execute(delete(SimatDiferencia))
    if difs:
        await session.execute(insert(SimatDiferencia), difs)
    cuenta = {t: sum(d["tipo"] == t for d in difs) for t in {d["tipo"] for d in difs}}
    audit_bulk(session, "simat_diferencia", {"total": len(difs), **cuenta}, accion="conciliar")
    await session.commit()
    return {"total": len(difs), **cuenta}


async def _ultima(session: AsyncSession, accion: str) -> datetime | None:
    from app.models import Auditoria

    return await session.scalar(
        select(func.max(Auditoria.fecha)).where(
            Auditoria.objeto_tipo == "simat_diferencia", Auditoria.accion == accion
        )
    )


async def ultima_comparacion(session: AsyncSession) -> datetime | None:
    return await _ultima(session, "conciliar")


async def ultimo_fallo_comparacion(session: AsyncSession) -> datetime | None:
    """When a comparison was last skipped because the SIMAT did not answer."""
    return await _ultima(session, CONCILIAR_FALLIDA)
