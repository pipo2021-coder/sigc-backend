"""The CÓDICE read-only guard against the whole class of B5-30, not the one string.

The guard is the declared barrier of rules 6 and 3 (the database users SIGC was given can write
and can read `usuario.password_hash`). Everything here is a pure function plus fakes: no CÓDICE."""

import ast
import sys
from collections import defaultdict
from datetime import date
from pathlib import Path
from unittest.mock import patch

import pytest

import app
from app.api import unidades as api_unidades
from app.core import dates
from app.integrations.codice import (
    FUENTE_V2,
    RESTRINGIDAS_V2,
    TABLAS_V2,
    ConexionCodice,
    ConexionCodiceV2,
    documentos,
    recorrido,
    respuestas,
    verificar_consulta,
    verificar_sql,
)
from app.services import codice_unidades


def _motivo(sql: str, tablas=None, restringidas=None) -> str:
    with pytest.raises(ValueError) as e:
        verificar_sql(sql) if tablas is None else verificar_sql(sql, tablas, restringidas)
    return str(e.value).removeprefix("Consulta no permitida en CÓDICE: ")


# --- v2 (PostgreSQL) -----------------------------------------------------------------------

FILA_ENTERA_V2 = [
    # B5-30 as reported: a name of the SELECT that is the alias returns the whole row
    ("SELECT hoja_ruta FROM usuario hoja_ruta", "alias hoja_ruta"),
    ("SELECT cargo FROM usuario cargo", "alias cargo"),
    # the same through the table name, with or without a function around it
    ("SELECT usuario FROM usuario", "fila completa de usuario"),
    ("SELECT COALESCE(usuario) FROM usuario", "fila completa de usuario"),
    ("SELECT COUNT(usuario) FROM usuario", "fila completa de usuario"),
    ("SELECT MAX(usuario) FROM usuario", "fila completa de usuario"),
    ("SELECT u FROM usuario u", "fila completa de u"),
    ("SELECT COALESCE(u) FROM usuario u", "fila completa de u"),
    ("SELECT u.nombres FROM usuario u ORDER BY u", "fila completa de u"),
    ("SELECT u.nombres FROM usuario u GROUP BY u", "fila completa de u"),
    ("SELECT u.nombres FROM usuario u WHERE u IS NOT NULL", "fila completa de u"),
    ("SELECT DISTINCT ON (u) u.nombres FROM usuario u", "fila completa de u"),
    ("SELECT COUNT(DISTINCT u) FROM usuario u", "fila completa de u"),
    # whole rows of the other tables are refused the same way: no query needs them
    ("SELECT h FROM hoja_ruta h", "fila completa de h"),
    ("SELECT hoja_ruta FROM hoja_ruta", "fila completa de hoja_ruta"),
    (
        "SELECT c.id_cargo, u FROM cargo c JOIN usuario u ON u.id_usuario = c.usuario_id",
        "fila completa de u",
    ),
    # star and composite access
    ("SELECT u.* FROM usuario u", "u.*"),
    ("SELECT usuario.* FROM usuario", "usuario.*"),
    ("SELECT c.* FROM cargo c JOIN usuario u ON u.id_usuario = c.usuario_id", "c.*"),
    ("SELECT (u).password_hash FROM usuario u", "fila completa de u"),
    ("SELECT (u.*) FROM usuario u", "u.*"),
    (
        "SELECT h.* FROM hoja_ruta h JOIN oficina o ON o.id_oficina = h.id_hr",
        "h.*",
    ),  # nobody needs it
    # functions that take a row, by call or by attribute notation (x.f is f(x) in Postgres)
    ("SELECT row_to_json(u) FROM usuario u", "función row_to_json"),
    ("SELECT to_jsonb(u) FROM usuario u", "función to_jsonb"),
    ("SELECT to_json(usuario) FROM usuario", "función to_json"),
    ("SELECT json_agg(u) FROM usuario u", "función json_agg"),
    ("SELECT array_agg(u) FROM usuario u", "función array_agg"),
    ("SELECT hstore(u) FROM usuario u", "función hstore"),
    ("SELECT u.row_to_json FROM usuario u", "columna row_to_json de usuario"),
    ("SELECT u.to_jsonb FROM usuario u", "columna to_jsonb de usuario"),
    ("SELECT u.text FROM usuario u", "columna text de usuario"),
    ("SELECT u.name FROM usuario u", "columna name de usuario"),
    ("SELECT u.count FROM usuario u", "columna count de usuario"),
    ("SELECT u.max FROM usuario u", "columna max de usuario"),
    ("SELECT u.lower FROM usuario u", "columna lower de usuario"),
    ("SELECT u.coalesce FROM usuario u", "columna coalesce de usuario"),
    ("SELECT u.lower(u.nombres) FROM usuario u", "u.lower"),
    # casts of a row
    ("SELECT u::text FROM usuario u", "caracteres no permitidos"),
    ("SELECT CAST(u AS text) FROM usuario u", "función cast"),
    ("SELECT text(u) FROM usuario u", "función text"),
    ("SELECT ROW(u.*) FROM usuario u", "función row"),
    ("SELECT ROW(u.nombres, u.password_hash) FROM usuario u", "función row"),
]
COLUMNA_RESTRINGIDA_V2 = [
    ("SELECT password_hash FROM usuario", "columna password_hash de usuario"),
    ("SELECT telefono FROM usuario", "columna telefono de usuario"),
    ("SELECT u.password_hash FROM usuario u", "columna password_hash de usuario"),
    ("SELECT usuario.password_hash FROM usuario", "columna password_hash de usuario"),
    ("SELECT x.telefono FROM usuario AS x", "columna telefono de usuario"),
    (
        "SELECT u.nombres FROM usuario u WHERE u.password_hash = %s",
        "columna password_hash de usuario",
    ),
    ("SELECT u.nombres FROM usuario u ORDER BY u.telefono", "columna telefono de usuario"),
    (
        "SELECT u.nombres FROM usuario u WHERE password_hash IS NOT NULL",
        "columna password_hash de usuario",
    ),
    ("SELECT COUNT(u.password_hash) FROM usuario u", "columna password_hash de usuario"),
    ("SELECT LOWER(u.password_hash) AS nombres FROM usuario u", "columna password_hash de usuario"),
    ("SELECT u.ctid FROM usuario u", "columna ctid de usuario"),
    ("SELECT u.tableoid FROM usuario u", "columna tableoid de usuario"),
    # columns of `cargo` are not columns of `usuario`: the check is per table, not per token
    ("SELECT u.nombre_cargo FROM usuario u", "columna nombre_cargo de usuario"),
    ("SELECT u.oficina_id FROM usuario u", "columna oficina_id de usuario"),
    # an unqualified name next to a restricted table could belong to it
    (
        "SELECT password_hash FROM cargo c JOIN usuario u ON u.id_usuario = c.usuario_id",
        "columna password_hash sin calificar junto a usuario",
    ),
    (
        "SELECT nombres, nombre_cargo FROM cargo c JOIN usuario u ON u.id_usuario = c.usuario_id",
        "columna nombres sin calificar junto a usuario",
    ),
    (
        "SELECT c.id_cargo FROM cargo c JOIN usuario u USING (id_usuario)",
        "columna id_usuario sin calificar junto a usuario",
    ),
    # a NATURAL JOIN compares every column the two tables share, the forbidden ones too
    ("SELECT c.id_cargo FROM cargo c NATURAL JOIN usuario u", "palabra natural"),
    # aliases that pass for something else
    ("SELECT hoja_ruta.password_hash FROM usuario hoja_ruta", "alias hoja_ruta"),
    (
        "SELECT cargo.telefono FROM hoja_ruta usuario JOIN usuario cargo ON cargo.id_usuario = 1",
        "alias usuario",
    ),
    ("SELECT usuario.password_hash FROM usuario u", "calificador usuario"),
    ("SELECT x.password_hash FROM usuario u", "calificador x"),
    ("SELECT public.usuario.password_hash FROM usuario", "calificador public"),
    ("SELECT u.nombres.password_hash FROM usuario u", "u.nombres"),
    (
        "SELECT u.nombres FROM usuario u JOIN usuario u ON u.id_usuario = u.id_usuario",
        "alias u repetido",
    ),
    # column aliases rename the first columns of the table to allowed names
    ("SELECT u.correo FROM usuario AS u (id_usuario, nombres, correo)", "( tras la tabla usuario"),
    ("SELECT u.correo FROM usuario u (id_usuario, nombres, correo)", "( tras la tabla usuario"),
    ("SELECT count.correo FROM usuario AS count (id_usuario, nombres, correo)", "alias count"),
    ("SELECT max.correo FROM usuario max (id_usuario, nombres, correo)", "alias max"),
    ("SELECT coalesce.correo FROM usuario AS coalesce", "alias coalesce"),
    # quoted and escaped identifiers
    ('SELECT "password_hash" FROM usuario', "caracteres no permitidos"),
    ('SELECT u."password_hash" FROM usuario u', "caracteres no permitidos"),
    ('SELECT U&"password\\005fhash" FROM usuario', "caracteres no permitidos"),
    ('SELECT u.nombres FROM "usuario" u', "caracteres no permitidos"),
    ("SELECT $$x$$ FROM usuario", "caracteres no permitidos"),
    ("SELECT u.nombres FROM usuario u WHERE u.nombres = $1", "caracteres no permitidos"),
]
OTRA_TABLA_V2 = [
    # schema-qualified names, here and in the catalogue
    ("SELECT nombres FROM public.usuario", "base public"),
    ("SELECT rolname FROM pg_catalog.pg_authid", "base pg_catalog"),
    ("SELECT usename FROM pg_shadow", "tabla pg_shadow"),
    ("SELECT h.codigo_hr FROM hoja_ruta h JOIN pg_catalog.pg_shadow s ON 1 = 1", "base pg_catalog"),
    ("SELECT h.codigo_hr FROM codice_v2.hoja_ruta h", "base codice_v2"),
    # subqueries, CTEs and the forms that are a subquery without the word SELECT
    ("SELECT x.password_hash FROM (SELECT password_hash FROM usuario) x", "subconsultas"),
    (
        "SELECT codigo_hr FROM hoja_ruta WHERE id_hr IN (SELECT id_usuario FROM usuario)",
        "subconsultas",
    ),
    ("WITH x AS (SELECT password_hash FROM usuario) SELECT password_hash FROM x", "solo SELECT"),
    (
        "WITH hoja_ruta AS (SELECT password_hash AS asunto FROM usuario) "
        "SELECT asunto FROM hoja_ruta",
        "solo SELECT",
    ),
    ("TABLE usuario", "solo SELECT"),
    ("SELECT (TABLE secreto LIMIT 1) FROM hoja_ruta", "palabra table"),
    ("SELECT codigo_hr FROM hoja_ruta WHERE id_hr IN (TABLE secreto)", "palabra table"),
    ("SELECT codigo_hr FROM hoja_ruta WHERE EXISTS (TABLE usuario)", "palabra table"),
    ("SELECT codigo_hr FROM hoja_ruta WHERE id_hr IN (VALUES (1))", "palabra values"),
    ("VALUES (1)", "solo SELECT"),
    ("SELECT codigo_hr FROM hoja_ruta UNION SELECT password_hash FROM usuario", "palabra union"),
    ("SELECT codigo_hr FROM hoja_ruta UNION ALL TABLE usuario", "palabra union"),
    ("SELECT codigo_hr FROM hoja_ruta INTERSECT TABLE secreto", "palabra intersect"),
    ("SELECT codigo_hr FROM hoja_ruta EXCEPT TABLE secreto", "palabra except"),
    # table lists and joins outside the FROM the guard reads
    ("SELECT h.codigo_hr FROM hoja_ruta h, usuario u", ", tras la tabla hoja_ruta"),
    ("SELECT h.codigo_hr FROM hoja_ruta h, secreto s", ", tras la tabla hoja_ruta"),
    (
        "SELECT h.codigo_hr FROM hoja_ruta h JOIN cargo c ON c.id_cargo = h.id_hr, secreto s",
        "coma fuera de lugar",
    ),
    ("SELECT h.codigo_hr FROM (hoja_ruta h CROSS JOIN secreto s)", "tabla ("),
    ("SELECT h.codigo_hr FROM hoja_ruta h JOIN (cargo c CROSS JOIN secreto s) ON 1 = 1", "tabla ("),
    ("SELECT h.codigo_hr FROM hoja_ruta h JOIN LATERAL secreto s ON 1 = 1", "palabra lateral"),
    ("SELECT h.codigo_hr FROM ONLY secreto h", "palabra only"),
    ("SELECT h.codigo_hr FROM hoja_ruta h NATURAL JOIN secreto", "palabra natural"),
    (
        "SELECT h.codigo_hr FROM hoja_ruta h STRAIGHT_JOIN secreto s ON 1 = 1",
        "palabra straight_join",
    ),
    ("SELECT h.codigo_hr FROM hoja_ruta h ORDER, secreto", "order fuera de lugar"),
    ("SELECT h.codigo_hr FROM hoja_ruta h JOIN cargo c ON h.order = 1, secreto", "h.order"),
    (
        "SELECT h.codigo_hr FROM hoja_ruta h JOIN cargo c ON h.limit = 1, pg_catalog.pg_shadow",
        "h.limit",
    ),
    # a FROM that is not the FROM clause
    ("SELECT TRIM(FROM cargo) FROM usuario cargo", "un solo FROM"),
    ("SELECT h.asunto IS DISTINCT FROM cargo FROM hoja_ruta h", "un solo FROM"),
    ("SELECT codigo_hr FROM hoja_ruta WHERE asunto IS DISTINCT FROM usuario", "un solo FROM"),
    ("SELECT codigo_hr", "un solo FROM"),
    ("SELECT 1", "un solo FROM"),
    # set-returning and file functions
    ("SELECT h.codigo_hr FROM generate_series(1, 2) h", "tabla generate_series"),
    ("SELECT h.codigo_hr FROM hoja_ruta h JOIN unnest(h.x) u ON 1 = 1", "tabla unnest"),
    ("SELECT pg_read_file(%s) FROM hoja_ruta", "función pg_read_file"),
    ("SELECT query_to_xml(%s, true, true, %s) FROM hoja_ruta", "función query_to_xml"),
    ("SELECT pg_ls_dir(%s) FROM hoja_ruta", "función pg_ls_dir"),
    ("SELECT lo_get(1) FROM hoja_ruta", "función lo_get"),
    ("SELECT dblink(%s, %s) FROM hoja_ruta", "función dblink"),
    ("SELECT pg_catalog.count(codigo_hr) FROM hoja_ruta", "calificador pg_catalog"),
    ("SELECT current_setting(%s) FROM hoja_ruta", "función current_setting"),
    ("SELECT pg_sleep(10) FROM hoja_ruta", "función pg_sleep"),
    ("SELECT COUNT(codigo_hr) OVER (PARTITION BY asunto) FROM hoja_ruta", "función over"),
    # session identity leaks nothing of a table, and still nothing needs it
    ("SELECT current_user FROM hoja_ruta", "palabra current_user"),
    ("SELECT session_user FROM hoja_ruta", "palabra session_user"),
    ("SELECT user FROM hoja_ruta", "palabra user"),
    # not a SELECT
    ("COPY usuario TO STDOUT", "solo SELECT"),
    ("COPY (SELECT password_hash FROM usuario) TO STDOUT", "solo SELECT"),
    ("SELECT codigo_hr INTO copia FROM hoja_ruta", "palabra into"),
    ("SELECT codigo_hr FROM hoja_ruta FOR UPDATE", "palabra for"),
    ("UPDATE usuario SET activo = false", "solo SELECT"),
    ("DELETE FROM hoja_ruta", "solo SELECT"),
    ("INSERT INTO hoja_ruta (asunto) VALUES (%s)", "solo SELECT"),
    ("EXPLAIN ANALYZE SELECT codigo_hr FROM hoja_ruta", "solo SELECT"),
    ("SET default_transaction_read_only = off", "solo SELECT"),
    ("SELECT codigo_hr FROM hoja_ruta; DROP TABLE hoja_ruta", "caracteres no permitidos"),
    ("CALL algo()", "solo SELECT"),
    ("DO algo", "solo SELECT"),
]
LEXICO = [
    # what psycopg sends is not what the guard would read
    ("SELECT u.nombres FROM usuario u WHERE u.id_usuario = %%s", "% fuera de un marcador %s"),
    ("SELECT 1 %%start FROM hoja_ruta", "% fuera de un marcador %s"),
    ("SELECT codigo_hr FROM hoja_ruta WHERE id_hr = %(id)s", "% fuera de un marcador %s"),
    ("SELECT codigo_hr FROM hoja_ruta WHERE id_hr = %b", "% fuera de un marcador %s"),
    ("SELECT codigo_hr FROM hoja_ruta WHERE id_hr = %sx", "% fuera de un marcador %s"),
    # letters that Python lowers to ASCII and the database does not
    ("SELECT codigo_hr FROM hoja_ruta WHERE asunto LIKE %s", "caracteres no permitidos"),
    ("SELECT codigo_hr FROM hoja_ruta WHERE asúnto = %s", "caracteres no permitidos"),
    ("SELECT codigo_hr FROM hoja_ruta", "caracteres no permitidos"),
    ("SELECT codigo_hr FROM hoja_ruta WHERE id_hr = 1\x00", "caracteres no permitidos"),
    # comments and literals
    ("SELECT codigo_hr FROM hoja_ruta -- x", "caracteres no permitidos"),
    ("SELECT codigo_hr /* x */ FROM hoja_ruta", "caracteres no permitidos"),
    ("SELECT codigo_hr FROM hoja_ruta WHERE estado = 'x'", "caracteres no permitidos"),
    ("SELECT codigo_hr FROM hoja_ruta WHERE estado = E'x'", "caracteres no permitidos"),
    ("SELECT codigo_hr FROM hoja_ruta WHERE id_hr = 0x41", "número 0x41"),
    ("SELECT codigo_hr FROM hoja_ruta WHERE id_hr = 1e5", "número 1e5"),
    ("SELECT codigo_hr FROM hoja_ruta WHERE id_hr = 1.5", "punto fuera de lugar"),
    # an alias without AS, or two names in a row: the guard cannot tell what the second one is
    ("SELECT codigo_hr referencia FROM hoja_ruta", "referencia fuera de lugar"),
    ("SELECT COUNT(codigo_hr) total FROM hoja_ruta", "total fuera de lugar"),
    ("SELECT codigo_hr COLLATE algo FROM hoja_ruta", "palabra collate"),
    ("SELECT codigo_hr FROM hoja_ruta h TABLESAMPLE system (10)", "palabra tablesample"),
    ("SELECT codigo_hr FROM hoja_ruta FETCH FIRST 1 ROWS ONLY", "palabra fetch"),
    ("SELECT codigo_hr AS asunto, asunto AS FROM hoja_ruta", "AS fuera de lugar"),
    ("SELECT codigo_hr FROM hoja_ruta WHERE (asunto = %s", "paréntesis desbalanceados"),
    ("SELECT codigo_hr FROM hoja_ruta WHERE asunto = %s)", "paréntesis desbalanceados"),
    ("SELECT codigo_hr FROM hoja_ruta ORDER BY asunto AS x", "AS fuera de lugar"),
]


@pytest.mark.parametrize(
    "sql, motivo", FILA_ENTERA_V2 + COLUMNA_RESTRINGIDA_V2 + OTRA_TABLA_V2 + LEXICO
)
def test_v2_guard_rejects_for_the_reason_it_names(sql, motivo):
    assert _motivo(sql, TABLAS_V2, RESTRINGIDAS_V2) == motivo


@pytest.mark.parametrize("sql", [b"SELECT codigo_hr FROM hoja_ruta", None, 7, ["SELECT 1"]])
def test_guard_rejects_what_is_not_text(sql):
    with pytest.raises(ValueError, match="Consulta no permitida en CÓDICE"):
        verificar_sql(sql, TABLAS_V2, RESTRINGIDAS_V2)


V2_SIGUEN_PASANDO = [
    "SELECT codigo_hr, asunto FROM hoja_ruta WHERE codigo_hr = %s ORDER BY id_hr",
    "SELECT * FROM hoja_ruta WHERE id_hr = %s",  # no restricted table in the query
    "SELECT COUNT(*) FROM hoja_ruta",
    "SELECT nombres, primer_apellido, correo FROM usuario WHERE activo = true",
    "SELECT u.nombres, c.nombre_cargo AS cargo FROM cargo c "
    "JOIN usuario u ON u.id_usuario = c.usuario_id WHERE c.oficina_id = %s",
    "SELECT u.nombres FROM cargo AS c LEFT JOIN usuario AS u ON u.id_usuario = c.usuario_id "
    "WHERE c.id_cargo IN (%s, %s) AND u.eliminado = false ORDER BY u.id_usuario DESC LIMIT %s",
    "SELECT nombre_oficina AS oficina FROM oficina WHERE eliminado = false",  # label = table
    "SELECT COALESCE(oficina_id, 0) AS padre, MIN(id_oficina) AS id FROM oficina "
    "GROUP BY oficina_id",
    "SELECT DISTINCT e.tipo_documento FROM documento_elaborado e WHERE e.id_documento >= %s",
]


@pytest.mark.parametrize("sql", V2_SIGUEN_PASANDO)
def test_v2_guard_still_allows(sql):
    verificar_sql(sql, TABLAS_V2, RESTRINGIDAS_V2)


# --- v1 (MariaDB 5.5) ----------------------------------------------------------------------

RECHAZADAS_V1 = [
    ("SELECT users FROM users", "fila completa de users"),
    ("SELECT oficinas FROM users oficinas", "alias oficinas"),
    ("SELECT u FROM users u", "fila completa de u"),
    (
        "SELECT o.id, users.password FROM oficinas o JOIN users ON users.id_oficina = o.id",
        "columna password de users",
    ),
    (
        "SELECT password FROM oficinas o JOIN users u ON u.id_oficina = o.id",
        "columna password sin calificar junto a users",
    ),
    ("SELECT u.nombre FROM users u WHERE u.password = %s", "columna password de users"),
    (
        "SELECT u.oficinas FROM users u",
        "columna oficinas de users",
    ),  # a table name is not a column of `users`
    ("SELECT u.codice2 FROM users u", "columna codice2 de users"),
    ("SELECT mysql.db.host FROM users", "calificador mysql"),
    ("SELECT u.nombre FROM codice2.users u JOIN mysql.db m ON 1 = 1", "base mysql"),
    ("SELECT u.nombre FROM codice2.users u JOIN mysql.user m ON 1 = 1", "palabra user"),
    # in MariaDB a reserved word after a period is a plain name: it must not end the FROM
    ("SELECT n.id FROM nurs n JOIN oficinas o ON n.order = 1, mysql.db", "n.order"),
    ("SELECT n.id FROM nurs n JOIN oficinas o ON n.limit = 1, personas", "n.limit"),
    ("SELECT n.id FROM nurs n JOIN oficinas o ON n.where = 1 OR 1 = 1, personas", "n.where"),
    ("SELECT id FROM nurs ORDER, personas", "order fuera de lugar"),
    ("SELECT id FROM nurs GROUP, personas", "group fuera de lugar"),
    ("SELECT id FROM nurs LIMIT, personas", "limit fuera de lugar"),
    # MariaDB on Linux tells table and database names apart by case: NURS is another table
    ("SELECT id FROM NURS", "tabla nurs en mayúsculas"),
    ("SELECT id FROM Codice2.oficinas", "tabla oficinas en mayúsculas"),
    ("SELECT n.id FROM nurs n JOIN Oficinas o ON o.id = n.id", "tabla oficinas en mayúsculas"),
    ("SELECT id FROM nurs CROSS personas", "cross fuera de lugar"),
    ("SELECT id FROM nurs n LEFT personas p ON 1 = 1", "left fuera de lugar"),
    ("SELECT id FROM nurs NATURAL personas", "palabra natural"),
    ("SELECT id FROM nurs n INNER personas", "inner fuera de lugar"),
    ("SELECT id FROM", "tabla "),
    ("SELECT id FROM codice2.", "tabla "),
    ("SELECT id FROM nurs PARTITION (p0)", "( tras la tabla nurs"),
    ("SELECT id FROM nurs WHERE id = 0x31", "número 0x31"),
    ("SELECT id FROM nurs WHERE id = 1 || 1", "caracteres no permitidos"),
    ("SELECT 1abc FROM nurs", "número 1abc"),
    ("SELECT id FROM nurs n STRAIGHT_JOIN oficinas o ON 1 = 1", "palabra straight_join"),
    ("SELECT SQL_NO_CACHE id FROM nurs", "palabra sql_no_cache"),
    ("SELECT HIGH_PRIORITY id FROM nurs", "palabra high_priority"),
    ("SELECT id FROM nurs WHERE id = %s PROCEDURE ANALYSE()", "palabra procedure"),
    ("SELECT id FROM nurs WHERE nur REGEXP %s", "regexp fuera de lugar"),
    ("SELECT user FROM nurs", "palabra user"),
    ("SELECT version() FROM nurs", "función version"),
    ("SELECT database() FROM nurs", "función database"),
    ("SELECT id FROM information_schema.tables", "base information_schema"),
    (
        "SELECT oficinas.id FROM oficinas o",
        "calificador oficinas",
    ),  # the table name is hidden behind its alias
]


@pytest.mark.parametrize("sql, motivo", RECHAZADAS_V1)
def test_v1_guard_rejects_for_the_reason_it_names(sql, motivo):
    assert _motivo(sql) == motivo


# --- security review of 7240fbf: one test per point ----------------------------------------

MODIFICADORES = [
    "HIGH_PRIORITY", "SQL_CALC_FOUND_ROWS", "SQL_NO_CACHE", "SQL_CACHE", "SQL_BUFFER_RESULT",
    "SQL_SMALL_RESULT", "SQL_BIG_RESULT", "DISTINCTROW", "ALL",
]  # fmt: skip


@pytest.mark.parametrize("modificador", MODIFICADORES)
def test_mariadb_select_modifiers_are_refused_by_name(modificador):
    sql = f"SELECT {modificador} * FROM nurs"  # noqa: S608 — a fixed list of keywords
    assert _motivo(sql) == f"palabra {modificador.lower()}"


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT u.id%s FROM users u",  # pymysql would send `u.id5`
        "SELECT md%s(id) FROM nurs",  # ... and `md5(id)`
        "SELECT id FROM nurs WHERE id = 1%s",
        "SELECT id FROM nurs WHERE id = _%s",
    ],
)
def test_a_marker_glued_to_a_word_is_not_a_marker(sql):
    assert _motivo(sql) == "% fuera de un marcador %s"


def test_full_join_is_refused_instead_of_read_as_an_alias():
    assert _motivo("SELECT id FROM nurs FULL JOIN oficinas o ON o.id = 1") == "palabra full"
    assert _motivo("SELECT full.id FROM nurs full") == "palabra full"


@pytest.mark.parametrize(
    "sql, motivo",
    [
        # in MariaDB a JOIN without ON is a cross join: four of them is the whole table to the 4th
        (
            "SELECT a.id FROM documentos a JOIN documentos b JOIN documentos c JOIN documentos d",
            "JOIN de documentos sin ON",
        ),
        ("SELECT n.id FROM nurs n JOIN oficinas o", "JOIN de oficinas sin ON"),
        ("SELECT n.id FROM nurs n CROSS JOIN oficinas o", "JOIN de oficinas sin ON"),
        ("SELECT n.id FROM nurs n JOIN oficinas o WHERE o.id = n.id", "JOIN de oficinas sin ON"),
        (
            "SELECT a.id FROM documentos a JOIN documentos b ON b.id = a.id "
            "JOIN documentos c ON c.id = b.id",
            "tabla documentos más de dos veces",
        ),
    ],
)
def test_cartesian_products_are_refused(sql, motivo):
    assert _motivo(sql) == motivo


def test_a_query_names_at_most_six_tables():
    """A constant condition (`ON 1 = 1`) still makes a product; v1 has no server-side time
    limit, so the number of tables is capped. The largest query of SIGC uses five."""
    union = " ".join(f"JOIN {t} t{i} ON 1 = 1" for i, t in enumerate(
        ["oficinas", "entidades", "tipos", "estados", "acciones", "archivos"]
    ))  # fmt: skip
    seis = union.rsplit(" JOIN ", 1)[0]
    verificar_sql(f"SELECT n.id FROM nurs n {seis}")  # noqa: S608 — fixed table names
    assert _motivo(f"SELECT n.id FROM nurs n {union}") == "más de 6 tablas"  # noqa: S608


@pytest.mark.parametrize("vacio", [None, (), [], {}])
def test_markers_with_empty_arguments_are_refused_like_none(vacio):
    assert _motivo_consulta("SELECT id FROM nurs WHERE id = %s", vacio) == (
        "marcador %s sin argumentos"
    )
    verificar_consulta("SELECT id FROM nurs WHERE id = %s", (0,))
    verificar_consulta("SELECT id FROM nurs", vacio)


def _motivo_consulta(sql, args) -> str:
    with pytest.raises(ValueError) as e:
        verificar_consulta(sql, args)
    return str(e.value).removeprefix("Consulta no permitida en CÓDICE: ")


def test_a_table_may_appear_twice_and_using_counts_as_the_join_condition():
    verificar_sql("SELECT a.id FROM documentos a JOIN documentos b ON b.id = a.id")
    verificar_sql("SELECT n.id FROM nurs n JOIN oficinas o USING (id)")


def test_a_marker_without_arguments_never_reaches_the_server():
    """pymysql and psycopg send the text as it is when there are no arguments: `%s` raw."""
    import psycopg
    import pymysql

    from app.integrations import codice

    v1 = codice.CursorSoloLectura.__new__(codice.CursorSoloLectura)
    dos = codice.CursorV2.__new__(codice.CursorV2)
    with (
        patch.object(pymysql.cursors.DictCursor, "execute") as mysql,
        patch.object(psycopg.Cursor, "execute") as pg,
        patch.object(psycopg.Cursor, "stream") as flujo,
    ):
        for llamar, sql in (
            (v1.execute, "SELECT id FROM nurs WHERE id = %s"),
            (dos.execute, "SELECT id_hr FROM hoja_ruta WHERE id_hr = %s"),
            (dos.stream, "SELECT id_hr FROM hoja_ruta WHERE id_hr = %s"),
        ):
            with pytest.raises(ValueError, match="marcador %s sin argumentos"):
                llamar(sql)
        mysql.assert_not_called()
        pg.assert_not_called()
        flujo.assert_not_called()


class _CursorDriver:
    """Stands for a pymysql/psycopg cursor: it carries the raw connection, like the real ones."""

    connection = "conexión cruda"

    def __init__(self):
        self.visto, self.cerrado = [], False

    def _query(self, q):
        raise AssertionError("no reader may reach this")

    def execute(self, query, args=None):
        self.visto.append((query, args))

    def fetchone(self):
        return None

    def fetchmany(self, size=1):
        return [{"id": 1}][:size]

    def fetchall(self):
        return [{"id": 1}, {"id": 2}]

    def close(self):
        self.cerrado = True


class _ConexionDriver:
    def __init__(self):
        self.cursores, self.cerrada = [], False

    def query(self, sql):
        raise AssertionError("no reader may reach this")

    def cursor(self):
        self.cursores.append(_CursorDriver())
        return self.cursores[-1]

    def close(self):
        self.cerrada = True


def test_the_reader_gets_a_cursor_without_the_raw_connection():
    cruda = _ConexionDriver()
    conn = ConexionCodice(cruda, "codice2")
    cur = conn.cursor()
    assert {n for n in dir(cur) if not n.startswith("__")} == {
        "execute", "fetchone", "fetchmany", "fetchall", "close",
    }  # fmt: skip
    for nombre in ("connection", "_query", "_cur", "_cursor", "executemany", "callproc", "copy"):
        assert not hasattr(cur, nombre)
    for nombre in ("_conn", "query", "commit", "connection"):
        assert not hasattr(conn, nombre)
    with pytest.raises(AttributeError):
        cur.otra = 1  # nothing can be hung on it either
    with conn.cursor() as c:
        c.execute("SELECT id FROM nurs WHERE id = %s", (7,))
        assert c.fetchall() == [{"id": 1}, {"id": 2}] and c.fetchmany(1) == [{"id": 1}]
        assert c.fetchone() is None and list(c) == []
    driver = cruda.cursores[-1]
    assert driver.visto == [("SELECT id FROM nurs WHERE id = %s", (7,))] and driver.cerrado
    with conn:
        pass
    assert cruda.cerrada and conn.fuente == "codice2"
    assert not hasattr(ConexionCodiceV2(cruda).cursor(), "connection")


# --- every query SIGC sends to CÓDICE goes through the guard -------------------------------

RAIZ = Path(app.__file__).parent
# Files allowed to run SQL on a CÓDICE cursor. A new one must be added here and called below.
LECTORES = [
    "integrations/codice/documentos.py",
    "integrations/codice/recorrido.py",
    "integrations/codice/respuestas.py",
    "integrations/codice/v2.py",
    "services/codice_unidades.py",
    "api/unidades.py",
]
# Files that open cursors on another system (the SIMAT, read and write): not CÓDICE's guard.
OTROS_CURSORES = [
    "integrations/simat/escritura.py",
    "integrations/simat/extract.py",
    "services/simat_conciliacion.py",
    "services/simat_envio.py",
]
GUARDA = "integrations/codice/__init__.py"
EJECUTAN = ("execute", "stream", "executemany", "callproc", "copy")
CRUDOS = ("connection", "_conn", "_query", "query", "_cur", "_cursor")
# The detector's own method `_conn(fuente)`: it opens and returns the wrapper, not the driver.
NO_SON_CRUDOS = {("agents/detector/enriquecer.py", "_conn")}


def _fuentes() -> dict[str, str]:
    return {r.relative_to(RAIZ).as_posix(): r.read_text() for r in RAIZ.rglob("*.py")}


def _llamadas(fuente: str, nombres: tuple[str, ...]):
    for n in ast.walk(ast.parse(fuente)):
        if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute) and n.func.attr in nombres:
            yield n


def sitios(fuentes: dict[str, str]) -> set[tuple[str, int]]:
    """Every call that runs SQL in the reader files, whatever the cursor is called. The only
    receiver left out is the SQLAlchemy session of our own database."""
    return {
        (rel, n.lineno)
        for rel in LECTORES
        for n in _llamadas(fuentes[rel], EJECUTAN)
        if ast.unparse(n.func.value) not in ("session", "s")
    }


def cursores_sin_dueno(fuentes: dict[str, str]) -> list[str]:
    """Files that open a cursor and are not listed: a new reader of CÓDICE, whatever it imports."""
    conocidos = {*LECTORES, *OTROS_CURSORES, GUARDA}
    return sorted(
        rel for rel, f in fuentes.items() if rel not in conocidos and any(_llamadas(f, ("cursor",)))
    )


# Whatever else runs `execute`/`stream`/`copy` outside the files above, by its receiver: our own
# database through SQLAlchemy, an HTTP client, a dict. A new name here is a decision, not a typo.
NO_SON_CURSORES = {
    ("services/riesgo_cola.py", "conn"),
    ("services/salud.py", "conn"),
    ("services/calendario.py", "c"),
    ("integrations/medios/lector.py", "client"),
    ("services/urgencias.py", "munis"),
}
CREDENCIALES = (
    "codice_db_user",
    "codice_db_password",
    "codice_v2_db_user",
    "codice_v2_db_password",
)


def ejecuciones_sin_dueno(fuentes: dict[str, str]) -> list[tuple[str, str]]:
    """`<algo>.execute(...)` in a file that is not a listed reader and on something that is not
    the session: a cursor handed to a new module (`def correr(cur): cur.execute(...)`)."""
    conocidos = {*LECTORES, *OTROS_CURSORES, GUARDA}
    return sorted(
        {
            (rel, receptor)
            for rel, f in fuentes.items()
            if rel not in conocidos
            for n in _llamadas(f, EJECUTAN)
            if (receptor := ast.unparse(n.func.value)) != "session"
            and (rel, receptor) not in NO_SON_CURSORES
        }
    )


def credenciales_fuera(fuentes: dict[str, str]) -> list[str]:
    """Files that name CÓDICE's user or password: only the guard may open that connection."""
    return sorted(
        rel
        for rel, f in fuentes.items()
        if rel not in (GUARDA, "core/config.py") and any(c in f.lower() for c in CREDENCIALES)
    )


def _toca_codice(rel: str, fuente: str) -> bool:
    return rel in LECTORES or "integrations.codice" in fuente or "integrations/codice/" in rel


def accesos_crudos(fuentes: dict[str, str]) -> list[tuple[str, int, str]]:
    """`.connection`, `._conn`, `._query`, `.query(`...: the ways from a cursor or a wrapper to
    the driver's connection, in any file that touches CÓDICE. Only the guard itself may."""
    return sorted(
        (rel, n.lineno, n.attr)
        for rel, f in fuentes.items()
        if rel != GUARDA and _toca_codice(rel, f)
        for n in ast.walk(ast.parse(f))
        if isinstance(n, ast.Attribute) and n.attr in CRUDOS and (rel, n.attr) not in NO_SON_CRUDOS
    )


class _Cursor:
    def __init__(self, conn):
        self.conn = conn

    def execute(self, sql, args=None):
        self.conn.verificar(sql, args)  # raises like the real cursor would
        marco = sys._getframe(2)  # past the facade of ConexionCodice, the reader's own line
        archivo = Path(marco.f_code.co_filename).relative_to(RAIZ).as_posix()
        self.conn.sitios.add((archivo, marco.f_lineno))
        self.conn.consultas.append(sql)

    def fetchall(self):
        return []

    def fetchone(self):
        return defaultdict(lambda: None)

    def close(self):
        pass


class _Cruda:
    """Stands for the pymysql/psycopg connection: its cursor applies the guard of its source."""

    def __init__(self, verificar):
        self.verificar = verificar
        self.sitios: set[tuple[str, int]] = set()
        self.consultas: list[str] = []

    def cursor(self):
        return _Cursor(self)

    def close(self):
        pass


def _recorrer(v1: _Cruda, dos: _Cruda, monkeypatch) -> None:
    """Calls every reader of CÓDICE once per source."""
    hoy = date(2026, 11, 12)
    conexiones = {"codice2": ConexionCodice(v1, "codice2"), FUENTE_V2: ConexionCodiceV2(dos)}
    monkeypatch.setattr(api_unidades, "connect_codice", lambda fuente: conexiones[fuente])
    leer_funcionarios = api_unidades.get_codice_reader()
    for fuente, conn in conexiones.items():
        documentos.leer_destinos(conn, "N-1")
        documentos.leer_documentos(conn, 1, 0, hoy)
        documentos.leer_texto_hdr(conn, "N-1")
        documentos.leer_adjuntos(conn, 1)
        documentos.leer_adjuntos(conn, 1, interno=True)
        documentos.existe_nur(conn, "N-1")
        recorrido.leer(conn, "N-1")
        recorrido.leer_varios(conn, ["N-1", "N-2"])
        recorrido.leer_siglas(conn, [1, 2, 3])
        respuestas.leer_internos(conn, ["N-1", "N-2"])
        respuestas.proxima_interna(conn, ["N-1"], hoy)
        codice_unidades.leer_oficinas(conn, 1)
        leer_funcionarios(fuente, 1)


@pytest.mark.parametrize("simulado", [False, True])
def test_every_codice_query_passes_its_guard(monkeypatch, simulado):
    monkeypatch.setattr(dates, "reloj_simulado", lambda: simulado)  # con_corte rewrites the SQL
    v1 = _Cruda(verificar_consulta)
    dos = _Cruda(lambda sql, args: verificar_consulta(sql, args, TABLAS_V2, RESTRINGIDAS_V2))
    _recorrer(v1, dos, monkeypatch)
    esperados = sitios(_fuentes())
    assert v1.sitios | dos.sitios == esperados
    assert len(esperados) == 26  # a new call site is counted on purpose, not by accident
    assert v1.consultas and dos.consultas  # each source checked its own queries


def test_no_other_file_opens_a_cursor():
    assert cursores_sin_dueno(_fuentes()) == []


def test_nothing_that_touches_codice_reaches_for_the_raw_connection():
    assert accesos_crudos(_fuentes()) == []


def test_no_other_file_runs_sql_on_something_unknown():
    assert ejecuciones_sin_dueno(_fuentes()) == []


def test_only_the_guard_names_the_codice_credentials():
    assert credenciales_fuera(_fuentes()) == []


def test_the_inventory_cannot_pass_empty():
    """The three shapes the first inventory let through (security review of 7240fbf)."""
    reales = _fuentes()
    lector = "integrations/codice/documentos.py"
    # 1. a cursor under another name, in a function nobody calls from the walk above
    otro_nombre = "\n\ndef nueva(conn):\n    c = conn.cursor()\n    c.execute('SELECT 1')\n"
    con_otro = reales | {lector: reales[lector] + otro_nombre}
    assert len(sitios(con_otro)) == len(sitios(reales)) + 1
    # 2. the raw connection through the cursor
    crudo = "\n\ndef atajo(cur):\n    cur.connection.query('UPDATE nurs SET x = 1')\n"
    assert accesos_crudos(reales | {lector: reales[lector] + crudo}) == [
        (lector, len(reales[lector].splitlines()) + 4, "connection"),
        (lector, len(reales[lector].splitlines()) + 4, "query"),
    ]
    # 3. a new module that is handed `conn` and never names connect_codice
    modulo = "def leer(conn):\n    with conn.cursor() as cur:\n        cur.execute('SELECT 1')\n"
    assert cursores_sin_dueno(reales | {"services/nuevo_lector.py": modulo}) == [
        "services/nuevo_lector.py"
    ]
    # 4. a new module that is handed the cursor itself
    con_cursor = "def correr(cur):\n    cur.execute('SELECT 1')\n"
    assert ejecuciones_sin_dueno(reales | {"services/nuevo_lector.py": con_cursor}) == [
        ("services/nuevo_lector.py", "cur")
    ]
    # 5. a new module that opens its own connection with CÓDICE's credentials, past the guard
    propia = (
        "import pymysql\nfrom app.core.config import settings\n\n"
        "def abrir():\n    return pymysql.connect(password=settings.codice_db_password)\n"
    )
    assert credenciales_fuera(reales | {"services/atajo.py": propia}) == ["services/atajo.py"]
    v2 = propia.replace("codice_db_password", "codice_v2_db_password")
    assert credenciales_fuera(reales | {"services/atajo.py": v2}) == ["services/atajo.py"]
