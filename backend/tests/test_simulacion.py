import asyncio
import hashlib
import json
import uuid
from datetime import date, timedelta

import pytest
from sqlalchemy import delete, select

from app.agents import llm
from app.agents.detector.agent import PROMPT_VERSION
from app.agents.detector.agent import run as detect
from app.core import dates
from app.core.config import settings
from app.core.db import SessionLocal, engine
from app.integrations.codice import recorrido, verificar_sql
from app.integrations.codice.documentos import leer_destinos, leer_texto_hdr
from app.integrations.codice.respuestas import leer_internos, proxima_interna
from app.models import Configuracion, Propuesta, StagingCodiceDocumento
from scripts import simulacion

D1, D2 = date(2026, 8, 4), date(2026, 8, 5)


@pytest.fixture
def reloj(tmp_path, monkeypatch):
    archivo = tmp_path / "fecha"
    monkeypatch.setattr(settings, "sigc_reloj_archivo", str(archivo))
    return archivo


@pytest.fixture(autouse=True)
async def limpio():
    async def borrar():
        async with SessionLocal() as s:
            await s.execute(delete(Propuesta).where(Propuesta.agente == "detector"))
            await s.execute(delete(StagingCodiceDocumento))
            await s.execute(
                delete(Configuracion).where(
                    Configuracion.clave.in_(
                        (simulacion.CLAVE_DOCUMENTOS, simulacion.CLAVE_BITACORA)
                    )
                )
            )
            await s.commit()

    await borrar()
    yield
    await borrar()


class _Cursor:
    def __init__(self, log):
        self.log = log

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        pass

    def execute(self, sql, args=None):
        verificar_sql(sql)  # the CÓDICE guard must still accept the query
        self.log.append((sql, args))

    def fetchall(self):
        return []

    def fetchone(self):
        return {"fecha": None}


class _Conn:
    def __init__(self):
        self.log = []

    def cursor(self):
        return _Cursor(self.log)


def _lecturas():
    conn = _Conn()
    recorrido.leer(conn, "N1")
    leer_destinos(conn, "N1", 20)
    leer_internos(conn, ["N1", "N2"])
    leer_texto_hdr(conn, "N1")
    return conn.log


def test_reloj_simulado(reloj, monkeypatch):
    assert dates.reloj_simulado() is False
    reloj.write_text("2026-08-04")
    assert dates.reloj_simulado() is True
    monkeypatch.setattr(settings, "sigc_reloj_archivo", None)
    assert dates.reloj_simulado() is False


def test_codice_reads_unchanged_with_real_clock(monkeypatch):
    monkeypatch.setattr(settings, "sigc_reloj_archivo", None)
    log = _lecturas()
    assert log[0] == (recorrido.SQL_RECORRIDO, ("N1",))
    assert all(" < %s" not in sql for sql, _ in log)
    assert log[1][1] == ("N1", 20)


def test_codice_reads_cut_at_end_of_simulated_day(reloj):
    reloj.write_text("2026-08-04")
    log = _lecturas()
    assert len(log) == 5
    for (sql, args), columna in zip(
        log,
        ("fecha_emision", "fecha_emision", "fecha_creacion", "fecha_creacion", "fecha_emision"),
        strict=True,
    ):
        assert f"AND {columna} < %s ORDER BY" in sql
        assert "2026-08-05" in args
    assert log[0][1] == ("N1", "2026-08-05")
    assert log[1][1] == ("N1", "2026-08-05", 20)  # the cut sits before LIMIT's parameter
    assert log[2][1] == ("N1", "N2", 6, "2026-08-05")


def test_lookahead_lifts_the_cut_and_reads_only_dates(reloj):
    reloj.write_text("2026-08-04")
    conn = _Conn()
    assert proxima_interna(conn, ["N1"], D2) is None
    ((sql, args),) = conn.log
    assert sql.startswith("SELECT MIN(fecha_creacion) AS fecha FROM documentos")
    assert args == ("N1", 6, "2026-08-05")


def _doc(id_, nur, fecha, referencia="Pliego petitorio de regantes", evaluacion=None):
    payload = {
        "id": id_, "nur": nur, "codigo": f"CITE-{id_}", "referencia": referencia,
        "institucion_remitente": "Central de regantes", "cargo_remitente": "Secretario",
        "fecha_creacion": f"{fecha} 10:00:00", "id_tipo": 6, "id_oficina": 1,
    }  # fmt: skip
    return StagingCodiceDocumento(
        archivo="codice2", id_fuente=str(id_), payload=payload, evaluacion=evaluacion,
        hash_registro=hashlib.sha256(str(payload).encode()).hexdigest(),
    )  # fmt: skip


async def test_preparar_validates_the_15():
    async with SessionLocal() as s:
        for i, (nur, fecha) in enumerate(simulacion.PLIEGOS):
            s.add(_doc(i + 1, nur, fecha))
        await s.commit()
        docs = await simulacion.preparar(s)
        await s.commit()
        assert len(docs) == 15
        guardado = json.loads(await s.scalar(select(Configuracion.valor).where(
            Configuracion.clave == simulacion.CLAVE_DOCUMENTOS
        )))  # fmt: skip
    assert guardado[0] == {
        "archivo": "codice2",
        "nur": "E-MDPRyA/2026-18681",
        "fecha": "2026-08-04",
    }
    assert len({d["nur"] for d in guardado}) == 15


async def test_preparar_fails_on_missing_or_wrong_date():
    async with SessionLocal() as s:
        for i, (nur, fecha) in enumerate(simulacion.PLIEGOS[1:]):
            fecha = "2026-08-20" if i == 0 else fecha
            s.add(_doc(i + 1, nur, fecha))
        await s.commit()
        with pytest.raises(ValueError) as e:
            await simulacion.preparar(s)
    assert "E-MDPRyA/2026-18681" in str(e.value) and "no está" in str(e.value)
    assert "E-MDPRyA/2026-19324" in str(e.value) and "2026-08-20" in str(e.value)


async def test_detector_on_ids_runs_only_those_rows_even_if_evaluated():
    leidos = []

    async def completar(sistema, texto, esquema, *, contexto=None):
        leidos.append(texto)
        return llm.Resultado(None, 2, 10, "no validó")

    ya = {"version": PROMPT_VERSION, "tipo": "pliego"}
    async with SessionLocal() as s:
        a, b = _doc(1, "N1", D1, evaluacion=ya), _doc(2, "N2", D1)
        s.add_all([a, b])
        await s.commit()
        r = await detect(s, completar, lambda f, n: "", ids=[a.id])
        await s.refresh(b)
    assert r["evaluados"] == 1 and len(leidos) == 1
    assert "Central de regantes" in leidos[0]
    assert b.evaluacion is None  # the other row of the day was not touched


def _registro(llamadas, falla=None):
    def ejecutar(nombre, *args):
        llamadas.append((dates.hoy_la_paz(), nombre, *args))
        if falla == (dates.hoy_la_paz(), nombre):
            raise RuntimeError("caído")
        return {"ok": 0, "error": 0} if nombre == "sync_simat.enviar" else None

    return ejecutar


async def _dos_dias(monkeypatch, reloj):
    reloj.write_text((D1 - timedelta(days=3)).isoformat())
    monkeypatch.setattr(simulacion, "es_destino_local", lambda: True)
    monkeypatch.setattr(simulacion, "_proxima_interna", lambda *a: None)
    async with SessionLocal() as s:
        a, b = _doc(1, "N1", D1), _doc(2, "N2", D2)
        s.add_all([a, b, _doc(3, "N2", D2 + timedelta(days=9))])
        await s.commit()
        await simulacion._escribir(s, simulacion.CLAVE_DOCUMENTOS, [
            {"archivo": "codice2", "nur": "N1", "fecha": D1.isoformat()},
            {"archivo": "codice2", "nur": "N2", "fecha": D2.isoformat()},
        ])  # fmt: skip
        await s.commit()
    return a.id, b.id


async def _en_hilo(fn, *args):
    """avanzar runs its own event loops: no pooled connection may cross loops."""
    await engine.dispose()
    try:
        return await asyncio.to_thread(fn, *args)
    finally:
        await engine.dispose()


async def _bitacora():
    async with SessionLocal() as s:
        return await simulacion._leer(s, simulacion.CLAVE_BITACORA, [])


def _orden(dia, ids):
    return (
        [(dia, n) for n in simulacion.MANANA]
        + [(dia, "detector.llegadas", ids), (dia, "detector.enriquecer")]
        + [(dia, "detector.rebuscar")]
        + [(dia, n) for n in simulacion.CICLO]
    )


async def test_avanzar_runs_jobs_in_order_day_by_day(monkeypatch, reloj):
    a, b = await _dos_dias(monkeypatch, reloj)
    llamadas = []
    dias = await _en_hilo(simulacion.avanzar, D2, _registro(llamadas))
    assert [d["fecha"] for d in dias] == [D1.isoformat(), D2.isoformat()]
    assert llamadas == _orden(D1, [a]) + _orden(D2, [b])
    assert reloj.read_text().strip() == D2.isoformat()
    assert [d["fecha"] for d in await _bitacora()] == ["2026-08-04", "2026-08-05"]
    assert dias[1]["pliegos"][0]["nur"] == "N2" and dias[1]["simat"] == {"ok": 0, "error": 0}
    # again up to the same day: already done, nothing runs
    assert await _en_hilo(simulacion.avanzar, D2, _registro(llamadas)) == []


async def test_avanzar_lifts_the_reminder_hour_gate(monkeypatch, reloj):
    """The gate reads the real time of day, so a morning run would skip every simulated reminder."""
    from app.core.config import settings

    await _dos_dias(monkeypatch, reloj)
    monkeypatch.setattr(settings, "escalamiento_recordatorio_hora", 9)
    vistas = []

    def ejecutar(nombre, *args):
        vistas.append(settings.escalamiento_recordatorio_hora)

    await _en_hilo(simulacion.avanzar, D1, ejecutar)
    assert vistas and set(vistas) == {0}


async def test_simulation_runs_rebuscar_daily(monkeypatch, reloj):
    await _dos_dias(monkeypatch, reloj)
    llamadas = []
    await _en_hilo(simulacion.avanzar, D2, _registro(llamadas))
    nombres = [n for _, n, *_ in llamadas]
    assert nombres.count("detector.rebuscar") == 2  # once per simulated day
    for dia in (D1, D2):
        del_dia = [n for d, n, *_ in llamadas if d == dia]
        i = del_dia.index("detector.enriquecer")
        assert del_dia[i + 1] == "detector.rebuscar"  # right after the enrichment


async def test_avanzar_stops_on_failing_job(monkeypatch, reloj):
    a, _ = await _dos_dias(monkeypatch, reloj)
    llamadas = []
    with pytest.raises(simulacion.FalloSimulacion, match="classifier.casos") as e:
        await _en_hilo(simulacion.avanzar, D2, _registro(llamadas, (D2, "classifier.casos")))
    assert e.value.dia == D2
    assert llamadas[-1] == (D2, "classifier.casos")
    assert llamadas[: len(_orden(D1, [a]))] == _orden(D1, [a])
    assert reloj.read_text().strip() == D2.isoformat()  # left on the failing day
    assert [d["fecha"] for d in await _bitacora()] == ["2026-08-04"]


async def test_avanzar_refuses_without_clock_or_documents(monkeypatch, reloj):
    monkeypatch.setattr(settings, "sigc_reloj_archivo", None)
    with pytest.raises(RuntimeError, match="reloj simulado"):
        simulacion.avanzar(D2, _registro([]))
    monkeypatch.setattr(settings, "sigc_reloj_archivo", str(reloj))
    monkeypatch.setattr(simulacion, "es_destino_local", lambda: True)
    with pytest.raises(RuntimeError, match="sim-preparar"):
        await _en_hilo(simulacion.avanzar, D2, _registro([]))


def test_enviar_simat_refuses_real_simat_and_forces_sending_on(monkeypatch):
    monkeypatch.setattr(simulacion, "es_destino_local", lambda: False)
    with pytest.raises(RuntimeError, match="SIMAT"):
        simulacion._enviar_simat()
    visto = []
    monkeypatch.setattr(simulacion, "es_destino_local", lambda: True)
    monkeypatch.setattr(settings, "simat_envio_activo", False)
    tarea = simulacion.celery_app.tasks["sync_simat.enviar"]
    monkeypatch.setattr(tarea, "run", lambda: visto.append(settings.simat_envio_activo) or {})
    simulacion._enviar_simat()
    assert visto == [True] and settings.simat_envio_activo is False


def test_queued_tasks_run_in_process_and_mail_is_skipped(monkeypatch):
    from app.agents.deadlines.tasks import enviar_alertas
    from app.agents.evaluador.tasks import evaluar_respuesta as evaluar

    corridas = []
    monkeypatch.setattr(enviar_alertas, "run", lambda: corridas.append("correo"))
    monkeypatch.setattr(evaluar, "run", lambda cid: corridas.append(("evaluador", cid)))

    def trabajo():
        evaluar.delay("c1")
        enviar_alertas.delay()
        corridas.append("trabajo")

    monkeypatch.setitem(simulacion.TRABAJOS, "deadlines.run", trabajo)
    with simulacion._sin_broker():
        simulacion._ejecutar("deadlines.run")
    assert corridas == ["trabajo", ("evaluador", "c1")]


def test_con_corte_needs_where_and_order_by(reloj):
    from app.integrations.codice import con_corte

    reloj.write_text("2026-08-04")
    for sql in ("SELECT id FROM nurs ORDER BY id", "SELECT id FROM nurs WHERE nur = %s"):
        with pytest.raises(ValueError, match="WHERE y ORDER BY"):
            con_corte(sql, "fecha_creacion", ("N1",))


def test_every_job_name_is_a_registered_task():
    simulacion.celery_app.loader.import_default_modules()
    for nombre in (
        *simulacion.MANANA,
        "detector.enriquecer",
        "detector.rebuscar",
        *simulacion.CICLO,
    ):
        assert nombre in simulacion.celery_app.tasks, nombre
    assert "detector.llegadas" in simulacion.TRABAJOS
    assert simulacion.SIN_CORREO <= set(simulacion.celery_app.tasks)


async def test_start_after_last_logged_day_whatever_the_clock(monkeypatch, reloj):
    await _dos_dias(monkeypatch, reloj)
    llamadas = []
    await _en_hilo(simulacion.avanzar, D1, _registro(llamadas))
    reloj.write_text((D2 + timedelta(days=10)).isoformat())  # moved by hand
    dias = await _en_hilo(simulacion.avanzar, D2, _registro(llamadas))
    assert [d["fecha"] for d in dias] == [D2.isoformat()]


async def test_lookahead_failure_still_logs_the_day(monkeypatch, reloj):
    await _dos_dias(monkeypatch, reloj)

    def caido(*a):
        raise OSError("CÓDICE caído")

    monkeypatch.setattr(simulacion, "_proxima_interna", caido)
    monkeypatch.setattr(simulacion, "_hdrs_simulados", _hdrs_fijos)
    (dia,) = await _en_hilo(simulacion.avanzar, D1, _registro([]))
    assert dia["proximo_evento"] is None and "próximo evento" in dia["advertencias"][0]
    assert [d["fecha"] for d in await _bitacora()] == [D1.isoformat()]
    assert "Advertencia: próximo evento no disponible" in simulacion.formatear(dia)


async def _hdrs_fijos(session, dia, docs):
    return {"codice2": [f"N{i}" for i in range(simulacion.LOTE_HDR + 1)]}


async def test_lookahead_batches_hdrs(monkeypatch, reloj):
    await _dos_dias(monkeypatch, reloj)
    lotes = []
    monkeypatch.setattr(simulacion, "_hdrs_simulados", _hdrs_fijos)
    monkeypatch.setattr(
        simulacion, "_proxima_interna", lambda f, nurs, d: lotes.append(len(nurs)) or "2026-08-09"
    )
    (dia,) = await _en_hilo(simulacion.avanzar, D1, _registro([]))
    assert lotes == [simulacion.LOTE_HDR, 1]
    assert dia["proximo_evento"]["fecha"] == "2026-08-05"  # N2 arrives before the document


async def test_respuestas_errors_show_in_summary(monkeypatch, reloj):
    await _dos_dias(monkeypatch, reloj)
    base = _registro([])

    def ejecutar(nombre, *args):
        base(nombre, *args)
        return {"errores": {"codice2": "OperationalError"}} if nombre == "codice.respuestas" else {}

    (dia,) = await _en_hilo(simulacion.avanzar, D1, ejecutar)
    assert dia["errores_respuestas"] == {"codice2": "OperationalError"}
    assert "respuestas de CÓDICE codice2: OperationalError" in simulacion.formatear(dia)


async def test_day_end_marks_new_alerts_and_avisos_sent(institucion):
    from app.models import Alerta, Aviso, Caso
    from app.models.alerta import NivelAlerta, TipoAlerta
    from app.models.base import Alcance, Origen
    from app.models.caso import TipoOrigen
    from app.models.escalamiento import EstadoAviso
    from tests.conftest import codigo_caso

    def alerta():
        return Alerta(
            tipo=TipoAlerta.propuesta_nueva, nivel=NivelAlerta.info, objeto_tipo="propuesta",
            objeto_id=uuid.uuid4(), destinatarios=[],
        )  # fmt: skip

    async with SessionLocal() as s:
        caso = Caso(
            codigo=codigo_caso(), tipo_origen=TipoOrigen.acuerdo, titulo="Sim", estado="acuerdo",
            alcance=Alcance.nacional, institucion_propietaria_id=institucion.id,
            origen=Origen.manual,
        )  # fmt: skip
        vieja = alerta()
        s.add_all([caso, vieja])
        await s.commit()
        antes = await simulacion._foto(s)
        nueva = alerta()
        aviso = Aviso(caso_id=caso.id, canal="email", destino="x@y.bo", texto="t")
        s.add_all([nueva, aviso])
        await s.commit()
        assert await simulacion._dar_por_enviados(s, antes) == 2
        await s.commit()
        for o in (vieja, nueva, aviso):
            await s.refresh(o)
        await s.delete(aviso)
        await s.commit()
    assert vieja.enviada_at is None  # pending before the simulated day: untouched
    assert nueva.enviada_at is not None
    assert aviso.estado == EstadoAviso.enviado and aviso.enviado_at is not None


def test_manana_follows_beat_times():
    from app.workers.celery_app import celery_app

    horas = {
        e["task"]: (e["schedule"].hour, e["schedule"].minute)
        for e in celery_app.conf.beat_schedule.values()
    }
    diarios = [n for n in simulacion.MANANA if n != "escalamiento.run"]
    assert diarios == sorted(diarios, key=lambda n: sorted(horas[n][0]) + sorted(horas[n][1]))
    assert simulacion.MANANA[-1] == "escalamiento.run"  # hourly, stays at the end


async def test_day_end_marks_rearmed_upload_requests_sent():
    from app.models import Alerta
    from app.models.alerta import NivelAlerta, TipoAlerta

    def alerta(tipo):
        return Alerta(
            tipo=tipo, nivel=NivelAlerta.info, objeto_tipo="propuesta",
            objeto_id=uuid.uuid4(), destinatarios=[],
        )  # fmt: skip

    async with SessionLocal() as s:
        # both exist before the simulated day; the upload request was re-armed (sent_at cleared)
        rearmada, otra = alerta(TipoAlerta.falta_documento), alerta(TipoAlerta.propuesta_nueva)
        s.add_all([rearmada, otra])
        await s.commit()
        antes = await simulacion._foto(s)
        await simulacion._dar_por_enviados(s, antes)
        await s.commit()
        for o in (rearmada, otra):
            await s.refresh(o)
        await s.delete(rearmada)
        await s.delete(otra)
        await s.commit()
    assert rearmada.enviada_at is not None
    assert otra.enviada_at is None


def test_attachment_cut_passes_the_codice_guard(reloj):
    from app.integrations.codice.documentos import leer_adjuntos

    reloj.write_text("2026-08-04")
    conn = _Conn()  # its cursor runs verificar_sql on every query
    leer_adjuntos(conn, 7)
    ((sql, args),) = conn.log
    assert "AND fecha < %s ORDER BY id" in sql and args == (7, "2026-08-05")


async def test_day_end_group_gets_one_text_with_every_whatsapp_aviso(institucion, monkeypatch):
    from app.models import Aviso, Cargo, Caso
    from app.models.base import Alcance, Origen
    from app.models.cargo import NivelCargo
    from app.models.caso import TipoOrigen
    from app.services import reporte_grupo
    from tests.conftest import codigo_caso

    textos = []

    async def falso(session, texto, claves=None, whatsapp=None):
        textos.append(texto)
        return True

    monkeypatch.setattr(reporte_grupo, "enviar", falso)
    async with SessionLocal() as s:
        caso = Caso(
            codigo=codigo_caso(), tipo_origen=TipoOrigen.acuerdo, titulo="Sim", estado="acuerdo",
            alcance=Alcance.nacional, institucion_propietaria_id=institucion.id,
            origen=Origen.manual,
        )  # fmt: skip
        gab = Cargo(nombre="Gabinete", nivel=NivelCargo.gabinete, institucion_id=institucion.id)
        vice = Cargo(nombre="Vice", nivel=NivelCargo.viceministerio, institucion_id=institucion.id)
        s.add_all([caso, gab, vice])
        await s.flush()
        antes = await simulacion._foto(s)
        s.add_all(
            Aviso(
                caso_id=caso.id, cargo_id=c.id, canal="whatsapp", destino=d,
                texto=f"Recordatorio: sin respuesta\n{m}",
            )
            for c, d, m in ((gab, "59170000001", "PUNTOS-GAB"), (vice, "59170000002", "PUNTO-VICE"))
        )  # fmt: skip
        await s.commit()
        await simulacion._dar_por_enviados(s, antes)
        await s.commit()
    mios = [t for t in textos if caso.codigo in t]
    assert len(mios) == 1 and "PUNTOS-GAB" in mios[0] and "PUNTO-VICE" in mios[0]
