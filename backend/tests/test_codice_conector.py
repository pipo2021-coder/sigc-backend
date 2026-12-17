from unittest.mock import patch

import pymysql
import pytest

from app.integrations.codice import (
    ConexionCodice,
    CursorSoloLectura,
    connect_codice,
    entidades_configuradas,
    verificar_sql,
)

PERMITIDAS = [
    "SELECT id, padre, oficina, sigla, id_entidad FROM oficinas WHERE id_entidad = %s",
    "select d.id, d.nur FROM documentos d JOIN nurs_documentos n ON n.id_documento = d.id",
    "SELECT id, id_oficina, nombre, cargo, email, habilitado FROM users WHERE id_oficina = %s",
    "SELECT id, entidad, sigla FROM entidades WHERE id = %s",
    "SELECT d.id, d.nur, d.codigo FROM documentos d JOIN nurs_documentos n"
    " ON n.id_documento = d.id WHERE d.id > %s ORDER BY d.id LIMIT %s",
    "SELECT id FROM codice_emapa.oficinas WHERE id_entidad IN (%s, %s)",
    "SELECT COUNT(*) FROM nurs",
    "SELECT id, nur FROM nurs WHERE id > %s ORDER BY fecha_creacion, nur LIMIT %s",
    "SELECT u.id, u.nombre FROM users u WHERE u.habilitado = 1",
    "SELECT o.id FROM codice2.oficinas o JOIN codice_emapa.entidades e ON e.id = o.id_entidad",
]
RECHAZADAS = [
    "DELETE FROM oficinas",
    "SELECT 1; DELETE FROM oficinas",
    "SELECT * FROM oficinas INTO OUTFILE '/tmp/x'",
    "SELECT id FROM oficinas FOR UPDATE",
    "SELECT id FROM oficinas LOCK IN SHARE MODE",
    "SELECT * FROM users",
    "SELECT password FROM users",
    "SELECT id FROM personas",
    "SELECT id FROM oficinas, personas",
    "SELECT id FROM (SELECT 1 AS id) t",
    "/* x */ UPDATE tipos SET tipo = tipo",
    "SELECT id FROM oficinas /*! UNION SELECT password FROM users */",
    "SELECT id FROM oficinas /*!50000 INTO OUTFILE '/tmp/x' */",
    "SELECT id FROM oficinas WHERE id=1--1 UNION SELECT password FROM users",
    "SELECT id FROM oficinas WHERE nombre='--' UNION SELECT password FROM users",
    "SELECT '/*', (SELECT password FROM users LIMIT 1), '*/' FROM oficinas",
    "SELECT `a'b` FROM oficinas WHERE 1=1 UNION SELECT password FROM users WHERE `c'd`",
    "SELECT o.id FROM oficinas o JOIN entidades e ON e.id=o.id_entidad, personas p",
    "SELECT o.id FROM oficinas o USE INDEX (x), personas p",
    "SELECT o.id FROM oficinas o STRAIGHT_JOIN personas p ON 1=1",
    "SELECT id FROM oficinas WHERE sleep(1000)",
    "SELECT load_file('/etc/passwd') FROM oficinas",
    "SELECT id FROM otradb.oficinas",
    "SELECT id, telefono FROM users",
    "SELECT id FROM oficinas UNION SELECT id FROM entidades",
    "SELECT COUNT(*) FROM users",
    "SELECT u.password FROM users u",
    "SELECT password FROM users password",
    "select id from nurs where id in (select password from oficinas, users)",
    "select id from nurs where id in (select 1 from oficinas, mysql.user)",
    "select id from nurs where id in (select 1 from oficinas,information_schema.tables)",
    "select (select 1 from oficinas, users) from nurs",
    "select 1 from nurs where id in (1,2) and (select 1 from oficinas where 1 in"
    " (select 1 from entidades,users))",
    "select @a:=1 from nurs",
    "SELECT id FROM oficinas, entidades WHERE id = %s",
    "select password from nurs `where`, users",
    "select 1 from nurs `order`, mysql.user",
    "select 1 from nurs as `limit`, information_schema.tables",
    "SELECT id FROM nurs WHERE id = %s, id = 2 ORDER BY id",
    "WITH x AS (SELECT 1) SELECT * FROM x",
]


@pytest.mark.parametrize("sql", PERMITIDAS)
def test_guard_allows_whitelisted_selects(sql):
    verificar_sql(sql)


@pytest.mark.parametrize("sql", RECHAZADAS)
def test_guard_rejects_everything_else(sql):
    with pytest.raises(ValueError, match="Consulta no permitida en CÓDICE"):
        verificar_sql(sql)


def test_comment_cannot_hide_a_forbidden_table():
    with pytest.raises(ValueError):
        verificar_sql("SELECT id FROM oficinas -- ok\n JOIN personas p ON 1=1")


def test_configured_entities(monkeypatch):
    from app.core.config import settings

    monkeypatch.setattr(settings, "codice_entidades", "codice2:1, codice_emapa:9")
    assert entidades_configuradas() == [("codice2", 1), ("codice_emapa", 9)]


def test_connect_rejects_unknown_database():
    with pytest.raises(ValueError):
        connect_codice("mysql")


def test_cursor_rejects_before_reaching_the_server():
    cur = CursorSoloLectura.__new__(CursorSoloLectura)
    with patch.object(pymysql.cursors.DictCursor, "execute") as parent:
        with pytest.raises(ValueError):
            cur.execute("DELETE FROM oficinas")
        parent.assert_not_called()
    for fn, args in ((cur.executemany, ("SELECT 1", [])), (cur.callproc, ("p",))):
        with pytest.raises(ValueError):
            fn(*args)


def test_wrapper_exposes_no_raw_connection_methods():
    w = ConexionCodice(object())
    assert not hasattr(w, "query")
    assert not hasattr(w, "commit")
