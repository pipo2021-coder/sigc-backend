"""A CÓDICE read that times out leaves a closed pymysql connection behind (read_timeout, B5-35).
The detector and its enrichment keep one connection per source for the whole batch: the dead
one must be dropped, and the errors it gives must not count against the row."""

import psycopg
import pymysql
import pytest

from app.agents.detector import agent, enriquecer
from tests.test_detector import (
    limpio,  # noqa: F401 — its clean-up of the staging, as a fixture here
)
from tests.test_enriquecer import (  # noqa: F401 — its fixtures and builders
    Codice,
    _crear,
    _get,
    _run,
    fallas,
)
from tests.test_enriquecer import limpio as limpio_enriquecer  # noqa: F401


class _Conexion:
    cerrada = False

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.cerrada = True


@pytest.mark.parametrize(
    "error, pasajero",
    [
        # the connection: could not open, was cut, credentials. Nothing about the row.
        (pymysql.err.OperationalError(2003, "Can't connect to MySQL server"), True),
        (pymysql.err.OperationalError(2006, "MySQL server has gone away"), True),
        (pymysql.err.OperationalError(1045, "Access denied"), True),
        (pymysql.err.InterfaceError(0, ""), True),
        (psycopg.OperationalError("connection failed: Connection refused"), True),
        (psycopg.InterfaceError("the connection is closed"), True),
        (OSError("caído"), True),
        # this very read was cut for taking too long: it will happen again for the same row
        (psycopg.errors.QueryCanceled("canceling statement due to statement timeout"), False),
        (pymysql.err.OperationalError(2013, "Lost connection to MySQL server during query"), False),
        # a query error on the row
        (psycopg.errors.UndefinedColumn("column x does not exist"), False),
        (RuntimeError("poison"), False),
    ],
)
def test_only_connection_trouble_says_nothing_about_the_row(error, pasajero):
    assert agent.es_pasajero(error) is pasajero


async def _corrida_con_lectura_que_falla(error):
    """Two documents; the HDR of the second always fails with `error`, the first is read."""
    from sqlalchemy import select

    from app.agents import llm
    from app.core.db import SessionLocal
    from app.models import StagingCodiceDocumento
    from tests.test_detector import PLIEGO, _doc

    def texto_hdr(fuente, nur):
        if nur == "N2":
            raise error
        return "Solicitamos construir la represa."

    async def completar(sistema, texto, esquema, *, contexto=None):
        return llm.Resultado(esquema.model_validate(PLIEGO), 1, 10)

    async with SessionLocal() as s:
        s.add_all([_doc(1, "N1", "Pliego petitorio"), _doc(2, "N2", "Pliego petitorio segundo")])
        await s.commit()
        for _ in range(agent.MAX_FALLOS):
            await agent.run(s, completar, texto_hdr)
        return await s.scalar(
            select(StagingCodiceDocumento)
            .where(StagingCodiceDocumento.id_fuente == "2")
            .execution_options(populate_existing=True)
        )


@pytest.mark.usefixtures("limpio")
async def test_a_read_that_always_times_out_is_parked():
    fila = await _corrida_con_lectura_que_falla(
        psycopg.errors.QueryCanceled("canceling statement due to statement timeout")
    )
    assert fila.evaluacion["tipo"] == "fallido" and fila.evaluacion["fallos"] == agent.MAX_FALLOS


@pytest.mark.usefixtures("limpio")
async def test_a_dropped_connection_is_retried_without_counting():
    fila = await _corrida_con_lectura_que_falla(pymysql.err.OperationalError(2003, "Can't connect"))
    assert fila.evaluacion is None


class _Lector:
    """Stands for the HDR reader: `cortes` are the HDRs whose read is cut for time; `viva` is
    what the light probe query answers when the run has no good read of the source."""

    def __init__(self, cortes, viva: bool):
        self.cortes, self._viva, self.leidas, self.pruebas = set(cortes), viva, [], 0

    def __call__(self, fuente, nur):
        self.leidas.append(nur)
        if nur in self.cortes:
            raise psycopg.errors.QueryCanceled("canceling statement due to statement timeout")
        return "Solicitamos construir la represa."

    def viva(self, fuente):
        self.pruebas += 1
        return self._viva


async def _corrida(lector, n=4):
    from sqlalchemy import delete, select

    from app.agents import llm
    from app.core.db import SessionLocal
    from app.models import ConsultaIntegracion, StagingCodiceDocumento
    from tests.test_detector import PLIEGO, _doc

    async def completar(sistema, texto, esquema, *, contexto=None):
        return llm.Resultado(esquema.model_validate(PLIEGO), 1, 10)

    c = ConsultaIntegracion
    async with SessionLocal() as s:
        await s.execute(delete(c).where(c.sistema == "codice2"))
        s.add_all([_doc(i, f"N{i}", f"Pliego petitorio {i}") for i in range(1, n + 1)])
        await s.commit()
        await agent.run(s, completar, lector)
        filas = (
            await s.scalars(
                select(StagingCodiceDocumento).execution_options(populate_existing=True)
            )
        ).all()
        salud = await s.scalar(select(c).where(c.sistema == "codice2").order_by(c.id.desc()))
    return {f.payload["nur"]: f.evaluacion for f in filas}, salud


@pytest.mark.usefixtures("limpio")
async def test_a_slow_source_charges_nobody_and_stops_the_run():
    """Every read is cut for time and the source does not answer a light query either: it is the
    source, not the rows. Nothing is charged, the rest is not read, Integraciones says why."""
    lector = _Lector(cortes={"N1", "N2", "N3", "N4"}, viva=False)
    evaluaciones, salud = await _corrida(lector)
    assert set(evaluaciones.values()) == {None}  # no row pays for a slow CÓDICE
    assert len(lector.leidas) == 1 and lector.pruebas == 1  # one read, one probe, and it stops
    assert salud.ok is False and "lento" in salud.error


@pytest.mark.usefixtures("limpio")
async def test_a_cut_is_charged_when_the_source_answers_the_probe():
    lector = _Lector(cortes={"N1", "N2"}, viva=True)
    evaluaciones, salud = await _corrida(lector, n=2)
    assert set(map(str, evaluaciones.values())) == {"{'fallos': 1}"}  # the rows are the problem
    assert len(lector.leidas) == 2 and lector.pruebas == 1  # once known alive, no more probes
    assert salud is None  # not a slow source


@pytest.mark.usefixtures("limpio")
async def test_three_cuts_in_a_run_stop_it_even_if_the_probe_answers():
    """A CÓDICE that answers small queries and is slow for the big ones: every read would cost
    its 120 s under the read lock, and three runs would park the whole batch. At the third cut
    of a run the source is slow, whatever the probe says; at most the first two are charged."""
    lector = _Lector(cortes={f"N{i}" for i in range(1, 7)}, viva=True)
    evaluaciones, salud = await _corrida(lector, n=6)
    cobradas = [e for e in evaluaciones.values() if e == {"fallos": 1}]
    assert len(cobradas) == 2 and list(evaluaciones.values()).count(None) == 4
    assert len(lector.leidas) == 3  # the third cut stops it: the other three are not read
    assert salud.ok is False and "lento" in salud.error


@pytest.mark.usefixtures("limpio")
async def test_the_three_cuts_need_not_be_in_a_row():
    lector = _Lector(cortes={"N1", "N3", "N5"}, viva=True)  # N2 and N4 read fine in between
    evaluaciones, salud = await _corrida(lector, n=6)
    assert [e == {"fallos": 1} for e in (evaluaciones["N1"], evaluaciones["N3"])] == [True, True]
    assert evaluaciones["N5"] is None and evaluaciones["N6"] is None  # third cut: not charged
    assert evaluaciones["N2"]["tipo"] and evaluaciones["N4"]["tipo"]
    assert "N6" not in lector.leidas and salud.ok is False


@pytest.mark.usefixtures("limpio")
async def test_a_cut_is_charged_without_a_probe_when_another_read_of_the_source_worked():
    lector = _Lector(cortes={"N2", "N4"}, viva=False)  # N1 reads fine first
    evaluaciones, _ = await _corrida(lector)
    assert evaluaciones["N2"] == {"fallos": 1} and evaluaciones["N4"] == {"fallos": 1}
    assert evaluaciones["N1"]["tipo"] and evaluaciones["N3"]["tipo"]  # evaluated
    assert lector.pruebas == 0


class _CodiceQueFalla(Codice):
    def __init__(self, error, viva=True):
        super().__init__()
        self.error, self.llamadas, self._viva, self.pruebas = error, 0, viva, 0

    def adjuntos(self, fuente, id_documento, interno=False):
        self.llamadas += 1
        raise self.error

    def viva(self, fuente):
        self.pruebas += 1
        return self._viva


@pytest.mark.usefixtures("limpio_enriquecer", "fallas")
@pytest.mark.parametrize(
    "error",
    [
        psycopg.errors.QueryCanceled("canceling statement due to statement timeout"),
        pymysql.err.OperationalError(2013, "Lost connection to MySQL server during query"),
        psycopg.errors.UndefinedColumn("column x does not exist"),
    ],
)
async def test_enrichment_parks_in_view_a_proposal_whose_read_keeps_failing(error):
    from app.models.propuesta import EstadoPropuesta

    pid = await _crear()
    codice = _CodiceQueFalla(error)  # the source answers the probe: the proposal is the problem
    for intento in (1, 2):
        r = await _run(codice=codice)
        c = (await _get(pid)).contenido
        assert "abortado" not in r and c["lectura_fallos"] == intento and "escaneo" not in c
    await _run(codice=codice)
    p = await _get(pid)
    assert p.estado == EstadoPropuesta.requiere_revision  # in view, not skipped in silence
    assert {"escaneo_error", "lectura_codice"} <= set(p.contenido["revision"])
    assert p.contenido["escaneo"]["error"] == "No se pudo leer el documento en CÓDICE"
    await _run(codice=codice)
    assert codice.llamadas == 3  # parked: not read again


@pytest.mark.usefixtures("limpio_enriquecer", "fallas")
async def test_a_good_read_sets_the_failure_count_back_to_zero():
    """Two failed reads and then a good one: the next failure must not be "the third"."""
    from sqlalchemy import update

    from app.core.db import SessionLocal
    from app.models import Propuesta

    pid = await _crear()
    async with SessionLocal() as s:
        c = (await _get(pid)).contenido
        await s.execute(
            update(Propuesta)
            .where(Propuesta.id == pid)
            .values(contenido={**c, "lectura_fallos": 2})
        )
        await s.commit()
    r = await _run()  # the default reader answers
    assert r["enriquecidas"] == 1
    assert "lectura_fallos" not in (await _get(pid)).contenido


@pytest.mark.usefixtures("limpio_enriquecer", "fallas")
async def test_enrichment_charges_nobody_when_the_source_is_slow():
    from sqlalchemy import delete, select

    from app.core.db import SessionLocal
    from app.models import ConsultaIntegracion

    c = ConsultaIntegracion
    async with SessionLocal() as s:
        await s.execute(delete(c).where(c.sistema == "codice2"))
        await s.commit()
    pid = await _crear()
    corte = psycopg.errors.QueryCanceled("canceling statement due to statement timeout")
    codice = _CodiceQueFalla(corte, viva=False)
    r = await _run(codice=codice)
    assert r["abortado"] == 1 and codice.pruebas == 1
    assert "lectura_fallos" not in (await _get(pid)).contenido
    async with SessionLocal() as s:
        salud = await s.scalar(select(c).where(c.sistema == "codice2").order_by(c.id.desc()))
    assert salud.ok is False and "lento" in salud.error


@pytest.mark.usefixtures("limpio_enriquecer", "fallas")
async def test_enrichment_does_not_count_connection_trouble():
    pid = await _crear()
    codice = _CodiceQueFalla(pymysql.err.OperationalError(2003, "Can't connect"))
    r = await _run(codice=codice)
    assert r["abortado"] == 1 and "lectura_fallos" not in (await _get(pid)).contenido
    assert codice.pruebas == 0


def test_the_reader_probes_the_source_with_a_light_guarded_query(monkeypatch):
    """`viva` opens a fresh connection and runs the lookup of one HDR: a query the guard knows."""
    vistos = []

    def existe(conn, nur):
        vistos.append(conn)
        return False  # the HDR does not exist: the source answered, which is all that matters

    abiertas: list = []
    monkeypatch.setattr(agent, "connect_codice", _fabrica(abiertas))
    monkeypatch.setattr(agent, "existe_nur", existe)
    lector = agent._LectorHdr()
    assert lector.viva("codice2") is True and len(abiertas) == 1 and vistos == abiertas

    def no_responde(conn, nur):
        raise pymysql.err.OperationalError(2013, "Lost connection")

    monkeypatch.setattr(agent, "existe_nur", no_responde)
    assert lector.viva("codice2") is False
    assert lector.viva("codice2") is False and len(abiertas) == 2  # the dead one is not reused
    lector.cerrar()


def test_enrichment_goes_on_after_a_time_cut_and_aborts_on_a_dropped_connection():
    corte = psycopg.errors.QueryCanceled("canceling statement due to statement timeout")
    assert enriquecer._aborta(corte) is False
    assert enriquecer._aborta(pymysql.err.OperationalError(2013, "Lost connection")) is False
    assert enriquecer._aborta(pymysql.err.OperationalError(2003, "Can't connect")) is True
    assert enriquecer._aborta(enriquecer.AperturaFallida("OperationalError")) is True
    assert enriquecer._aborta(ValueError("archivo malo")) is False  # permanent: parked, goes on


def _fabrica(abiertas: list):
    def conectar(fuente):
        abiertas.append(_Conexion())
        return abiertas[-1]

    return conectar


def test_detector_drops_the_connection_that_failed(monkeypatch):
    abiertas, llamadas = [], []

    def leer(conn, nur):
        llamadas.append(conn)
        if len(llamadas) == 1:
            raise pymysql.err.OperationalError(2013, "Lost connection")
        return "texto"

    monkeypatch.setattr(agent, "connect_codice", _fabrica(abiertas))
    monkeypatch.setattr(agent, "leer_texto_hdr", leer)
    lector = agent._LectorHdr()
    with pytest.raises(pymysql.err.OperationalError):
        lector("codice2", "N-1")
    assert lector("codice2", "N-2") == "texto"  # on a new connection, not the dead one
    assert len(abiertas) == 2 and llamadas[1] is abiertas[1]
    assert lector("codice2", "N-3") == "texto" and len(abiertas) == 2  # and that one is kept
    lector.cerrar()
    assert all(c.cerrada for c in abiertas)


def test_enrichment_drops_the_connection_that_failed(monkeypatch):
    abiertas, llamadas = [], []

    def leer(conn, *a, **k):
        llamadas.append(conn)
        if len(llamadas) == 1:
            raise pymysql.err.InterfaceError(0, "")
        return []

    monkeypatch.setattr(enriquecer, "connect_codice", _fabrica(abiertas))
    monkeypatch.setattr(enriquecer, "leer_adjuntos", leer)
    monkeypatch.setattr(enriquecer, "leer_texto_hdr", lambda conn, nur: "texto")
    codice = enriquecer._Codice()
    with pytest.raises(pymysql.err.InterfaceError):
        codice.adjuntos("codice2", 1)
    assert codice.adjuntos("codice2", 1) == [] and len(abiertas) == 2
    assert codice.hdr("codice2", "N-1") == "texto" and len(abiertas) == 2
    codice.cerrar()
    assert all(c.cerrada for c in abiertas)
