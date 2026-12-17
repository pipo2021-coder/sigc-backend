from app.integrations.simat.escritura import TABLAS_SIMAT
from scripts.simat_copia import copiar

FILAS = {
    "principal": [
        {"idprincipal": 1, "descripcion": "Ñandú"},
        {"idprincipal": 2, "descripcion": "b"},
    ],
    "demanda": [{"iddemanda": 7, "idprincipal": 1}],
}


class FakeCursor:
    def __init__(self):
        self._res = []

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def execute(self, sql, args=None):
        if sql.startswith("SHOW CREATE TABLE"):
            t = sql.split("`")[1]
            cols = ", ".join(f"`{c}` varchar(50)" for c in self._cols(t))
            self._res = [{"Table": t, "Create Table": f"CREATE TABLE `{t}` ({cols})"}]
        else:
            self._res = [dict(r) for r in FILAS.get(sql.split("`")[1], [])]

    @staticmethod
    def _cols(t):
        return list(FILAS[t][0]) if t in FILAS else ["id"]

    def fetchone(self):
        return self._res[0]

    def fetchall(self):
        return self._res


class FakeOrigen:
    def cursor(self):
        return FakeCursor()


def _contar(conn, tabla):
    with conn.cursor() as cur:
        cur.execute(f"SELECT COUNT(*) AS n FROM `{tabla}`")  # noqa: S608
        return cur.fetchone()["n"]


def test_copiar_crea_tablas_y_filas(simat_db):
    res = copiar(FakeOrigen(), simat_db)
    assert res == {t: len(FILAS.get(t, [])) for t in TABLAS_SIMAT}
    assert res["principal"] == 2 and res["demanda"] == 1
    with simat_db.cursor() as cur:
        cur.execute("SELECT descripcion FROM principal ORDER BY idprincipal")
        assert [r["descripcion"] for r in cur.fetchall()] == ["Ñandú", "b"]


def test_copiar_es_repetible(simat_db):
    copiar(FakeOrigen(), simat_db)
    copiar(FakeOrigen(), simat_db)
    assert _contar(simat_db, "principal") == 2
    assert _contar(simat_db, "demanda") == 1


def test_modo_sql_global_vacio_y_sesion_estricta(simat_db):
    with simat_db.cursor() as cur:
        cur.execute("SELECT @@GLOBAL.sql_mode AS g, @@SESSION.sql_mode AS s")
        fila = cur.fetchone()
    assert fila["g"] == ""
    assert "STRICT_TRANS_TABLES" in fila["s"]


def test_inserta_fecha_cero_en_principal(simat_db):
    with simat_db.cursor() as cur:
        cur.execute(
            "INSERT INTO principal (idprincipal, fecha, alarmstate, porquealarm, detallecda,"
            " alarmfecha) VALUES (1, '2026-01-01', '', '', '', '0000-00-00 00:00:00')"
        )
    assert _contar(simat_db, "principal") == 1


def test_main_rechaza_destino_no_local(monkeypatch, capsys):
    import pytest

    from app.core.config import settings
    from scripts.simat_copia import main

    for escritura, real in (("10.0.0.5", None), ("simat", "simat"), ("localhost", "localhost")):
        monkeypatch.setattr(settings, "simat_escritura_host", escritura)
        monkeypatch.setattr(settings, "simat_db_host", real)
        with pytest.raises(SystemExit) as e:
            main()
        assert e.value.code == 1
    assert "copia local" in capsys.readouterr().out
