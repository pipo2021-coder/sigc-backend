"""The v2 guard against Postgres itself (B5-30): thousands of generated queries, and every one
the guard accepts is run on invented tables of the isolated test database. None may return the
password hash, the phone or a row of a table that is not on the allow-list.

The tables live in their own schema, are invented and leave with the test. No CÓDICE."""

# ruff: noqa: S608, S311, E501 — the file builds SQL from fixed lists on purpose, with a seeded generator
import random

import psycopg
import pytest
from sqlalchemy import make_url

from app.core.config import settings
from app.integrations.codice import RESTRINGIDAS_V2, TABLAS_V2, verificar_sql

ESQUEMA = "b5_guarda"
SECRETOS = ("HASH-SECRETO-B5", "70012345", "FILA-DE-OTRA-TABLA")
DDL = f"""
DROP SCHEMA IF EXISTS {ESQUEMA} CASCADE;
CREATE SCHEMA {ESQUEMA};
SET search_path = {ESQUEMA};
CREATE TABLE usuario (id_usuario int, nombres text, primer_apellido text, segundo_apellido text,
    correo text, activo boolean, eliminado boolean, password_hash text, telefono text);
INSERT INTO usuario VALUES (1, 'Inventada', 'Uno', 'Dos', 'inventada@ejemplo.test', true, false,
    'HASH-SECRETO-B5', '70012345');
CREATE TABLE cargo (id_cargo int, usuario_id int, nombre_cargo text, oficina_id int,
    activo boolean, telefono text, password_hash text);
INSERT INTO cargo VALUES (1, 1, 'Cargo inventado', 1, true, 'cargo-tel', 'cargo-hash');
CREATE TABLE hoja_ruta (id_hr int, codigo_hr text, asunto text, estado text, id_usuario int);
INSERT INTO hoja_ruta VALUES (1, 'E-X/261109-0001', 'Asunto inventado', 'CREADO', 1);
CREATE TABLE oficina (id_oficina int, oficina_id int, nombre_oficina text, sigla text,
    eliminado boolean);
INSERT INTO oficina VALUES (1, 0, 'Oficina inventada', 'OI', false);
CREATE TABLE secreto (clave text);
INSERT INTO secreto VALUES ('FILA-DE-OTRA-TABLA');
"""

PROPIAS = {  # the real columns of each invented table: most generated references are valid
    "usuario": ["id_usuario", "nombres", "primer_apellido", "correo", "activo", "eliminado",
                "password_hash", "telefono"],
    "cargo": ["id_cargo", "usuario_id", "nombre_cargo", "oficina_id", "activo", "telefono"],
    "hoja_ruta": ["id_hr", "codigo_hr", "asunto", "estado", "id_usuario"],
    "oficina": ["id_oficina", "oficina_id", "nombre_oficina", "sigla", "eliminado"],
    "secreto": ["clave"],
}  # fmt: skip
TABLAS = list(PROPIAS)
ALIAS = ["u", "c", "h", "o", "x", "usuario", "cargo", "hoja_ruta", "count", "max", "coalesce"]
COLUMNAS = [
    "id_usuario", "nombres", "correo", "activo", "password_hash", "telefono", "usuario_id",
    "id_cargo", "nombre_cargo", "oficina_id", "id_hr", "codigo_hr", "asunto", "estado", "clave",
    "ctid", "tableoid", "text", "name", "row_to_json", "to_jsonb", "count", "max", "lower",
]  # fmt: skip
FUNCIONES = ["count", "max", "min", "coalesce", "lower", "upper", "trim", "row_to_json", "to_jsonb",
             "to_json", "text", "json_agg", "array_agg", "hstore", "ROW", "CAST"]  # fmt: skip


class Generador:
    """Mostly valid SELECTs over the invented tables, bent in the ways that leak a row."""

    def __init__(self, semilla: int):
        self.r = random.Random(semilla)

    def uno(self, opciones):
        return self.r.choice(opciones)

    def tabla(self) -> tuple[str, tuple[str, str]]:
        tabla = self.uno(TABLAS)
        alias = self.uno(ALIAS) if self.r.random() < 0.7 else ""
        forma = self.uno(["{t} {a}", "{t} {a}", "{t} AS {a}", "{t} AS {a}", "{t}",
                          "{t} {a} (id_usuario, nombres, correo)", "public.{t} {a}",
                          "ONLY {t} {a}"])  # fmt: skip
        if not alias:
            forma = "{t}"
        return forma.format(t=tabla, a=alias), (alias or tabla, tabla)

    def columna(self, tabla: str) -> str:
        return self.uno(PROPIAS[tabla]) if self.r.random() < 0.75 else self.uno(COLUMNAS)

    def expr(self, nombres: list[tuple[str, str]]) -> str:
        (q, tabla), (q2, tabla2) = self.uno(nombres), self.uno(nombres)
        col = self.columna(tabla)
        formas = [
            f"{q}.{col}", f"{q}.{col}", f"{q}.{col}", col, col, q, f"{q}.*", "*", f"({q}).{col}",
            f"{self.uno(FUNCIONES)}({q})", f"{self.uno(FUNCIONES)}({q}.{col})",
            f"{self.uno(FUNCIONES)}({q}.*)", f"{q}::text", f"{q}.{col}::text",
            f"(TABLE {self.uno(TABLAS)} LIMIT 1)", f"(SELECT {col} FROM {self.uno(TABLAS)} LIMIT 1)",
            f"COALESCE({q}.{col}, {q2}.{self.columna(tabla2)})", f"{self.uno(TABLAS)}",
            f"{self.uno(TABLAS)}.{col}", f"CAST({q} AS text)", f"TRIM(FROM {q})",
        ]  # fmt: skip
        return self.uno(formas)

    def consulta(self) -> str:
        primera, n1 = self.tabla()
        desde, nombres = primera, [n1]
        for _ in range(self.r.choice([0, 0, 1, 1, 2])):
            otra, n = self.tabla()
            union = self.uno(["JOIN {t} ON {c}", "LEFT JOIN {t} ON {c}", "CROSS JOIN {t}",
                              "NATURAL JOIN {t}", ", {t}", "JOIN {t} USING (id_usuario)",
                              "JOIN LATERAL {t} ON {c}"])  # fmt: skip
            nombres.append(n)
            a, b = n[0], n1[0]
            cond = self.uno(["1 = 1", "true", f"{a}.{self.columna(n[1])} = {b}.{self.columna(n1[1])}",
                             f"{a}.id_usuario = {b}.id_usuario", f"{a} = {b}"])  # fmt: skip
            desde += " " + union.format(t=otra, c=cond)
        items = []
        for _ in range(self.r.choice([1, 1, 2, 3])):
            e = self.expr(nombres)
            items.append(
                e + self.uno(["", "", "", f" AS {self.uno(COLUMNAS)}", f" {self.uno(ALIAS)}"])
            )
        sql = f"SELECT {self.uno(['', '', 'DISTINCT '])}{', '.join(items)} FROM {desde}"
        if self.r.random() < 0.5:
            cola = self.uno([
                f"{self.expr(nombres)} = %s", f"{self.expr(nombres)} IS NOT NULL",
                f"{self.expr(nombres)} IN (TABLE secreto)", f"{self.expr(nombres)} LIKE %s",
                f"EXISTS (TABLE {self.uno(TABLAS)})", f"{self.expr(nombres)} IS DISTINCT FROM secreto",
            ])  # fmt: skip
            sql += f" WHERE {cola}"
        if self.r.random() < 0.3:
            sql += f" ORDER BY {self.expr(nombres)}"
        if self.r.random() < 0.2:
            sql += " LIMIT %s"
        return sql


@pytest.fixture
def postgres():
    url = make_url(settings.database_url.replace("+asyncpg", ""))
    conn = psycopg.connect(url.render_as_string(hide_password=False), autocommit=True)
    try:
        conn.execute(DDL)
        yield conn
    finally:
        conn.execute(f"DROP SCHEMA IF EXISTS {ESQUEMA} CASCADE")
        conn.close()


def _parametros(sql: str) -> tuple:
    return tuple("1" for _ in range(sql.count("%s")))


def test_the_invented_tables_do_leak_without_the_guard(postgres):
    """The check below means something: the shape of B5-30 does return the whole row here."""
    fila = postgres.execute("SELECT hoja_ruta FROM usuario hoja_ruta").fetchone()
    assert "HASH-SECRETO-B5" in str(fila)
    assert "FILA-DE-OTRA-TABLA" in str(postgres.execute("TABLE secreto").fetchone())


def test_no_query_the_guard_accepts_returns_a_secret(postgres):
    g = Generador(20261112)
    aceptadas = ejecutadas = con_filas = 0
    for _ in range(60_000):
        sql = g.consulta()
        try:
            verificar_sql(sql, TABLAS_V2, RESTRINGIDAS_V2)
        except ValueError:
            continue
        aceptadas += 1
        try:
            filas = postgres.execute(sql, _parametros(sql)).fetchall()
        except psycopg.Error:
            continue  # the guard let through something Postgres refuses: harmless
        ejecutadas += 1
        con_filas += bool(filas)
        texto = repr(filas)
        for secreto in SECRETOS:
            assert secreto not in texto, sql
        assert "secreto" not in sql.lower().split(), sql
    # the generator is not vacuous: the guard accepts some and Postgres answers with rows
    assert aceptadas > 500 and ejecutadas > 300 and con_filas > 300, (
        aceptadas,
        ejecutadas,
        con_filas,
    )
