import pytest

from app.integrations.codice import (
    FUENTE_V2,
    RESTRINGIDAS_V2,
    TABLAS_V2,
    fuente_de_codigo,
    normalizar_codigo_hr,
    verificar_sql,
)

V2_PERMITIDAS = [
    "SELECT h.codigo_hr AS nur, d.asunto AS referencia FROM documento_recepcion_externa d JOIN hoja_ruta h ON h.id_hr = d.hoja_ruta_id WHERE d.eliminado = false AND d.id_doc_externa > %s ORDER BY d.id_doc_externa LIMIT %s",  # noqa: E501
    "SELECT u.nombres, c.nombre_cargo AS cargo FROM cargo c JOIN usuario u ON u.id_usuario = c.usuario_id WHERE c.oficina_id = %s",  # noqa: E501
]  # fmt: skip
V2_RECHAZADAS = [
    "SELECT nur FROM nurs WHERE nur = %s",  # v1 table does not exist in v2
    "SELECT password_hash FROM usuario",  # restricted column
    "SELECT * FROM usuario",
    "SELECT codigo_hr FROM hoja_ruta WHERE estado = 'CREADO'",  # text literal
    "SELECT fecha_creacion::date FROM hoja_ruta",  # cast
    "SELECT u.telefono FROM cargo c JOIN usuario u ON u.id_usuario = c.usuario_id",
]


@pytest.mark.parametrize("sql", V2_PERMITIDAS)
def test_guard_v2_allows(sql):
    verificar_sql(sql, TABLAS_V2, RESTRINGIDAS_V2)


@pytest.mark.parametrize("sql", V2_RECHAZADAS)
def test_guard_v2_rejects(sql):
    with pytest.raises(ValueError, match="Consulta no permitida en CÓDICE"):
        verificar_sql(sql, TABLAS_V2, RESTRINGIDAS_V2)


def test_v1_guard_still_rejects_v2_tables():
    with pytest.raises(ValueError):
        verificar_sql("SELECT codigo_hr FROM hoja_ruta WHERE id_hr = %s")


@pytest.mark.parametrize(
    "codigo, fuente",
    [
        ("E-MDPMAyA/261109-0001", FUENTE_V2),
        (" e-mdpmaya/261109-0001 ", FUENTE_V2),
        ("MDPMAyA/261109-0001", FUENTE_V2),
        ("E–MDPMAyA/261109-0001", "codice2"),  # en dash
        ("12345/2026", "codice2"),
        (None, "codice2"),
        ("", "codice2"),
    ],
)
def test_fuente_de_codigo(codigo, fuente):
    assert fuente_de_codigo(codigo) == fuente


def test_normalizar_codigo_hr():
    assert normalizar_codigo_hr(" e-mdpmaya/261109-0001 ") == "E-MDPMAyA/261109-0001"
    assert normalizar_codigo_hr("MDPMAYA/261109-0001") == "MDPMAyA/261109-0001"
    assert normalizar_codigo_hr(" 123/2026 ") == "123/2026"


def test_v2_inactive_without_host(monkeypatch):
    from app.core.config import settings
    from app.integrations.codice import connect_codice, fuentes_activas

    monkeypatch.setattr(settings, "codice_v2_db_host", None)
    assert FUENTE_V2 not in fuentes_activas()
    with pytest.raises(ValueError):
        connect_codice(FUENTE_V2)


def test_v2_active_with_host(monkeypatch):
    from app.core.config import settings
    from app.integrations.codice import fuentes_activas

    monkeypatch.setattr(settings, "codice_v2_db_host", "db")
    assert fuentes_activas()[-1] == FUENTE_V2


def test_v2_cursor_blocks_writes_and_executemany():
    from app.integrations.codice import CursorV2

    cur = CursorV2.__new__(CursorV2)  # guard runs before touching the connection
    with pytest.raises(ValueError, match="Consulta no permitida"):
        cur.execute("DELETE FROM hoja_ruta")
    with pytest.raises(ValueError, match="executemany"):
        cur.executemany("SELECT 1", [])


def test_v2_cursor_guards_stream_and_copy(monkeypatch):
    import psycopg

    from app.integrations.codice import CursorV2

    llamadas = []
    monkeypatch.setattr(psycopg.Cursor, "stream", lambda *a, **k: llamadas.append("stream"))
    monkeypatch.setattr(psycopg.Cursor, "copy", lambda *a, **k: llamadas.append("copy"))
    cur = CursorV2.__new__(CursorV2)
    with pytest.raises(ValueError, match="Consulta no permitida"):
        cur.stream("DELETE FROM hoja_ruta")
    with pytest.raises(ValueError, match="copy"):
        cur.copy("COPY (SELECT 1) TO STDOUT")
    assert llamadas == []


def test_date_loader_strings():
    from app.integrations.codice import _TextoFecha

    loader = _TextoFecha(0)
    assert loader.load(b"2026-11-09 10:23:45.123456+00") == "2026-11-09 10:23:45"
    assert loader.load(b"2026-11-09") == "2026-11-09"
    assert loader.load(b"infinity") == "infinity"


def test_connect_v2_options(monkeypatch):
    import psycopg

    from app.integrations.codice import connect_codice_v2

    visto = {}

    class Falsa:
        adapters = type("A", (), {"register_loader": lambda *a: None})()

    monkeypatch.setattr(psycopg, "connect", lambda **kw: visto.update(kw) or Falsa())
    connect_codice_v2(search_path="abc_1")
    opts = visto["options"]
    assert "search_path=abc_1" in opts
    assert "timezone=America/La_Paz" in opts
    assert "default_transaction_read_only=on" in opts
    with pytest.raises(ValueError):
        connect_codice_v2(search_path="x; DROP")


def test_fuente_de_codigo_ascii_digits_only():
    assert fuente_de_codigo("E-MDPMAyA/٢٦١١٠٩-٠٠٠١") == "codice2"


# --- v2 readers against a real throwaway schema (tests/fixtures/codice_v2_schema.sql) ---

from datetime import date  # noqa: E402

from app.integrations.codice.recorrido import (  # noqa: E402
    areas_atendidas,
    es_aceptacion,
    es_complementar,
    es_devolucion,
)
from app.integrations.codice.v2 import (  # noqa: E402
    existe_nur,
    leer_adjuntos,
    leer_destinos,
    leer_documentos,
    leer_funcionarios,
    leer_internos,
    leer_oficinas,
    leer_recorrido,
    leer_siglas,
    leer_texto_hdr,
    proxima_interna,
)

SEMILLA = """
INSERT INTO institucion VALUES (1, 'MINISTERIO DE DESARROLLO PRODUCTIVO', 'MDPMAyA');
INSERT INTO oficina (id_oficina, nombre_oficina, sigla, codigo_oficina, institucion_id, oficina_id)
VALUES (1, 'DESPACHO', 'DESPACHO', 'D', 1, NULL), (19, 'AREA DE SISTEMAS', 'ADS', 'ADS', 1, 18),
       (18, 'UNIDAD DE TI', 'UTI', 'UTI', 1, 6), (6, 'DIRECCION GENERAL', 'DGP', 'DGP', 1, 1),
       (231, 'UNIDAD DE CONFLICTOS', 'UCAC', 'UCAC', 1, 1);
INSERT INTO usuario (id_usuario, nombres, primer_apellido, segundo_apellido, correo, telefono,
                     password_hash)
VALUES (59, 'XAVIER EDWYN', 'ARUQUIPA', 'NUÑEZ', 'x@y', '70000000', 'secreto');
INSERT INTO cargo (id_cargo, nombre_cargo, usuario_id, oficina_id)
VALUES (67, 'PROFESIONAL EN BASE DE DATOS', 59, 19), (66, 'TECNICO', NULL, 19),
       (231, 'JEFE UCAC', NULL, 231), (500, 'VENTANILLA', NULL, 1);
INSERT INTO hoja_ruta (id_hr, gestion, codigo_hr, procedencia, remitente_externo, asunto,
                       cite_principal, fecha_creacion)
VALUES (4, 2026, 'E-MDPMAyA/260820-0001', 'EXTERNA', 'BNNB', 'Pliego de la comunidad X',
        'CITE-1', '2026-11-10 08:59:00'),
       (1, 2026, 'MDPMAyA/260820-0001', 'INTERNA', NULL, 'Interna', NULL, '2026-11-10 08:00:00');
INSERT INTO documento_recepcion_externa (id_doc_externa, remitente_institucion_origen,
    remitente_persona_origen, remitente_cargo_origen, asunto, cite_remitente, nota_ventanilla,
    hoja_ruta_id, cargo_ventanilla_id, institucion_id, fecha_creacion, eliminado, ruta_archivo)
VALUES (1, 'BNNB', 'FGFGF', 'DIRIGENTE', 'Pliego de la comunidad X', 'CITE-1', 'nota',
        4, 500, 1, '2026-11-10 09:00:00.123456', false, 'ventanilla_unica/1/a.pdf'),
       (2, 'BORRADO', 'X', NULL, 'eliminado', NULL, NULL, 4, 500, 1, '2026-11-10 09:00:00',
        true, NULL),
       (3, 'SIN HR', 'Y', NULL, 'sin hr', NULL, NULL, NULL, 500, 1, '2026-11-10 09:00:00',
        false, NULL);
INSERT INTO hoja_ruta_movimiento (id_movimiento_hr, hoja_ruta_id, gestion_hr, cargo_origen_id,
    nombre_unidad_origen_snap, cargo_destino_id, nombre_unidad_destino_snap, nota, instruccion,
    estado, fecha_accion, motivo_devolucion)
VALUES (10, 4, 2026, 500, 'DESPACHO', 231, 'UCAC', 'ijn', 'Elaborar informe', 'DERIVADO',
        '2026-11-10 10:00:00', NULL),
       (11, 4, 2026, 231, 'UCAC', 500, 'DESPACHO', NULL, NULL, 'RECEPCIONADO',
        '2026-11-10 11:00:00', 'no corresponde, competencia de otra unidad'),
       (12, 4, 2026, 500, 'DESPACHO', 67, 'ADS', NULL, NULL, 'RECEPCIONADO',
        '2026-11-10 12:00:00', NULL),
       (13, 4, 2026, 67, 'ADS', 66, 'ADS', NULL, NULL, 'EN_ESPERA', '2026-11-10 13:00:00', NULL),
       (14, 4, 2026, 67, 'ADS', 66, 'ADS', NULL, NULL, 'ANULADO', '2026-11-10 14:00:00', NULL);
INSERT INTO documento_elaborado (id_documento, codigo_documento, referencia, ruta_documento_pdf,
    cargo_creador_id, tipo_documento, eliminado, fecha_creacion)
VALUES (20, 'NI-ADS-1/2026', 'respuesta', '1/19/NOTA_INTERNA/2026/x.pdf', 67, 4, false,
        '2026-11-10 12:30:00'),
       (21, 'NI-ADS-2/2026', 'respuesta borrador', NULL, 67, 4, false, '2026-11-10 13:30:00'),
       (22, 'NI-ADS-3/2026', 'respuesta eliminada', NULL, 67, 4, true, '2026-11-10 12:40:00');
INSERT INTO hoja_ruta_movimiento_documento (id_movimiento_hr, gestion_hr, id_documento)
VALUES (12, 2026, 20), (10, 2026, 20), (13, 2026, 21), (12, 2026, 22);
"""


def _sembrar(raw):
    raw.execute(SEMILLA)


@pytest.fixture
def codice_v2_db(codice_v2_db, codice_v2_crudo):
    _sembrar(codice_v2_crudo)
    return codice_v2_db


def test_leer_documentos_shape(codice_v2_db):  # id 1 only (2 deleted, 3 without HR)
    filas = leer_documentos(codice_v2_db, 0, date(2026, 11, 9), 100)
    assert [f["id"] for f in filas] == [1]
    f = filas[0]
    assert f["nur"] == "E-MDPMAyA/260820-0001" and f["id_tipo"] == 6
    assert f["referencia"] == "Pliego de la comunidad X" and f["institucion_remitente"] == "BNNB"
    assert f["persona_remitente"] == "FGFGF" and f["id_oficina"] == 1
    assert f["fecha_creacion"] == "2026-11-10 09:00:00"  # string, no microseconds
    assert leer_documentos(codice_v2_db, 0, date(2026, 11, 11), 100) == []  # date cut
    assert leer_documentos(codice_v2_db, 4, date(2026, 11, 9), 100) == []  # watermark: sheet id


def test_texto_hdr_includes_route_and_docs(codice_v2_db):
    t = leer_texto_hdr(codice_v2_db, "E-MDPMAyA/260820-0001")
    assert "Pliego de la comunidad X" in t and "Elaborar informe" in t
    assert "Devolución" in t and "no corresponde" in t
    assert "respuesta" in t and t.count("respuesta") == 1  # doc 20 once, 21 and 22 not
    assert "ijn" in t


def test_recorrido_translates_cargos_to_offices(codice_v2_db):
    pasos = leer_recorrido(codice_v2_db, "E-MDPMAyA/260820-0001")
    assert [p.id for p in pasos] == [10, 11, 12]  # 13 waiting and 14 annulled left out
    assert (pasos[0].de_oficina, pasos[0].a_oficina) == (1, 231)
    assert es_devolucion(pasos[1]) and not es_devolucion(pasos[0])
    assert not es_complementar(pasos[1])  # "competencia" wins
    assert not es_aceptacion(pasos[2])
    assert areas_atendidas(pasos) == {19}  # 231 returned it; 500/1 is not a current destination
    assert isinstance(pasos[0].fecha, str)


def test_internos_distinct_and_no_drafts(codice_v2_db):
    docs = leer_internos(codice_v2_db, ["E-MDPMAyA/260820-0001"])
    assert [d["id"] for d in docs] == [20]
    assert docs[0]["id_oficina"] == 19 and docs[0]["id_tipo"] == 4 and docs[0]["codigo"]
    assert "ruta_documento_pdf" not in docs[0]


def test_adjuntos_external_and_internal(codice_v2_db):
    assert leer_adjuntos(codice_v2_db, 1) == [{"clave": "ventanilla_unica/1/a.pdf"}]
    assert leer_adjuntos(codice_v2_db, 20, interno=True) == [
        {"clave": "1/19/NOTA_INTERNA/2026/x.pdf"}
    ]
    assert leer_adjuntos(codice_v2_db, 999) == []


def test_destinos_latest_first_without_returns(codice_v2_db):
    assert leer_destinos(codice_v2_db, "E-MDPMAyA/260820-0001") == [19, 231]


def test_existe_nur_v2(codice_v2_db):
    assert existe_nur(codice_v2_db, "E-MDPMAyA/260820-0001")
    assert existe_nur(codice_v2_db, " e-mdpmaya/260820-0001 ")  # normalized before querying
    assert not existe_nur(codice_v2_db, "E-MDPMAyA/999999-0001")


def test_oficinas_and_siglas(codice_v2_db):
    ent, ofis = leer_oficinas(codice_v2_db)
    assert ent["id"] == 1 and {o["id"] for o in ofis} == {1, 6, 18, 19, 231}
    assert next(o for o in ofis if o["id"] == 1)["padre"] == 0
    assert leer_siglas(codice_v2_db, [19]) == {19: "ADS"}


def test_funcionarios_never_select_secrets(codice_v2_db):
    assert leer_funcionarios(codice_v2_db, 19) == [
        {
            "nombre": "XAVIER EDWYN ARUQUIPA NUÑEZ",
            "cargo": "PROFESIONAL EN BASE DE DATOS",
            "email": "x@y",
        }
    ]


def test_proxima_interna(codice_v2_db):
    assert proxima_interna(codice_v2_db, ["E-MDPMAyA/260820-0001"], date(2026, 1, 1)) is not None


def test_v1_functions_dispatch_to_v2(codice_v2_db):
    from app.integrations.codice import documentos, recorrido, respuestas
    from app.services.codice_unidades import leer_oficinas as leer_oficinas_v1

    nur = "E-MDPMAyA/260820-0001"
    assert [
        f["id"] for f in documentos.leer_documentos(codice_v2_db, 99, 0, date(2026, 11, 9))
    ] == [1]
    assert documentos.leer_destinos(codice_v2_db, nur) == [19, 231]
    assert documentos.existe_nur(codice_v2_db, nur)
    assert documentos.leer_adjuntos(codice_v2_db, 20, interno=True)
    assert "Elaborar informe" in documentos.leer_texto_hdr(codice_v2_db, nur)
    assert [p.id for p in recorrido.leer(codice_v2_db, nur)] == [10, 11, 12]
    assert list(recorrido.leer_varios(codice_v2_db, [nur])) == [nur]
    assert recorrido.leer_siglas(codice_v2_db, [19]) == {19: "ADS"}
    assert [d["id"] for d in respuestas.leer_internos(codice_v2_db, [nur])] == [20]
    assert respuestas.proxima_interna(codice_v2_db, [nur], date(2026, 1, 1))
    assert leer_oficinas_v1(codice_v2_db, 99)[0]["id"] == 1


def test_v1_ingreso_setting_does_not_apply_to_v2_steps(codice_v2_db, monkeypatch):
    from app.core.config import settings
    from app.integrations.codice.recorrido import Paso

    monkeypatch.setattr(settings, "codice_oficinas_ingreso", "19")
    pasos = leer_recorrido(codice_v2_db, "E-MDPMAyA/260820-0001")
    assert areas_atendidas(pasos) == {19}  # 19 is a v1 mesa de entrada id, not a v2 one
    assert areas_atendidas([Paso(1, 1, 19, 1, 1, "2026-11-10", "")]) == set()


async def test_v2_watermark_is_the_route_sheet_id(codice_v2_db, codice_v2_crudo):
    """Ventanilla registers a document first; Jefatura gives it a route sheet later."""
    from sqlalchemy import delete, select

    from app.core.db import SessionLocal
    from app.integrations.codice.documentos import cargar_documentos
    from app.models import StagingCodiceDocumento as S

    fuente = "codice_v2_marca_test"  # own archivo: never touches real staging rows
    codice_v2_crudo.execute(
        "INSERT INTO hoja_ruta (id_hr, gestion, codigo_hr, fecha_creacion) VALUES "
        "(20, 2026, 'E-MDPMAyA/261110-0001', '2026-11-10 09:00'), "
        "(21, 2026, 'E-MDPMAyA/261110-0002', '2026-11-10 10:00');"
        "INSERT INTO documento_recepcion_externa (id_doc_externa, asunto, hoja_ruta_id, "
        "institucion_id, fecha_creacion) VALUES (5, 'antes', NULL, 1, '2026-11-10 08:00'), "
        "(6, 'despues', 20, 1, '2026-11-10 08:30');"
    )
    async with SessionLocal() as s:
        try:
            await cargar_documentos(s, fuente, 1, codice_v2_db)
            ids = set(await s.scalars(select(S.id_fuente).where(S.archivo == fuente)))
            assert ids == {"1", "6"}  # doc 5 has no sheet yet
            codice_v2_crudo.execute(
                "UPDATE documento_recepcion_externa SET hoja_ruta_id = 21 WHERE id_doc_externa = 5"
            )
            r = await cargar_documentos(s, fuente, 1, codice_v2_db)
            assert (r["leidos"], r["nuevos"]) == (1, 1)
            fila = await s.scalar(select(S).where(S.archivo == fuente, S.id_fuente == "5"))
            assert fila.payload["nur"] == "E-MDPMAyA/261110-0002" and fila.payload["hr_id"] == 21
        finally:
            await s.execute(delete(S).where(S.archivo == fuente))
            await s.commit()


def test_tests_never_see_the_real_v2_host_or_minio_key():
    from app.core.config import settings

    assert settings.codice_v2_db_host is None and settings.minio_access_key is None
