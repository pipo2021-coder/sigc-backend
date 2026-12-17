from datetime import date
from uuid import uuid4

import pytest
from sqlalchemy import func, select

from app.core.db import SessionLocal
from app.integrations.codice import verificar_sql
from app.integrations.codice.documentos import (
    SQL_DOCUMENTOS,
    cargar_documentos,
    leer_documentos,
    leer_texto_hdr,
    marca,
)
from app.models import StagingCodiceDocumento


def _doc(i):
    return {
        "id": i, "nur": f"N{i}", "codigo": f"C{i}", "id_tipo": 6, "referencia": "r",
        "cargo_remitente": "c", "institucion_remitente": "i",
        "fecha_creacion": "2026-03-01 10:00:00", "id_oficina": 1,
    }  # fmt: skip


class FakeCursor:
    def __init__(self, conn):
        self.conn, self.rows = conn, []

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        pass

    def execute(self, sql, args=None):
        verificar_sql(sql)  # same barrier as the real cursor
        self.conn.llamadas.append(args)
        if self.conn.falla_en == len(self.conn.llamadas):
            raise RuntimeError("CÓDICE caído")
        if "FROM documentos WHERE id_entidad" in sql:
            _, _, desde_id, _, limite = args
            self.rows = [d for d in self.conn.docs if d["id"] > desde_id][:limite]
        else:
            self.rows = self.conn.tablas[sql.split("FROM ")[1].split()[0]]

    def fetchall(self):
        return self.rows


class FakeConn:
    def __init__(self, docs=(), falla_en=None, tablas=None):
        self.docs, self.falla_en, self.tablas, self.llamadas = list(docs), falla_en, tablas, []

    def cursor(self):
        return FakeCursor(self)


def _fuente():
    return f"t{uuid4().hex[:6]}"


async def _cargar(fuente, conn):
    async with SessionLocal() as s:
        return await cargar_documentos(s, fuente, 1, conn)


def test_sql_passes_guard():
    verificar_sql(SQL_DOCUMENTOS)
    assert leer_documentos(FakeConn([_doc(1)]), 1, 0, date(2026, 1, 1)) == [_doc(1)]


async def test_loads_in_batches_from_watermark():
    f = _fuente()
    conn = FakeConn([_doc(i) for i in range(1, 4006)])
    await _cargar(f, conn)
    async with SessionLocal() as s:
        n = await s.scalar(select(func.count()).where(StagingCodiceDocumento.archivo == f))
        assert n == 4005
        assert await marca(s, f) == 4005
    conn.llamadas.clear()
    await _cargar(f, conn)
    assert [a[2] for a in conn.llamadas] == [4005]  # id > watermark


async def test_failure_mid_load_keeps_saved_batches():
    f = _fuente()
    conn = FakeConn([_doc(i) for i in range(1, 4006)], falla_en=2)
    with pytest.raises(RuntimeError):
        await _cargar(f, conn)
    async with SessionLocal() as s:
        n = await s.scalar(select(func.count()).where(StagingCodiceDocumento.archivo == f))
        assert n == 2000
        assert await marca(s, f) == 2000


async def test_never_stores_person_names():
    f = _fuente()
    await _cargar(f, FakeConn([_doc(1)]))
    async with SessionLocal() as s:
        row = await s.scalar(
            select(StagingCodiceDocumento).where(StagingCodiceDocumento.archivo == f)
        )
    assert not [k for k in row.payload if k.startswith("nombre_")]


def test_hdr_text_strips_html_and_passes_guard():
    conn = FakeConn(tablas={
        "documentos": [
            {"id_tipo": 1, "codigo": "CITE-1", "referencia": "x",
             "contenido": "<p>Pliego de <b>10</b> puntos</p>", "fecha_creacion": "2026-03-01"},
        ],
        "seguimiento": [{"fecha_emision": "2026-03-02", "proveido": "<i>Atender</i>"}],
    })  # fmt: skip
    texto = leer_texto_hdr(conn, "N1")
    assert "Pliego de 10 puntos" in texto and "Atender" in texto
    assert "<" not in texto
    largo = FakeConn(tablas={
        "documentos": [{"id_tipo": 1, "codigo": "C", "referencia": "",
                        "fecha_creacion": "2026-03-01", "contenido": "a" * 30000}],
        "seguimiento": [],
    })  # fmt: skip
    assert len(leer_texto_hdr(largo, "N1")) == 20000


def test_hdr_html_edge_cases():
    conn = FakeConn(tablas={
        "documentos": [{"id_tipo": 1, "codigo": "C", "referencia": "",
                        "fecha_creacion": "2026-03-01", "contenido":
                        "<style>p{}</style><p>Tarifa AT&T</p><script>x()</script>"}],
        "seguimiento": [{"fecha_emision": "2026-03-02", "proveido": "ver &nbsp"}],
    })  # fmt: skip
    texto = leer_texto_hdr(conn, "N1")
    assert "Tarifa AT&T" in texto and "p{}" not in texto and "x()" not in texto
    assert "ver" in texto.split("Proveído")[1]


async def test_documentos_one_source_failing_does_not_block_other(monkeypatch):
    from app.integrations.codice import __main__ as m

    cargadas = []

    async def falso(session, fuente, id_entidad, conn):
        if fuente == "a":
            raise RuntimeError("boom")
        cargadas.append(fuente)

    class C:
        def __enter__(self):
            return self

        def __exit__(self, *e):
            pass

    monkeypatch.setattr(m, "entidades_configuradas", lambda: [("a", 1), ("b", 9)])
    monkeypatch.setattr(m, "connect_codice", lambda f: C())
    monkeypatch.setattr(m, "cargar_documentos", falso)
    with pytest.raises(RuntimeError, match="a"):
        await m.main_documentos()
    assert cargadas == ["b"]


async def _main_documentos_with_v2_host(monkeypatch, host):
    from app.integrations.codice import __main__ as m

    cargadas = []

    async def falso(session, fuente, id_entidad, conn):
        cargadas.append((fuente, id_entidad))

    class C:
        def __enter__(self):
            return self

        def __exit__(self, *e):
            pass

    monkeypatch.setattr(m.settings, "codice_v2_db_host", host)
    monkeypatch.setattr(m, "entidades_configuradas", lambda: [("a", 1)])
    monkeypatch.setattr(m, "connect_codice", lambda f: C())
    monkeypatch.setattr(m, "cargar_documentos", falso)
    await m.main_documentos()
    return cargadas


async def test_main_documentos_loads_v2_when_active(monkeypatch):
    cargadas = await _main_documentos_with_v2_host(monkeypatch, "v2.example")
    assert cargadas == [("a", 1), ("codice_v2", 1)]


async def test_main_documentos_skips_v2_without_host(monkeypatch):
    cargadas = await _main_documentos_with_v2_host(monkeypatch, None)
    assert cargadas == [("a", 1)]
