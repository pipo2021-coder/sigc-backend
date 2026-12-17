from datetime import date
from decimal import Decimal

from sqlalchemy import func, select

from app.agents.normalizer.agent import load_context
from app.core.db import SessionLocal
from app.integrations import prisma as conector
from app.models import Proyecto, StagingPrismaProyecto
from app.models.base import Origen
from app.services.calidad import resumen
from app.services.prisma import ARCHIVO, FLAGS, importar, limpiar, ultima_carga

ESTADOS_COL = [
    "inicio", "preinversion", "licitacion", "ejecucion", "paralizado",
    "recepcion_provisional", "entrega_definitiva", "conclusion", "otros",
]  # fmt: skip


def fila(i: int, **extra) -> dict:
    """Synthetic row shaped like consolidaciones.proyectos_inversion (already JSON-safe)."""
    base = {
        "id": i, "integracion_id": 1, "ejecucion_id": 1, "fecha_captura": "2026-10-27",
        "fecha_actualizacion": "2026-10-27T08:00:00", "hash_origen": None,
        "viceministerio": "VRHR", "entidad_ejecutora": "GAM", "programa": "MI RIEGO",
        "sisin_web": f"SIS{i}", "sector": "AGROPECUARIO", "subsector": "RIEGO",
        "obras_o_proyectos": f"SISTEMA DE RIEGO {i}", "financimiento_fuente_bs": "100.00",
        "inversion_mdprya_bs": "1000.50", "contraparte_bs": "200.00",
        "entidad_financiadora": "FPS", "fecha_inicio_orden_proceder": "2025-01-10",
        "fecha_conclusion": "2026-06-30", "plazo_ejecucion": "540",
        "total_beneficiarios_personas": "350", "departamento": "COCHABAMBA",
        "municipio": "TIRAQUE", "comunidades": "SAN ISIDRO", "avance_fisico_porcentaje": "45.00",
        "avance_financiero_porcentaje": "40.00", "fecha_tentativa_inauguracion": None,
        "detalle_obra_proyecto": "Construcción de canal de riego",
        "hectareas_conexiones_atendidas": "12",
        "empresa_constructora": "ACME SRL", "empresa_supervisora": None,
    }  # fmt: skip
    for e in ESTADOS_COL:
        base[f"estado_{e}"] = None
    base["estado_ejecucion"] = " x "
    base.update(extra)
    return base


async def _geo(s):
    return (await load_context(s)).geo


async def test_estado_from_single_mark():
    async with SessionLocal() as s:
        geo = await _geo(s)
    r = limpiar(fila(1), geo)
    assert tuple(r["flags_calidad"]) == FLAGS
    assert r["estado"] == "ejecucion"
    assert r["flags_calidad"]["sin_estado"] is False
    assert r["flags_calidad"]["varios_estados"] is False
    assert r["nombre"] == "SISTEMA DE RIEGO 1" and r["objeto"] == "Construcción de canal de riego"
    assert r["sisin"] == "SIS1" and r["inversion_total"] == Decimal("1200.50")
    assert r["beneficiarios"] == 350 and r["fecha_inicio"] == date(2025, 1, 10)
    assert r["departamento"] == "Cochabamba" and r["entidad_financiadora"] == "FPS"
    assert r["municipio_ine"] is not None and r["flags_calidad"]["municipio_sin_resolver"] is False


async def test_zero_or_two_marks_leave_estado_null():
    async with SessionLocal() as s:
        geo = await _geo(s)
    cero = limpiar(fila(1, estado_ejecucion=None), geo)
    assert cero["estado"] is None and cero["flags_calidad"]["sin_estado"] is True
    dos = limpiar(fila(1, estado_licitacion="X"), geo)
    assert dos["estado"] is None and dos["flags_calidad"]["varios_estados"] is True


async def test_avance_fraction_and_over_100():
    async with SessionLocal() as s:
        geo = await _geo(s)
    r = limpiar(
        fila(1, avance_fisico_porcentaje="0.78", avance_financiero_porcentaje="166.83"), geo
    )
    assert r["avance_fisico"] == Decimal("78")
    assert r["flags_calidad"]["avance_fisico_fraccion"] is True
    assert r["avance_financiero"] == Decimal("166.83")
    assert r["flags_calidad"]["avance_financiero_mayor_100"] is True
    assert r["flags_calidad"]["avance_fisico_mayor_100"] is False
    # The reader turns numeric into str(Decimal): 1.00 is 1%, only 0 < n < 1 is a fraction.
    uno = limpiar(
        fila(
            1,
            avance_fisico_porcentaje=conector._jsonable(Decimal("1.00")),
            avance_financiero_porcentaje=conector._jsonable(Decimal("0.78")),
        ),
        geo,
    )
    assert uno["avance_fisico"] == Decimal("1")
    assert uno["flags_calidad"]["avance_fisico_fraccion"] is False
    assert uno["avance_financiero"] == Decimal("78")
    assert uno["flags_calidad"]["avance_financiero_fraccion"] is True
    # Garbage that would overflow Numeric(7,2) is dropped, flagged, and never fails the load.
    big = limpiar(fila(1, avance_fisico_porcentaje="123456.00"), geo)
    assert big["avance_fisico"] is None and big["flags_calidad"]["avance_fisico_mayor_100"]


async def test_beneficiarios_rounded():
    async with SessionLocal() as s:
        geo = await _geo(s)
    assert limpiar(fila(1, total_beneficiarios_personas="10.6"), geo)["beneficiarios"] == 11


async def test_inversion_nulls():
    async with SessionLocal() as s:
        geo = await _geo(s)
    assert limpiar(fila(1, contraparte_bs=None), geo)["inversion_total"] == Decimal("1000.50")
    r = limpiar(fila(1, contraparte_bs=None, inversion_mdprya_bs=None), geo)
    assert r["inversion_total"] is None


async def test_date_1900_is_null_with_flag():
    async with SessionLocal() as s:
        geo = await _geo(s)
    r = limpiar(fila(1, fecha_conclusion="1900-01-01"), geo)
    assert r["fecha_conclusion"] is None and r["flags_calidad"]["fecha_conclusion_1900"] is True
    r = limpiar(fila(1, fecha_conclusion="2024-01-01"), geo)
    assert r["flags_calidad"]["conclusion_antes_de_inicio"] is True


async def test_several_municipalities_and_todos():
    async with SessionLocal() as s:
        geo = await _geo(s)
    r = limpiar(fila(1, departamento="TARIJA", municipio="CERCADO; PADCAYA Y URIONDO"), geo)
    assert r["flags_calidad"]["municipios"] == ["060101", "060201", "060401"]
    assert r["municipio_ine"] == "060101"
    t = limpiar(fila(1, departamento="TARIJA", municipio="TODOS"), geo)
    assert t["municipio_ine"] is None and t["flags_calidad"]["alcance_departamental"] is True
    assert t["flags_calidad"]["municipio_sin_resolver"] is False
    c = limpiar(fila(1, departamento="TARIJA", municipio="CERCADO; PADCAYA"), geo)
    assert c["flags_calidad"]["municipios"] == ["060101", "060201"]
    assert c["flags_calidad"]["municipio_sin_resolver"] is False
    p = limpiar(fila(1, departamento="TARIJA", municipio="PADCAYA, ZZZ"), geo)
    assert p["flags_calidad"]["municipios"] == ["060201"] and p["municipio_ine"] == "060201"
    assert p["flags_calidad"]["municipio_sin_resolver"] is True
    solo = limpiar(fila(1, departamento="TARIJA", municipio="CERCADO"), geo)
    assert solo["municipio_ine"] == "060101"
    x = limpiar(fila(1, municipio="ZZZ INEXISTENTE"), geo)
    assert x["municipio_ine"] is None and x["flags_calidad"]["municipio_sin_resolver"] is True


async def test_import_upsert_absent_and_partial_read():
    filas = [fila(i) for i in range(1, 11)]
    async with SessionLocal() as s:
        r = await importar(s, filas)
        assert r["leidos"] == 10 and r["nuevos"] == 10 and r["aviso"] is None
        proyectos = (await s.scalars(select(Proyecto))).all()
        assert len(proyectos) == 10 and all(p.origen == Origen.prisma for p in proyectos)
        staged = await s.scalar(
            select(func.count()).where(StagingPrismaProyecto.archivo == ARCHIVO)
        )
        assert staged == 10

        r = await importar(s, filas)
        assert (r["nuevos"], r["actualizados"], r["sin_cambios"], r["ausentes"]) == (0, 0, 10, 0)

        # Load metadata changes every day in PRISMA; it is not an edit of the project.
        meta = {"fecha_captura": "2026-10-28", "ejecucion_id": 2, "integracion_id": 3}
        meta |= {"fecha_actualizacion": "2026-10-28T08:00:00", "hash_origen": "abc"}
        r = await importar(s, [{**f, **meta} for f in filas])
        assert r["sin_cambios"] == 10 and r["actualizados"] == 0

        filas[0] = fila(1, avance_fisico_porcentaje="50.00")
        r = await importar(s, filas)
        assert r["actualizados"] == 1 and r["sin_cambios"] == 9
        p1 = await s.scalar(select(Proyecto).where(Proyecto.prisma_id == 1))
        await s.refresh(p1)
        assert p1.avance_fisico == Decimal("50.00")

        r = await importar(s, filas[1:])
        assert r["ausentes"] == 1
        await s.refresh(p1)
        assert p1.flags_calidad["ausente_en_prisma"] is True

        q = await resumen(s)
        # B5-54: the one PRISMA no longer has is counted apart, like Proyectos does
        assert q["prisma"]["total"] == 9
        assert q["prisma"]["ausentes"] == 1
        assert q["prisma"]["ultima_carga"] is not None

        r = await importar(s, filas)  # the project reappears with the same hash
        assert r["actualizados"] == 1 and r["sin_cambios"] == 9
        await s.refresh(p1)
        assert p1.flags_calidad["ausente_en_prisma"] is False

        r = await importar(s, filas[:5])  # 50% read: suspicious, nothing marked
        assert r["ausentes"] == 0
        assert r["aviso"] == "Carga incompleta: 5 de 10; no se marcó ningún ausente."
        absent = await s.scalar(
            select(func.count()).where(Proyecto.flags_calidad["ausente_en_prisma"].as_boolean())
        )
        assert absent == 0
        await s.rollback()


async def test_partial_read_is_recorded_and_can_be_accepted():
    filas = [fila(i) for i in range(1, 11)]
    async with SessionLocal() as s:
        r = await importar(s, filas)
        assert (r["vigentes"], r["faltan"], r["incompleta"]) == (0, 0, False)
        assert (await ultima_carga(s))["incompleta"] is False

        r = await importar(s, filas[:5])  # half of them: suspicious, nothing marked
        assert (r["vigentes"], r["faltan"], r["incompleta"], r["ausentes"]) == (10, 5, True, 0)
        ultima = await ultima_carga(s)
        assert ultima["incompleta"] is True and ultima["aviso"] == r["aviso"]
        assert (ultima["leidos"], ultima["vigentes"], ultima["faltan"]) == (5, 10, 5)
        assert ultima["fecha"] is not None

        # Accepted on 5 rows, but this read brings 2: still not to be trusted.
        r = await importar(s, filas[:2], aceptar_desde=5)
        assert r["incompleta"] is True and r["ausentes"] == 0

        r = await importar(s, [], aceptar_desde=0)  # an empty read is never a purge
        assert r["incompleta"] is True and r["ausentes"] == 0

        r = await importar(s, filas[:5], aceptar_desde=5)
        assert (r["incompleta"], r["ausentes"], r["aviso"]) == (False, 5, None)
        assert r["aceptar_desde"] == 5  # the load row itself says it was an accepted one
        ausentes = set(
            await s.scalars(
                select(Proyecto.prisma_id).where(
                    Proyecto.flags_calidad["ausente_en_prisma"].as_boolean()
                )
            )
        )
        assert ausentes == {6, 7, 8, 9, 10}
        assert (await ultima_carga(s))["incompleta"] is False
        await s.rollback()


async def test_empty_read_without_previous_load():
    async with SessionLocal() as s:
        r = await importar(s, [])
        assert r == {
            "leidos": 0, "nuevos": 0, "actualizados": 0, "sin_cambios": 0, "ausentes": 0,
            "aviso": None, "vigentes": 0, "faltan": 0, "incompleta": False,
            "aceptar_desde": None,
        }  # fmt: skip
        await s.rollback()


class _Conn:
    def __init__(self):
        self.sql = []
        self.closed = False

    async def fetch(self, sql, **kw):
        self.sql.append(sql)
        self.timeout = kw.get("timeout")
        return [{"id": 1, "fecha_conclusion": date(2026, 1, 2), "contraparte_bs": Decimal("1.5")}]

    async def close(self):
        self.closed = True


async def test_reader_is_read_only(monkeypatch):
    conn = _Conn()
    kwargs = {}

    async def connect(**kw):
        kwargs.update(kw)
        return conn

    monkeypatch.setattr(conector.asyncpg, "connect", connect)
    filas = await conector.leer_proyectos()
    assert conn.sql == [conector.SQL_PROYECTOS] and conn.closed
    assert kwargs["timeout"] == 15 and conn.timeout == 300
    assert kwargs["server_settings"] == {"default_transaction_read_only": "on"}
    assert filas == [{"id": 1, "fecha_conclusion": "2026-01-02", "contraparte_bs": "1.5"}]


async def test_beneficiarios_out_of_range_is_null_with_flag():
    async with SessionLocal() as s:
        geo = await _geo(s)
    for valor in ("2147483648", "-5"):
        r = limpiar(fila(1, total_beneficiarios_personas=valor), geo)
        assert r["beneficiarios"] is None and r["flags_calidad"]["beneficiarios_invalido"] is True
    r = limpiar(fila(1, total_beneficiarios_personas="2147483647"), geo)
    assert r["beneficiarios"] == 2147483647
    assert r["flags_calidad"]["beneficiarios_invalido"] is False


async def test_forced_reload_recomputes_unchanged_rows(monkeypatch):
    from app.services import prisma as servicio

    filas = [fila(i) for i in range(9_700_000, 9_700_003)]
    async with SessionLocal() as s:
        await importar(s, filas)
        original = servicio.limpiar
        monkeypatch.setattr(
            servicio, "limpiar", lambda f, geo: {**original(f, geo), "programa": "NUEVA REGLA"}
        )
        r = await importar(s, filas)
        assert r["sin_cambios"] == 3
        r = await importar(s, filas, forzar=True)
        assert r["actualizados"] == 3 and r["sin_cambios"] == 0
        programas = set(
            await s.scalars(select(Proyecto.programa).where(Proyecto.prisma_id >= 9_700_000))
        )
        assert programas == {"NUEVA REGLA"}
        await s.rollback()


def test_reader_names_its_columns():
    sql = conector.SQL_PROYECTOS
    assert "*" not in sql and len(conector.COLUMNAS) == 40
    assert all(c in sql for c in conector.COLUMNAS)
    assert set(fila(1)) == set(conector.COLUMNAS)
