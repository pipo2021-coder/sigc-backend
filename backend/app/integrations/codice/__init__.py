"""Read-only access to CÓDICE (MariaDB 5.5). SIGC never writes there (project rule)."""

import re
import time
from datetime import timedelta

import psycopg
import pymysql
from psycopg.adapt import Loader
from psycopg.rows import dict_row
from pymysql.constants import FIELD_TYPE
from pymysql.converters import conversions

from app.core import dates
from app.core.config import settings
from app.services.salud import medir, registrar

# The `codice2` credential can write and MariaDB 5.5 has no READ ONLY sessions, and the v2 user
# can read `usuario.password_hash`, so this guard, enforced on every execute, is the only barrier
# (rules 6 and 3). It rejects on sight instead of sanitizing: callers use fixed queries with %s
# parameters. It accounts for every name of the query (table, alias, label, qualifier, column)
# and refuses what it cannot place; a query it refuses is rewritten, the guard is not loosened.
TABLAS = {
    "nurs", "nurs_documentos", "documentos", "seguimiento", "archivos", "oficinas",
    "entidades", "tipos", "estados", "acciones", "users",
}  # fmt: skip
USERS_COLUMNAS = {"id", "id_oficina", "superior", "nombre", "cargo", "email", "habilitado"}
RESTRINGIDAS = {"users": USERS_COLUMNAS}  # table -> the only columns of it that may appear
FUENTE_V2 = "codice_v2"
TABLAS_V2 = {
    "hoja_ruta", "hoja_ruta_movimiento", "hoja_ruta_movimiento_documento",
    "documento_recepcion_externa", "documento_elaborado", "oficina", "cargo", "usuario",
    "institucion", "tipo_instruccion", "tipos_documentos",
}  # fmt: skip
# Never password_hash or telefono. Columns are resolved per table, through the alias.
RESTRINGIDAS_V2 = {
    "usuario": {
        "id_usuario",
        "nombres",
        "primer_apellido",
        "segundo_apellido",
        "correo",
        "activo",
        "eliminado",
    }  # fmt: skip
}
# E-<sigla>/AAMMDD-NNNN (external) or <sigla>/AAMMDD-NNNN (internal); matched on upper-cased text
CODIGO_V2 = re.compile(
    rf"(E-)?{re.escape(settings.codice_v2_sigla.upper())}/\d{{6}}-\d{{4}}", re.ASCII
)
FUNCIONES = {
    "in", "count", "max", "min", "coalesce", "ifnull", "lower", "upper", "trim", "left", "date",
}  # fmt: skip
PALABRAS = {
    "select", "from", "where", "join", "inner", "left", "right", "outer", "cross",
    "on", "and", "or", "not", "in", "is", "null", "like", "between", "order", "by", "group",
    "having", "limit", "offset", "as", "asc", "desc", "distinct", "case", "when", "then",
    "else", "end", "using", "exists", "true", "false",
}  # fmt: skip
PROHIBIDAS = {
    "union", "into", "outfile", "dumpfile", "for", "lock", "procedure", "handler", "set",
    "update", "delete", "insert", "use", "force", "ignore",
    # a subquery without the word SELECT, and the other ways of naming a table or a row
    "table", "values", "intersect", "except", "lateral", "only", "tablesample", "window",
    "collate", "fetch", "returning",
    # compares every column two tables share, the forbidden ones of a restricted table too
    "natural",
    # FULL JOIN would read as a table aliased `full`; STRAIGHT_JOIN is a join by another name
    "full", "straight_join",
    # MariaDB SELECT modifiers: they would pass for a column in front of `*`
    "high_priority", "sql_calc_found_rows", "sql_no_cache", "sql_cache", "sql_buffer_result",
    "sql_small_result", "sql_big_result", "distinctrow", "all",
    # who the session is: not table data, and no query needs it
    "user", "current_user", "session_user", "system_user", "current_role", "current_schema",
    "current_catalog",
}  # fmt: skip
# Every character a query may be made of: no quotes, comments, casts, variables, dollar
# quoting, escapes or letters outside ASCII (Python and the database fold their case apart).
_PERMITIDOS = re.compile(r"[A-Za-z0-9_ \t\r\n,.()=<>*%]*")
# `id%s` or `md%s(` would reach the server as `id5`, `md5(`: a marker stands alone
_MARCADOR = re.compile(r"(?<![A-Za-z0-9_])%s(?![A-Za-z0-9_])")
_TOKEN = re.compile(r"[a-z0-9_]+|[^\sa-z0-9_]", re.ASCII | re.IGNORECASE)
_CLAUSULAS = ("where", "group", "order", "having", "limit")
MAX_TABLAS = 6  # the largest query of SIGC names five; v1 has no server-side time limit
# What may follow a table and its alias: a column-alias list `t (a, b)` renames columns.
_TRAS_TABLA = {"join", "inner", "left", "right", "cross", "on", "using", *_CLAUSULAS}
# What a column or qualifier may come after. Never another name, a number or `)`: that is an
# alias without AS or a construct the guard does not know.
_ANTES_DE_NOMBRE = {
    "select", "distinct", "where", "on", "and", "or", "not", "like", "between", "by", "having",
    "case", "when", "then", "else", "(", ",", "=", "<", ">",
}  # fmt: skip
# Join words only make sense before these; alone they would pass a table off as a column.
_TRAS_UNION = {
    "inner": {"join"},
    "cross": {"join"},
    "outer": {"join"},
    "left": {"join", "outer", "("},
    "right": {"join", "outer", "("},
}


def _rechazar(motivo: str) -> ValueError:
    return ValueError(f"Consulta no permitida en CÓDICE: {motivo}")


def _es_palabra(w: str) -> bool:
    return w[:1].isalpha() or w[:1] == "_"


def _es_nombre(w: str) -> bool:
    return _es_palabra(w) and w not in PALABRAS


def _nombres_base() -> set[str]:
    return {n.strip() for n in settings.codice_db_names.split(",")}


def verificar_sql(
    sql: str,
    tablas: set[str] = TABLAS,
    restringidas: dict[str, set[str]] = RESTRINGIDAS,
) -> None:
    # Qualified `base.table` names only exist in v1 (several MariaDB databases).
    bases = _nombres_base() if tablas is TABLAS else set()
    if not isinstance(sql, str) or not _PERMITIDOS.fullmatch(sql):
        raise _rechazar("caracteres no permitidos")
    sql = _MARCADOR.sub(" 0 ", sql)
    if "%" in sql:  # `%%s`, `%(x)s`, `%b`: the driver would send something else
        raise _rechazar("% fuera de un marcador %s")
    escrito = _TOKEN.findall(sql)  # as written, to tell `NURS` from `nurs`
    t = [w.lower() for w in escrito]
    if not t or t[0] != "select":
        raise _rechazar("solo SELECT")
    for w in t:  # first, so a forbidden word is refused by its name wherever it stands
        if w in PROHIBIDAS:
            raise _rechazar(f"palabra {w}")
    if t.count("select") > 1:
        raise _rechazar("subconsultas")
    if t.count("from") != 1:  # none reads no table; a second one is not a FROM clause
        raise _rechazar("un solo FROM")
    n = len(t)
    t += [""] * 3  # sentinels: looking ahead never runs off the end
    inicio = t.index("from")
    ambito: dict[str, str] = {}  # name in scope (alias, or the table when it has none) -> table
    fijos: set[int] = set()  # positions accounted for: table references, aliases and labels
    depth = 0
    desde = False
    filtro = False  # inside WHERE/HAVING, where no top-level comma is valid
    for i, w in enumerate(t[:n]):
        sig = t[i + 1]
        if i and t[i - 1] == "." and w in PALABRAS:
            # In MariaDB a reserved word after a period is a plain name (`n.order`): read as a
            # keyword it would end the FROM for the guard and let a comma bring another table.
            raise _rechazar(f"{t[i - 2]}.{w}")
        if w[0].isdigit() and not w.isdigit():
            raise _rechazar(f"número {w}")
        if w == "(":
            depth += 1
        elif w == ")":
            depth -= 1
            if depth < 0:
                raise _rechazar("paréntesis desbalanceados")
        elif w == "," and depth == 0 and (desde or filtro):
            raise _rechazar("coma fuera de lugar")
        elif w == "from" or w.endswith("join"):
            if w not in ("from", "join") or depth:
                raise _rechazar(f"{w} fuera de lugar")
            desde = True
            j = i + 1
            if t[j + 1] == ".":
                if t[j] not in bases:
                    raise _rechazar(f"base {t[j]}")
                j += 2
            nombre = t[j]
            if nombre not in tablas:
                raise _rechazar(f"tabla {nombre}")
            # MariaDB on Linux tells table and database names apart by case
            if escrito[i + 1 : j + 1] != t[i + 1 : j + 1]:
                raise _rechazar(f"tabla {nombre} en mayúsculas")
            k = j + 1
            con_as = t[k] == "as"
            k += con_as
            if con_as or _es_nombre(t[k]):
                nombre, k = t[k], k + 1
                if not _es_nombre(nombre) or nombre in tablas | bases | FUNCIONES:
                    raise _rechazar(f"alias {nombre}")
            if nombre in ambito:
                raise _rechazar(f"alias {nombre} repetido")
            if t[k] and t[k] not in _TRAS_TABLA:
                raise _rechazar(f"{t[k]} tras la tabla {t[j]}")
            # A join without its condition is a cross join (in MariaDB a bare JOIN too), and a
            # table joined to itself again and again is the same blow-up with a condition.
            if w == "join" and t[k] not in ("on", "using"):
                raise _rechazar(f"JOIN de {t[j]} sin ON")
            if list(ambito.values()).count(t[j]) >= 2:
                raise _rechazar(f"tabla {t[j]} más de dos veces")
            if len(ambito) >= MAX_TABLAS:  # a constant condition (`ON 1 = 1`) is still a product
                raise _rechazar(f"más de {MAX_TABLAS} tablas")
            ambito[nombre] = t[j]
            fijos.update(range(i + 1, k))
        elif depth == 0 and w in _CLAUSULAS:
            if (w in ("group", "order") and sig != "by") or (w == "limit" and not sig.isdigit()):
                raise _rechazar(f"{w} fuera de lugar")
            desde = False
            filtro = w in ("where", "having")
        elif w in _TRAS_UNION and sig not in _TRAS_UNION[w]:
            raise _rechazar(f"{w} fuera de lugar")
        elif w == "as" and i not in fijos:  # a label of the SELECT list
            if depth or i > inicio or not _es_nombre(sig):
                raise _rechazar("AS fuera de lugar")
            fijos.add(i + 1)
        elif _es_palabra(w) and sig == "(" and w not in FUNCIONES and w not in PALABRAS:
            raise _rechazar(f"función {w}")
    if depth != 0:
        raise _rechazar("paréntesis desbalanceados")
    _verificar_nombres(t, n, fijos, ambito, tablas | bases, restringidas)


def verificar_consulta(sql, args=None, tablas=TABLAS, restringidas=RESTRINGIDAS) -> None:
    """What the cursors run before every execute: the guard, and no marker without its value
    (with no arguments the drivers send the text as it is, `%s` included)."""
    verificar_sql(sql, tablas, restringidas)
    if not args and "%s" in sql:  # None, (), [] or {}
        raise _rechazar("marcador %s sin argumentos")


def _verificar_nombres(
    t: list[str],
    n: int,
    fijos: set[int],
    ambito: dict[str, str],
    reservados: set[str],
    restringidas: dict[str, set[str]],
) -> None:
    """Every name left is a qualified column, or a bare column that cannot be a whole row."""
    con_restringida = [tabla for tabla in ambito.values() if tabla in restringidas]
    for i, w in enumerate(t[:n]):
        sig = t[i + 1]
        if w == "*" and con_restringida:
            raise _rechazar(f"* sobre {con_restringida[0]}")
        if w == "." and i not in fijos:
            raise _rechazar("punto fuera de lugar")
        if i in fijos or not _es_nombre(w) or sig == "(":
            continue
        if t[i - 1] not in _ANTES_DE_NOMBRE:
            raise _rechazar(f"{w} fuera de lugar")
        if sig == ".":
            tabla = ambito.get(w)
            columna = t[i + 2]
            if tabla is None:
                raise _rechazar(f"calificador {w}")
            # `u.*`, `u.order`, `u.f(...)` and `a.b.c` are not a column of the table
            if not _es_nombre(columna) or t[i + 3] in ("(", "."):
                raise _rechazar(f"{w}.{columna}")
            if tabla in restringidas and columna not in restringidas[tabla]:
                raise _rechazar(f"columna {columna} de {tabla}")
            fijos.update((i + 1, i + 2))
        elif w in ambito or w in reservados:
            # In Postgres a table name or alias used as a value is the whole row (B5-30).
            raise _rechazar(f"fila completa de {w}")
        elif con_restringida:
            if len(ambito) > 1:
                raise _rechazar(f"columna {w} sin calificar junto a {con_restringida[0]}")
            if w not in restringidas[con_restringida[0]]:
                raise _rechazar(f"columna {w} de {con_restringida[0]}")


def con_corte(sql: str, columna: str, args: tuple) -> tuple[str, tuple]:
    """Dev simulation: hides rows dated after the simulated day, so no agent sees the future.

    The cut is the end of the simulated day, not ahora(): the driver replays a day at once, so a
    pliego received at 16:00 must see its own HDR even if the run happens at 10:00. With the
    real clock the query and its parameters are returned unchanged."""
    if not dates.reloj_simulado():
        return sql, args
    cabeza, orden, cola = sql.partition(" ORDER BY ")
    if " WHERE " not in cabeza or not orden:  # the cut is appended to WHERE, before ORDER BY
        raise ValueError("con_corte necesita una consulta con WHERE y ORDER BY")
    n = cabeza.count("%s")  # the cut's parameter goes after the WHERE ones, before LIMIT's
    corte = (dates.hoy_la_paz() + timedelta(days=1)).isoformat()
    return f"{cabeza} AND {columna} < %s{orden}{cola}", (*args[:n], corte, *args[n:])


def entidades_configuradas() -> list[tuple[str, int]]:
    pares = (p.strip().split(":") for p in settings.codice_entidades.split(",") if p.strip())
    return [(db, int(ent)) for db, ent in pares]


# No query of SIGC takes this long; a hung one must end and leave its row (B5-35).
LIMITE_LECTURA_S = 120


def _medida(fuente: str, ejecutar):
    """Only the connection is recorded as a call; a query that fails afterwards (a missing
    permission, a renamed column, a timeout) leaves its failure too, so Integraciones does not
    read «Arriba» while the task fails every time (B5-35)."""
    t0 = time.perf_counter()
    try:
        return ejecutar()
    except (pymysql.err.DataError, psycopg.DataError):
        raise  # a value the database refuses says nothing of the source: not an outage
    except Exception as e:
        # The class and the server's code, never its text: the text can carry parameter values.
        if isinstance(e, psycopg.Error):  # no sqlstate: the connection itself was lost
            codigo = f"sqlstate {e.sqlstate}" if e.sqlstate else "sin conexión"
        else:
            codigo = f"({e.args[0]})" if e.args and isinstance(e.args[0], int) else ""
        error = f"{type(e).__name__}: {codigo}".rstrip(": ")
        registrar(fuente, False, int((time.perf_counter() - t0) * 1000), error)
        raise


class CursorSoloLectura(pymysql.cursors.DictCursor):
    def execute(self, query, args=None):
        # outside the measurement: a refused query is ours, not an outage
        verificar_consulta(query, args)
        base = getattr(self.connection, "db", None)
        base = base.decode() if isinstance(base, bytes) else str(base)
        return _medida(base, lambda: super(CursorSoloLectura, self).execute(query, args))

    def executemany(self, query, args):
        raise _rechazar("executemany")

    def callproc(self, procname, args=()):
        raise _rechazar("callproc")


class CursorCodice:
    """What a reader gets: the guarded execute and the rows, nothing else. The driver's cursor
    carries the raw connection (`cur.connection`, `cur._query`), which skips the guard with a
    user that can write, so it is held in the closures below and is no attribute of this object.
    Python cannot hide an object from code that digs for it; this removes every ordinary path,
    and tests/test_codice_guarda.py forbids the names in whatever touches CÓDICE."""

    __slots__ = ("execute", "fetchone", "fetchmany", "fetchall", "close")

    def __init__(self, cur):
        def execute(query, args=None):
            cur.execute(query, args)

        def fetchone():
            return cur.fetchone()

        def fetchmany(size: int = 1):
            return cur.fetchmany(size)

        def fetchall():
            return cur.fetchall()

        def close():
            cur.close()

        self.execute, self.fetchone, self.fetchmany = execute, fetchone, fetchmany
        self.fetchall, self.close = fetchall, close

    def __iter__(self):
        while (fila := self.fetchone()) is not None:
            yield fila

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()


class ConexionCodice:
    """Hands out only guarded cursors (`CursorCodice`); the driver's connection is in the
    closures, never an attribute."""

    __slots__ = ("fuente", "cursor", "close")

    def __init__(self, conn, fuente: str | None = None):
        def cursor() -> CursorCodice:
            return CursorCodice(conn.cursor())

        def close() -> None:
            conn.close()

        self.fuente, self.cursor, self.close = fuente, cursor, close

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()


class _TextoFecha(Loader):
    """Timestamps come back as `YYYY-MM-DD HH:MM:SS` strings (microseconds and offset cut) and
    dates as `YYYY-MM-DD`, like v1. The session runs in La Paz time, so the wall clock is local."""

    def load(self, data):
        return bytes(data).decode()[:19]


class CursorV2(psycopg.Cursor):
    def execute(self, query, params=None, **kwargs):
        verificar_consulta(query, params, TABLAS_V2, RESTRINGIDAS_V2)
        return _medida(FUENTE_V2, lambda: super(CursorV2, self).execute(query, params, **kwargs))

    def executemany(self, query, params_seq, **kwargs):
        raise _rechazar("executemany")

    def stream(self, query, params=None, **kwargs):
        verificar_consulta(query, params, TABLAS_V2, RESTRINGIDAS_V2)
        return super().stream(query, params, **kwargs)

    def copy(self, statement, params=None, **kwargs):
        raise _rechazar("copy")


class ConexionCodiceV2(ConexionCodice):
    __slots__ = ()

    def __init__(self, conn):
        super().__init__(conn, FUENTE_V2)


def connect_codice_v2(search_path: str | None = None) -> ConexionCodiceV2:
    if search_path is not None and not re.fullmatch(r"[a-z_][a-z0-9_]*", search_path):
        raise ValueError(f"search_path no válido: {search_path}")
    # Server-side read-only is a second barrier behind the guard; La Paz time matches v1 strings.
    opciones = (
        "-c default_transaction_read_only=on -c timezone=America/La_Paz "
        f"-c statement_timeout={LIMITE_LECTURA_S * 1000}"
    )
    if search_path:
        opciones += f" -c search_path={search_path}"
    with medir(FUENTE_V2):
        conn = psycopg.connect(
            host=settings.codice_v2_db_host,
            port=settings.codice_v2_db_port,
            dbname=settings.codice_v2_db_name,
            user=settings.codice_v2_db_user,
            password=settings.codice_v2_db_password,
            connect_timeout=10,
            cursor_factory=CursorV2,
            row_factory=dict_row,
            autocommit=True,
            options=opciones,
        )
    for oid in ("timestamp", "timestamptz", "date"):
        conn.adapters.register_loader(oid, _TextoFecha)
    return ConexionCodiceV2(conn)


def es_v2(conn) -> bool:
    return getattr(conn, "fuente", None) == FUENTE_V2


def fuentes_activas() -> list[str]:
    v1 = [n.strip() for n in settings.codice_db_names.split(",")]
    return v1 + [FUENTE_V2] if settings.codice_v2_db_host else v1


def fuente_de_codigo(codigo: str | None) -> str:
    """The CÓDICE source a HR code belongs to: v2 codes look like E-MDPMAyA/261109-0001."""
    if codigo and CODIGO_V2.fullmatch(codigo.strip().upper()):
        return FUENTE_V2
    return "codice2"


def normalizar_codigo_hr(codigo: str) -> str:
    """v2 codes in the spelling CÓDICE stores (E-MDPMAyA/...), so exact matches find them."""
    if fuente_de_codigo(codigo) != FUENTE_V2:
        return codigo.strip()
    sigla = settings.codice_v2_sigla
    return codigo.strip().upper().replace(sigla.upper(), sigla)


def connect_codice(db: str) -> ConexionCodice:
    if db == FUENTE_V2:
        if not settings.codice_v2_db_host:
            raise ValueError(f"Base CÓDICE no configurada: {db}")
        return connect_codice_v2()
    if db not in _nombres_base():
        raise ValueError(f"Base CÓDICE no configurada: {db}")

    # Dates stay as strings, like connect_mysql in the SIMAT extractor.
    conv = conversions.copy()
    for t in (FIELD_TYPE.DATE, FIELD_TYPE.DATETIME, FIELD_TYPE.TIMESTAMP):
        conv[t] = str
    with medir(db):
        return ConexionCodice(
            pymysql.connect(
                host=settings.codice_db_host,
                port=settings.codice_db_port,
                user=settings.codice_db_user,
                password=settings.codice_db_password,
                database=db,
                charset="utf8mb4",
                conv=conv,
                cursorclass=CursorSoloLectura,
                connect_timeout=10,
                read_timeout=LIMITE_LECTURA_S,
            ),
            db,
        )
