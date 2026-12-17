"""CÓDICE v2 (PostgreSQL) readers returning the v1 row shapes, so consumers do not change.

v2 has no NUR: `hoja_ruta.codigo_hr` plays its part. Routing is by cargo; the office is
`cargo.oficina_id`. Every query goes through the v2 guard, so values are always %s parameters."""

from datetime import date

from app.integrations.codice import FUENTE_V2, con_corte, normalizar_codigo_hr
from app.integrations.codice.documentos import MAX_TEXTO
from app.integrations.codice.recorrido import DEVOLUCION_ACCION, Paso

# Movements that never took effect: drafts not sent yet and annulled ones.
ESTADOS_SIN_EFECTO = ("EN_ESPERA", "ANULADO")
INSTITUCION = 1  # the ministry's id_institucion in v2


def _marcas(n: int) -> str:
    return ", ".join(["%s"] * n)  # only %s placeholders are interpolated into the SQL


SQL_DOCUMENTOS = (  # 6 = documentos.EXTERNO, the v1 id_tipo of an external document
    "SELECT d.id_doc_externa AS id, h.codigo_hr AS nur, d.cite_remitente AS codigo, "
    # an internal v2 type with id 6 would be dropped by consumers as external: remap it if added
    "6 AS id_tipo, d.asunto AS referencia, d.remitente_cargo_origen AS cargo_remitente, "
    "d.remitente_institucion_origen AS institucion_remitente, "
    "d.remitente_persona_origen AS persona_remitente, d.nota_ventanilla, d.fecha_creacion, "
    "c.oficina_id AS id_oficina, h.id_hr AS hr_id FROM documento_recepcion_externa d "
    "JOIN hoja_ruta h ON h.id_hr = d.hoja_ruta_id "
    "LEFT JOIN cargo c ON c.id_cargo = d.cargo_ventanilla_id "
    # the watermark is the sheet id: a document gets its sheet after it is registered.
    # shortcut: a batch (LOTE rows) cut inside one sheet skips that sheet's remaining documents;
    # sheets carry one or two, so upgrade to an (hr_id, id) keyset only if that changes
    "WHERE d.eliminado = false AND h.id_hr > %s AND d.fecha_creacion >= %s "
    "ORDER BY h.id_hr, d.id_doc_externa LIMIT %s"
)
SQL_HDR = (
    "SELECT codigo_hr, asunto, remitente_externo, cite_principal, fecha_creacion FROM hoja_ruta "
    "WHERE codigo_hr = %s ORDER BY id_hr"
)


def sql_movimientos(n: int) -> str:
    return (
        "SELECT m.id_movimiento_hr AS id, h.codigo_hr AS nur, co.oficina_id AS id_de_oficina, "  # noqa: S608
        "cd.oficina_id AS id_a_oficina, m.nombre_unidad_origen_snap, "
        "m.nombre_unidad_destino_snap, m.tipo_movimiento, m.es_copia, m.instruccion, m.nota, "
        "m.motivo_devolucion, m.estado, m.fecha_accion FROM hoja_ruta_movimiento m "
        "JOIN hoja_ruta h ON h.id_hr = m.hoja_ruta_id "
        "LEFT JOIN cargo co ON co.id_cargo = m.cargo_origen_id "
        "LEFT JOIN cargo cd ON cd.id_cargo = m.cargo_destino_id "
        f"WHERE h.codigo_hr IN ({_marcas(n)}) AND m.eliminado = false "
        "AND m.estado <> %s AND m.estado <> %s ORDER BY m.id_movimiento_hr"
    )


_JOIN_INTERNOS = (
    "FROM documento_elaborado e "
    "JOIN hoja_ruta_movimiento_documento p ON p.id_documento = e.id_documento "
    "JOIN hoja_ruta_movimiento m ON m.id_movimiento_hr = p.id_movimiento_hr "
    "JOIN hoja_ruta h ON h.id_hr = m.hoja_ruta_id "
)


def sql_internos(n: int) -> str:
    # ruta_documento_pdf is read for a later reuse by leer_adjuntos; leer_internos drops it
    return (
        "SELECT DISTINCT e.id_documento AS id, h.codigo_hr AS nur, e.codigo_documento AS codigo, "  # noqa: S608
        "e.tipo_documento AS id_tipo, e.referencia, c.oficina_id AS id_oficina, "
        f"e.fecha_creacion, e.ruta_documento_pdf {_JOIN_INTERNOS}"
        "LEFT JOIN cargo c ON c.id_cargo = e.cargo_creador_id "
        f"WHERE h.codigo_hr IN ({_marcas(n)}) AND e.eliminado = false AND m.eliminado = false "
        "AND m.estado <> %s AND m.estado <> %s ORDER BY e.id_documento"
    )


def sql_proxima(n: int) -> str:
    return (
        f"SELECT MIN(e.fecha_creacion) AS fecha {_JOIN_INTERNOS}"  # noqa: S608
        f"WHERE h.codigo_hr IN ({_marcas(n)}) AND e.eliminado = false AND m.eliminado = false "
        "AND m.estado <> %s AND m.estado <> %s AND e.fecha_creacion >= %s"
    )


SQL_ADJUNTO_EXTERNO = (
    "SELECT ruta_archivo FROM documento_recepcion_externa "
    "WHERE id_doc_externa = %s AND ruta_archivo IS NOT NULL ORDER BY id_doc_externa"
)
SQL_ADJUNTO_INTERNO = (
    "SELECT ruta_documento_pdf AS ruta_archivo FROM documento_elaborado "
    "WHERE id_documento = %s AND ruta_documento_pdf IS NOT NULL ORDER BY id_documento"
)
SQL_EXISTE = "SELECT codigo_hr FROM hoja_ruta WHERE codigo_hr = %s AND estado <> %s"
SQL_INSTITUCION = (
    "SELECT id_institucion AS id, nombre_institucion AS entidad, sigla FROM institucion "
    "WHERE id_institucion = %s"
)
SQL_OFICINAS = (
    "SELECT id_oficina AS id, COALESCE(oficina_id, 0) AS padre, nombre_oficina AS oficina, "
    "sigla, codigo_oficina AS codigo FROM oficina WHERE eliminado = false ORDER BY id_oficina"
)
# Only name, cargo and e-mail: never password_hash or telefono (the guard enforces it too).
SQL_FUNCIONARIOS = (
    "SELECT u.nombres, u.primer_apellido, u.segundo_apellido, u.correo, c.nombre_cargo "
    "FROM cargo c JOIN usuario u ON u.id_usuario = c.usuario_id "
    "WHERE c.oficina_id = %s AND c.activo = true AND u.activo = true AND u.eliminado = false "
    "ORDER BY c.id_cargo"
)


def leer_documentos(conn, desde_id: int, desde_fecha: date, limite: int) -> list[dict]:
    with conn.cursor() as cur:
        cur.execute(SQL_DOCUMENTOS, (desde_id, desde_fecha, limite))
        return list(cur.fetchall())


def _movimientos(cur, nurs: list[str]) -> list[dict]:
    sql = sql_movimientos(len(nurs))
    cur.execute(*con_corte(sql, "m.fecha_accion", (*nurs, *ESTADOS_SIN_EFECTO)))
    return list(cur.fetchall())


def _internos(cur, nurs: list[str]) -> list[dict]:
    sql = sql_internos(len(nurs))
    cur.execute(*con_corte(sql, "e.fecha_creacion", (*nurs, *ESTADOS_SIN_EFECTO)))
    return list(cur.fetchall())


def leer_texto_hdr(conn, nur: str) -> str:
    """Header, route and internal documents of one HDR as plain text in date order."""
    piezas: list[tuple[str, str]] = []
    with conn.cursor() as cur:
        cur.execute(*con_corte(SQL_HDR, "fecha_creacion", (nur,)))
        for h in cur.fetchall():
            texto = (
                f"[{h['fecha_creacion']}] {h['codigo_hr']} {h['asunto'] or ''} — "
                f"{h['remitente_externo'] or ''} — {h['cite_principal'] or ''}"
            )
            piezas.append((h["fecha_creacion"], texto))
        for m in _movimientos(cur, [nur]):
            texto = (
                f"[{m['fecha_accion']}] {m['nombre_unidad_origen_snap'] or ''} → "
                f"{m['nombre_unidad_destino_snap'] or ''} ({m['tipo_movimiento'] or ''}): "
                f"{m['instruccion'] or ''}. {m['nota'] or ''}"
            )
            if m["motivo_devolucion"]:
                texto += f" Devolución: {m['motivo_devolucion']}"
            piezas.append((m["fecha_accion"], texto))
        for d in _internos(cur, [nur]):
            texto = f"[{d['fecha_creacion']}] {d['codigo'] or ''} {d['referencia'] or ''}"
            piezas.append((d["fecha_creacion"], texto))
    piezas.sort(key=lambda p: p[0] or "")
    # shortcut: hard cut, no summarizing; upgrade if long HDRs lose the ask
    return "\n\n".join(t for _, t in piezas)[:MAX_TEXTO]


def leer_adjuntos(conn, id_documento: int, interno: bool = False) -> list[dict]:
    """`[{"clave": ruta}]`: the object key of the PDF in CÓDICE's storage, or `[]`."""
    with conn.cursor() as cur:
        if interno:
            cur.execute(SQL_ADJUNTO_INTERNO, (id_documento,))
        else:
            sql = SQL_ADJUNTO_EXTERNO
            cur.execute(*con_corte(sql, "fecha_creacion", (id_documento,)))
        return [{"clave": f["ruta_archivo"]} for f in cur.fetchall()]


def leer_destinos(conn, nur: str, limite: int = 20) -> list[int]:
    """Destination offices of the latest movements of one HDR, most recent first, no returns."""
    with conn.cursor() as cur:
        filas = _movimientos(cur, [nur])
    destinos = [
        f["id_a_oficina"]
        for f in filas
        if f["motivo_devolucion"] is None and f["id_a_oficina"] is not None
    ]
    return destinos[::-1][:limite]


def existe_nur(conn, nur: str) -> bool:
    with conn.cursor() as cur:
        cur.execute(SQL_EXISTE, (normalizar_codigo_hr(nur), "ELIMINADO"))
        return cur.fetchone() is not None


def _paso(f: dict) -> Paso:
    motivo = f["motivo_devolucion"]
    return Paso(
        id=f["id"],
        de_oficina=f["id_de_oficina"],
        a_oficina=f["id_a_oficina"],
        estado=0,
        accion=DEVOLUCION_ACCION if motivo else 0,
        fecha=f["fecha_accion"],
        texto=f"{f['nota'] or ''} {motivo or ''}".strip(),
        proveido="",
        fuente=FUENTE_V2,
    )


def leer_recorridos(conn, nurs: list[str]) -> dict[str, list[Paso]]:
    out: dict[str, list[Paso]] = {}
    if not nurs:
        return out
    with conn.cursor() as cur:
        for f in _movimientos(cur, nurs):
            out.setdefault(f["nur"], []).append(_paso(f))
    return out


def leer_recorrido(conn, nur: str) -> list[Paso]:
    return leer_recorridos(conn, [nur]).get(nur, [])


def leer_siglas(conn, oficinas: list[int]) -> dict[int, str]:
    if not oficinas:
        return {}
    sql = f"SELECT id_oficina AS id, sigla FROM oficina WHERE id_oficina IN ({_marcas(len(oficinas))})"  # noqa: E501, S608
    with conn.cursor() as cur:
        cur.execute(sql, tuple(oficinas))
        return {f["id"]: f["sigla"] for f in cur.fetchall() if f["sigla"]}


def leer_internos(conn, nurs: list[str]) -> list[dict]:
    if not nurs:
        return []
    with conn.cursor() as cur:
        filas = _internos(cur, nurs)
    # consumers upsert every key into JSON: the storage path is not part of the v1 shape
    return [{k: v for k, v in f.items() if k != "ruta_documento_pdf"} for f in filas]


def proxima_interna(conn, nurs: list[str], desde: date) -> str | None:
    """Dev simulation lookahead, like v1: no simulated-day cut, the date only."""
    if not nurs:
        return None
    with conn.cursor() as cur:
        cur.execute(sql_proxima(len(nurs)), (*nurs, *ESTADOS_SIN_EFECTO, desde))
        fila = cur.fetchone()
    return fila["fecha"] if fila and fila["fecha"] else None


def leer_oficinas(conn) -> tuple[dict, list[dict]]:
    with conn.cursor() as cur:
        cur.execute(SQL_INSTITUCION, (INSTITUCION,))
        entidad = cur.fetchone()
        if entidad is None:
            raise ValueError(f"Institución CÓDICE v2 {INSTITUCION} no existe")
        cur.execute(SQL_OFICINAS)
        return entidad, list(cur.fetchall())


def leer_funcionarios(conn, oficina_id: int) -> list[dict]:
    with conn.cursor() as cur:
        cur.execute(SQL_FUNCIONARIOS, (oficina_id,))
        filas = cur.fetchall()
    return [
        {
            "nombre": " ".join(
                p for p in (f["nombres"], f["primer_apellido"], f["segundo_apellido"]) if p
            ),
            "cargo": f["nombre_cargo"],
            "email": f["correo"],
        }
        for f in filas
    ]
