"""SIGC -> SIMAT sender: id correspondence (`simat_vinculo`) and the writer itself."""

import contextlib
import logging
import uuid
from collections import Counter

import pymysql
from sqlalchemy import exists, func, literal_column, or_, select, text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from app.core import dates
from app.core.audit import audit_bulk
from app.core.config import settings
from app.core.dates import LA_PAZ
from app.core.db import engine
from app.integrations.simat.escritura import connect_escritura
from app.models import Caso, SimatVinculo, SyncSimat, SyncSimatEnvio
from app.models.sync import EstadoSync
from app.services.simat_mapeo import ESTADO_PUNTO, Fila, Registro, identificador, registros
from app.services.sync_simat import LOCK_KEY as LOCK_ENCOLAR
from app.services.sync_simat import corte_envio, envio_listo

# Same SQL as migration 0042 (kept as a copy there on purpose: migrations must not import services).
_SEMBRAR = (
    """
    INSERT INTO simat_vinculo (caso_id, objeto_tipo, objeto_id, tabla, simat_tipo, simat_id, origen)
    SELECT c.id, 'caso', c.id, 'principal',
           (SELECT NULLIF(upper(s.payload->>'tipo'), '') FROM staging_simat_caso s
             WHERE s.payload->>'id' = c.simat_id::text ORDER BY s.created_at LIMIT 1),
           c.simat_id, 'simat'
      FROM caso c WHERE c.simat_id IS NOT NULL
    ON CONFLICT DO NOTHING
    """,
    """
    INSERT INTO simat_vinculo (caso_id, objeto_tipo, objeto_id, tabla, simat_tipo, simat_id, origen)
    SELECT d.caso_id, 'demanda', d.id, 'demandapunto', NULL, d.simat_punto_id, 'simat'
      FROM demanda d WHERE d.simat_punto_id IS NOT NULL
    ON CONFLICT DO NOTHING
    """,
)


async def sembrar_vinculos(session: AsyncSession) -> int:
    """Link already-migrated cases and demands to their SIMAT rows. Idempotent; returns inserts."""
    n = 0
    for sql in _SEMBRAR:
        n += (await session.execute(text(sql))).rowcount
    if n:
        audit_bulk(session, "simat_vinculo", {"insertados": n}, accion="siembra")
    return n


# --- Sender -------------------------------------------------------------------------------------

LOCK_KEY = 4_200_123  # one sender at a time (Beat + `make simat-enviar`)
CAIDO = (pymysql.err.OperationalError, pymysql.err.InterfaceError)  # a failed connect: retry
# Server errnos worth retrying: too many connections, shutdown, lock wait, deadlock, read-only,
# max_user_connections... (client-side 2xxx are handled apart).
REINTENTABLES = frozenset({1040, 1053, 1205, 1213, 1317, 1927})
TIPO_DESCONOCIDO = "Tipo SIMAT desconocido del caso migrado; revíselo a mano."
PK = {
    "principal": "idprincipal",
    "demandapunto": "iddemandapunto",
    "demandaseguimiento": "iddemandaseguimiento",
    "seguimiento": "idseguimiento",
    "conveniopunto": "idconveniopunto",
    "convenioseguimiento": "idconvenioseguimiento",
}
# Child table -> (parent table, column holding the parent's id).
PADRE = {
    "demandaseguimiento": ("demandapunto", "iddemandapto"),
    "convenioseguimiento": ("conveniopunto", "idconveniopunto"),
}
# Parent (principal by its tipo, or a point table) -> the child table its watermark covers.
HIJAS = {
    "DEMANDA": "demandapunto",
    "ACUERDO": "conveniopunto",
    "CONFLICTO": "seguimiento",
    "demandapunto": "demandaseguimiento",
    "conveniopunto": "convenioseguimiento",
}
ESTADO_SIGC = "Estado actualizado por el SIGC"
UNO_A_UNO = ("demanda", "convenio")  # no PK: one row per idprincipal
ACTUALIZABLES = ("activo", "Actor", "Actor1", "descripcion", "identidad", "entidadsigla")
log = logging.getLogger("sigc.simat_envio")


def _reintentable(e: Exception) -> bool:
    """SIMAT unreachable or busy. pymysql maps every unmapped server errno to OperationalError,
    data errors included (1364, 1292, 1054, 4025...): those are `error`, never retried forever."""
    if isinstance(e, pymysql.err.InterfaceError):
        return True
    if not isinstance(e, pymysql.err.OperationalError) or not e.args:
        return False
    errno = e.args[0]
    return isinstance(errno, int) and (2000 <= errno < 3000 or errno in REINTENTABLES)


def _clave(tabla, objeto_tipo, objeto_id, simat_tipo=None) -> tuple:
    return (tabla, objeto_tipo, str(objeto_id) if objeto_id else None, simat_tipo)


def _objetos(foto: dict) -> dict:
    """(objeto_tipo, id) -> the snapshot object, to know each one's origen (and state)."""
    idx = {}
    for d in foto.get("demandas", []):
        idx[("demanda", d["id"])] = d
        idx.update({("respuesta", r["id"]): r for r in d.get("respuestas", [])})
    for a in foto.get("acuerdos", []):
        idx[("acuerdo", a["id"])] = a
        for c in a["compromisos"]:
            idx[("compromiso", c["id"])] = c
            idx.update({("respuesta", r["id"]): r for r in c.get("respuestas", [])})
    idx.update({("seguimiento", s["id"]): s for s in foto.get("seguimientos", [])})
    return idx


def _migrado(objetos, objeto_tipo, objeto_id) -> bool:
    return (objetos.get((objeto_tipo, objeto_id)) or {}).get("origen") == "simat"


def _insert(cur, tabla: str, valores: dict) -> int:
    cols = ", ".join(f"`{c}`" for c in valores)
    marcas = ", ".join(["%s"] * len(valores))
    sql = f"INSERT INTO `{tabla}` ({cols}) VALUES ({marcas})"  # noqa: S608 names from the mapper
    cur.execute(sql, list(valores.values()))
    return cur.lastrowid


def _update(cur, tabla: str, columna: str, id_: int, valores: dict) -> None:
    valores = {k: v for k, v in valores.items() if k != "idusuario"}  # who created it stays
    sets = ", ".join(f"`{c}` = %s" for c in valores)
    sql = f"UPDATE `{tabla}` SET {sets} WHERE `{columna}` = %s"  # noqa: S608 names from the mapper
    cur.execute(sql, [*valores.values(), id_])


def _uno(cur, sql: str, *args):
    cur.execute(sql, args)
    return cur.fetchone()


async def _identificador(session, cur, tipo, ahora, usados: set) -> str:
    """Free in the SIMAT and among the SIGC reservations (a reservation may not be written yet)."""
    while True:
        ident = identificador(tipo, ahora, usados)
        usados.add(ident)
        en_simat = _uno(cur, "SELECT 1 FROM principal WHERE identificadorcda = %s", ident)
        reservado = await session.scalar(
            select(SimatVinculo.id).where(SimatVinculo.identificador == ident).limit(1)
        )
        if not en_simat and not reservado:
            return ident


def _clave_principal(reg: Registro, caso_id, objetos, vinculos) -> tuple | None:
    """Link key of a record's `principal`; None when it must not be written."""
    if reg.tipo != "ACUERDO":
        return _clave("principal", "caso", caso_id, reg.tipo)
    clave = _clave("principal", "acuerdo", reg.objeto_id, "ACUERDO")
    if clave not in vinculos and _migrado(objetos, "acuerdo", reg.objeto_id):
        # A migrated ACUERDO case was linked at case level; a migrated agreement without
        # any link is left alone (never written twice).
        clave = _clave("principal", "caso", caso_id, "ACUERDO")
        return clave if clave in vinculos else None
    return clave


def _marcas(cur, vinculos: dict) -> dict:
    """Highest child id under every linked parent, read before the first write. Rows above it
    that no link claims were written by an attempt whose SIGC side was lost or whose commit was
    ambiguous: the retry adopts them instead of inserting again."""
    padres: dict = {}
    for v in vinculos.values():
        hija = HIJAS.get(v.simat_tipo if v.tabla == "principal" else v.tabla)
        if v.simat_id and hija:
            padres.setdefault(hija, []).append(v.simat_id)
    marcas = {}
    for tabla, ids in padres.items():
        _, columna = PADRE.get(tabla, ("principal", "idprincipal"))
        cur.execute(
            f"SELECT `{columna}` padre, MAX(`{PK[tabla]}`) m FROM `{tabla}`"  # noqa: S608
            f" WHERE `{columna}` IN ({', '.join(['%s'] * len(ids))}) GROUP BY 1",
            ids,
        )
        hay = {r["padre"]: r["m"] for r in cur.fetchall()}
        marcas.update({f"{tabla}:{i}": hay.get(i, 0) for i in ids})
    return marcas


async def _reservar(session, cur, fila, regs, objetos, vinculos, ahora) -> tuple[list, dict]:
    """Reserve an identificadorcda for every new `principal`, and the child watermarks, both
    committed in the SIGC before the SIMAT is touched: a retry after a lost or ambiguous commit
    finds those rows instead of duplicating them.

    The watermarks live in the queue row's `ultima_respuesta` (kept by failures, replaced on
    success): a lost commit leaves that same row pending, and an ambiguous one is a retry."""
    caso_id = fila.objeto_id
    plan, usados, nuevas = [], set(), False
    for reg in regs:
        clave = _clave_principal(reg, caso_id, objetos, vinculos)
        if clave is None:
            continue
        if clave not in vinculos:
            v = SimatVinculo(
                caso_id=caso_id, objeto_tipo=clave[1], objeto_id=uuid.UUID(clave[2]),
                tabla="principal", simat_tipo=reg.tipo, origen="sigc",
                identificador=await _identificador(session, cur, reg.tipo, ahora, usados),
            )  # fmt: skip
            session.add(v)
            vinculos[clave], nuevas = v, True
        plan.append((reg, vinculos[clave]))
    marcas = (fila.ultima_respuesta or {}).get("marcas")
    if marcas is None:  # first attempt of this send: a retry must keep the original ones
        marcas = _marcas(cur, vinculos)
        fila.ultima_respuesta = {**(fila.ultima_respuesta or {}), "marcas": marcas}
        nuevas = True
    if nuevas:
        await session.commit()
    return plan, marcas


class _Escritor:
    """One case's writes inside the open SIMAT transaction. Touches no SIGC state: what it
    learns (new ids) is kept in `principales` and `hijas` and saved after the SIMAT commit."""

    def __init__(self, cur, foto, objetos, vinculos, ahora, marcas):
        self.cur, self.foto, self.objetos, self.vinculos = cur, foto, objetos, vinculos
        self.ahora, self.marcas = ahora, marcas
        self.principales: list = []  # (vinculo, simat id, tipo)
        self.hijas: list = []  # (Fila, simat id) inserted or recovered, to link
        self.recuperados: set = set()  # (tabla, id) written by a lost attempt: adopt children
        self.libres: dict = {}  # (tabla, parent id) -> unlinked rows under a recovered parent
        self.escritas: Counter = Counter()

    def registro(self, reg: Registro, v: SimatVinculo) -> None:
        valores = reg.principal
        if v.simat_id:
            id_ = v.simat_id
            campos = ACTUALIZABLES if v.origen == "sigc" else ("activo",)
            _update(self.cur, "principal", "idprincipal", id_, {c: valores[c] for c in campos})
        elif fila := _uno(
            self.cur,
            "SELECT idprincipal FROM principal WHERE identificadorcda = %s AND detallecda = %s"
            " ORDER BY idprincipal LIMIT 1",
            v.identificador,
            self.foto["codigo"],
        ):
            id_ = fila["idprincipal"]  # written by an attempt whose SIGC side was lost
            self.recuperados.add(("principal", id_))
            sigc = {c: valores[c] for c in ACTUALIZABLES}
            _update(self.cur, "principal", "idprincipal", id_, sigc)
        else:
            id_ = _insert(self.cur, "principal", {**valores, "identificadorcda": v.identificador})
        self.escritas["principal"] += 1
        self.principales.append((v, id_, reg.tipo))
        padres = {f"principal:{reg.tipo}": id_}
        for h in reg.hijas:
            if (padre := padres.get(h.padre)) is not None:
                self.hija(h, padre, v.origen == "sigc", padres)

    def hija(self, h: Fila, padre: int, principal_sigc: bool, padres: dict) -> None:
        if h.tabla in UNO_A_UNO:
            if principal_sigc:  # a migrated record's demanda/convenio is never rewritten
                sql = f"SELECT 1 FROM `{h.tabla}` WHERE idprincipal = %s"  # noqa: S608
                if _uno(self.cur, sql, padre):
                    _update(self.cur, h.tabla, "idprincipal", padre, h.valores)
                else:
                    _insert(self.cur, h.tabla, {"idprincipal": padre, **h.valores})
                self.escritas[h.tabla] += 1
            return
        tabla_padre, columna = PADRE.get(h.tabla, ("principal", "idprincipal"))
        v = self.vinculos.get(_clave(h.tabla, h.objeto_tipo, h.objeto_id))
        if v and v.simat_id:
            id_ = v.simat_id
            if v.origen == "sigc":
                _update(self.cur, h.tabla, PK[h.tabla], id_, h.valores)
                self.escritas[h.tabla] += 1
            elif h.tabla == "demandapunto":
                self.estado_punto(id_, h.objeto_id)
        elif _migrado(self.objetos, h.objeto_tipo, h.objeto_id):
            return  # came from the SIMAT but has no known row there: never written twice
        elif libre := self.adoptar(h.tabla, columna, tabla_padre, padre):
            id_ = libre
            _update(self.cur, h.tabla, PK[h.tabla], id_, h.valores)
            self.recuperados.add((h.tabla, id_))
            self.hijas.append((h, id_))
            self.escritas[h.tabla] += 1
        else:
            id_ = _insert(self.cur, h.tabla, {columna: padre, **h.valores})
            self.hijas.append((h, id_))
            self.escritas[h.tabla] += 1
        if h.tabla in ("demandapunto", "conveniopunto"):
            padres[f"{h.tabla}:{h.objeto_id}"] = id_

    def adoptar(self, tabla, columna, tabla_padre, padre) -> int | None:
        """Unlinked children a lost attempt wrote are taken in write order (and overwritten with
        the current values) instead of inserted again: all of them under a parent that attempt
        created, those above the watermark under a parent linked before."""
        if (tabla_padre, padre) in self.recuperados:
            desde = 0
        elif (desde := self.marcas.get(f"{tabla}:{padre}")) is None:
            return None
        if (tabla, padre) not in self.libres:
            pk = PK[tabla]
            sql = (
                f"SELECT `{pk}` id FROM `{tabla}`"  # noqa: S608 names from PK/PADRE
                f" WHERE `{columna}` = %s AND `{pk}` > %s"
            )
            args = [padre, desde]
            if tabla == "demandaseguimiento":  # state rows are never a reply's own row
                sql, args = sql + " AND seguimiento <> %s", [*args, ESTADO_SIGC]
            self.cur.execute(sql + " ORDER BY 1", args)
            self.libres[(tabla, padre)] = [r["id"] for r in self.cur.fetchall()]
        libres = self.libres[(tabla, padre)]
        return libres.pop(0) if libres else None

    def estado_punto(self, punto: int, demanda_id: str) -> None:
        """A migrated point is not rewritten; a state change becomes a new follow-up row."""
        nuevo = ESTADO_PUNTO.get(self.objetos[("demanda", demanda_id)]["estado"], "EN PROCESO")
        ultimo = _uno(
            self.cur,
            "SELECT estado FROM demandaseguimiento WHERE iddemandapto = %s"
            " ORDER BY fechasegdem DESC, iddemandaseguimiento DESC LIMIT 1",
            punto,
        )
        if (ultimo["estado"] if ultimo else "EN PROCESO") == nuevo:
            return
        _insert(
            self.cur,
            "demandaseguimiento",
            {
                "iddemandapto": punto, "fechasegdem": self.ahora.date(), "estado": nuevo,
                "fuente": "SIGC", "referenciafuente": "", "datoscontacto": "",
                "seguimiento": ESTADO_SIGC, "observaciones": "",
            },
        )  # fmt: skip
        self.escritas["demandaseguimiento"] += 1


async def _intento(session, fila: SyncSimat, resultado: str, detalle: dict) -> str:
    session.add(
        SyncSimatEnvio(
            sync_id=fila.id, operacion=fila.operacion, resultado=resultado, detalle=detalle
        )
    )
    await session.commit()
    log.info("sync_simat envío %s", resultado, extra={"sync_id": str(fila.id), "detalle": detalle})
    return resultado


async def _fallo(session, fila: SyncSimat, resultado: str, mensaje: str) -> str:
    detalle = {"error": mensaje[:500]}
    fila.intentos += 1
    # A retry still needs the watermarks; an error wrote nothing in the SIMAT, nothing to adopt.
    marcas = (fila.ultima_respuesta or {}).get("marcas") if resultado != "error" else None
    fila.ultima_respuesta = detalle if marcas is None else {**detalle, "marcas": marcas}
    if resultado == "error":
        fila.estado = EstadoSync.error
    return await _intento(session, fila, resultado, detalle)


async def enviar(session: AsyncSession, fila: SyncSimat, conexion) -> str:
    """Write one queued case to the SIMAT in one transaction: 'ok', 'reintento' or 'error'."""
    foto, caso_id = fila.payload, fila.objeto_id
    ahora = dates.ahora().astimezone(LA_PAZ).replace(tzinfo=None)
    vinculos = {
        _clave(v.tabla, v.objeto_tipo, v.objeto_id, v.simat_tipo): v
        for v in await session.scalars(select(SimatVinculo).where(SimatVinculo.caso_id == caso_id))
    }
    if any(v.tabla == "principal" and v.simat_tipo is None for v in vinculos.values()):
        # Which record it is in the SIMAT is unknown: writing could duplicate it.
        return await _fallo(session, fila, "error", TIPO_DESCONOCIDO)
    try:
        objetos = _objetos(foto)  # inside: an old-shape payload must fail this row only
        regs = registros(foto, ahora, settings.simat_usuario_id, settings.simat_institucion_texto)
        with conexion.cursor() as cur:
            plan, marcas = await _reservar(session, cur, fila, regs, objetos, vinculos, ahora)
            escritor = _Escritor(cur, foto, objetos, vinculos, ahora, marcas)
            for reg, v in plan:
                escritor.registro(reg, v)
        conexion.commit()
    except Exception as e:
        with contextlib.suppress(Exception):  # the connection may be what failed
            conexion.rollback()
        if isinstance(e, SQLAlchemyError):
            raise  # the SIGC itself failed: nothing to record there
        resultado = "reintento" if _reintentable(e) else "error"
        return await _fallo(session, fila, resultado, str(e))

    # The SIMAT committed; now the SIGC side. If this is lost, the reserved identificadorcda
    # lets the next attempt find the same rows.
    for v, id_, _ in escritor.principales:
        v.simat_id = id_
    for h, id_ in escritor.hijas:
        session.add(
            SimatVinculo(
                caso_id=caso_id, objeto_tipo=h.objeto_tipo, objeto_id=uuid.UUID(h.objeto_id),
                tabla=h.tabla, simat_id=id_, origen="sigc",
            )
        )  # fmt: skip
    ids = {tipo: id_ for _, id_, tipo in reversed(escritor.principales)}
    principal = ids.get("DEMANDA") or next(iter(escritor.principales), (None, None))[1]
    caso = await session.get(Caso, caso_id)
    if caso.simat_id is None and principal is not None:
        caso.simat_id = principal
    detalle = {
        "registros": [[tipo, id_] for _, id_, tipo in escritor.principales],
        "escritas": dict(escritor.escritas),
    }
    fila.estado, fila.simat_id, fila.ultima_respuesta = EstadoSync.enviado, principal, detalle
    return await _intento(session, fila, "ok", detalle)


def _vencidas(limite: int):
    """Pending rows due for an attempt: backoff of 2**intentos minutes (max 24 h) after the
    last attempt."""
    ultimo = (
        select(SyncSimatEnvio.sync_id, func.max(SyncSimatEnvio.fecha).label("fecha"))
        .group_by(SyncSimatEnvio.sync_id)
        .subquery()
    )
    espera = func.least(func.power(2, SyncSimat.intentos), 1440) * literal_column(
        "interval '1 minute'"
    )
    return (
        select(SyncSimat)
        .outerjoin(ultimo, ultimo.c.sync_id == SyncSimat.id)
        # B5-20: the cut-off also holds for rows queued before it existed (demo data).
        .join(Caso, Caso.id == SyncSimat.objeto_id)
        .where(
            Caso.created_at >= corte_envio(),
            SyncSimat.estado == EstadoSync.pendiente,
            SyncSimat.objeto_tipo == "caso",
            or_(ultimo.c.fecha.is_(None), ultimo.c.fecha + espera <= dates.ahora()),
        )
        .order_by(SyncSimat.created_at, SyncSimat.id)
        .limit(limite)
    )


async def enviar_pendientes(
    session: AsyncSession, conexion_factory=connect_escritura, limite: int = 50
) -> dict[str, int]:
    if motivo := envio_listo():
        return motivo
    async with engine.connect() as lock:
        if not await lock.scalar(text("SELECT pg_try_advisory_lock(:k)"), {"k": LOCK_KEY}):
            log.info("simat_envio: otra corrida en curso, se omite")
            return {"omitido": 1}
        await lock.commit()
        try:
            # Queuing rewrites pending payloads: sending in the middle would lose that update.
            async with engine.connect() as cola:
                if not await cola.scalar(
                    text("SELECT pg_try_advisory_lock(:k)"), {"k": LOCK_ENCOLAR}
                ):
                    log.info("simat_envio: se está encolando, se omite")
                    return {"omitido": 1}
                await cola.commit()
                try:
                    return await _enviar_pendientes(session, conexion_factory, limite)
                finally:
                    await cola.scalar(text("SELECT pg_advisory_unlock(:k)"), {"k": LOCK_ENCOLAR})
        finally:
            await lock.scalar(text("SELECT pg_advisory_unlock(:k)"), {"k": LOCK_KEY})


async def _enviar_pendientes(session, conexion_factory, limite) -> dict[str, int]:
    cuenta = {"ok": 0, "reintento": 0, "error": 0}
    # Cases migrated after the seeding migration must be linked before anything is written.
    await sembrar_vinculos(session)
    await session.commit()
    filas = list(await session.scalars(_vencidas(limite)))
    if not filas:
        return cuenta
    try:
        conexion = conexion_factory()
    except CAIDO as e:  # one failed connect is the attempt of every due row
        for fila in filas:
            cuenta[await _fallo(session, fila, "reintento", str(e))] += 1
        return cuenta
    try:
        for fila in filas:
            cuenta[await enviar(session, fila, conexion)] += 1
    finally:
        conexion.close()
    return cuenta


async def reintentar_errores(session: AsyncSession) -> int:
    """Failed rows back to `pendiente` (after fixing the data), unless a newer row superseded
    them. Usage: make simat-reintentar."""
    nueva = aliased(SyncSimat)
    filas = list(
        await session.scalars(
            select(SyncSimat).where(
                SyncSimat.estado == EstadoSync.error,
                ~exists().where(
                    nueva.objeto_tipo == SyncSimat.objeto_tipo,
                    nueva.objeto_id == SyncSimat.objeto_id,
                    nueva.created_at > SyncSimat.created_at,
                ),
            )
        )
    )
    for fila in filas:
        fila.estado, fila.intentos = EstadoSync.pendiente, 0
    await session.commit()
    return len(filas)
