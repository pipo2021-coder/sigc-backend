import copy

from sqlalchemy import func, select

from app.agents.normalizer.agent import caso_ref, run
from app.core.db import SessionLocal
from app.integrations.simat.extract import MYSQL, load_mysql
from app.models import (
    Auditoria,
    Propuesta,
    StagingSimatCaso,
    StagingSimatPunto,
    StagingSimatSeguimiento,
)

# Rows as the SIMAT MySQL returns them (dates as raw strings, see connect_mysql).
ROWS = {
    "simat:principal": [
        {
            "idprincipal": 9001,
            "tipo": "DEMANDA",
            "fecha": "0000-00-00",
            "Actor": "FEDERACION DE REGANTES MYSQL",
            "Actor1": "VDADI",
            "descripcion": "Pliego leído de MySQL",
            "alarmstate": "NO",
            "alarmfecha": "0000-00-00 00:00:00",
        }
    ],
    "simat:seguimiento": [
        {
            "idseguimiento": 7001,
            "idprincipal": 9001,
            "fechaseg": "2024-06-01 00:00:00",
            "situacionactual": "Seguimiento MySQL",
            "contactofuente": "70000000",
            "tipo": "DEMANDA",
            "fechatipo": "0000-00-00",
        }
    ],
    "simat:demandapunto": [{"iddemandapunto": 5001, "idprincipal": 9001, "puntonro": "1"}],
}


class FakeConn:
    """Stands in for a pymysql connection: answers each MYSQL query with the given rows."""

    def __init__(self, rows: dict[str, list[dict]]):
        self.rows = rows

    def cursor(self):
        return _FakeCursor(self.rows)


class _FakeCursor:
    def __init__(self, rows):
        self.all, self.result = rows, []

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def execute(self, query):
        archivo = next(a for a, (_, q, _) in MYSQL.items() if q == query)
        self.result = self.all.get(archivo, [])

    def fetchall(self):
        return self.result


async def _staging(session, model, archivo, id_fuente):
    return await session.scalar(
        select(model).where(model.archivo == archivo, model.id_fuente == id_fuente)
    )


async def test_load_mysql_renames_to_export_fields_and_links_by_id():
    async with SessionLocal() as session:
        first = await load_mysql(session, FakeConn(ROWS))
        again = await load_mysql(session, FakeConn(ROWS))
        assert first["simat:principal"] == {"leidos": 1, "nuevos": 1, "actualizados": 0}
        assert all(r["nuevos"] == r["actualizados"] == 0 for r in again.values())

        caso = await _staging(session, StagingSimatCaso, "simat:principal", "9001")
        seg = await _staging(session, StagingSimatSeguimiento, "simat:seguimiento", "7001")
        punto = await _staging(session, StagingSimatPunto, "simat:demandapunto", "5001")
        cargas = await session.scalar(
            select(func.count()).select_from(Auditoria).where(Auditoria.accion == "carga")
        )

    assert caso.id_fuente == "9001" and seg.id_fuente == "7001" and punto.id_fuente == "5001"
    assert caso.payload["ActorDemandante"] == "FEDERACION DE REGANTES MYSQL"
    assert caso.payload["fechatipo"] == "0000-00-00" and "fecha" not in caso.payload
    assert seg.payload["contacto_fuente"] == "70000000"  # raw in staging; normalizer omits it
    assert caso_ref(seg.payload, is_caso=False) == caso_ref(caso.payload, is_caso=True)
    assert cargas >= 6  # the project rules rule 5: every load leaves a summary row


async def test_record_edited_in_simat_replaces_staging_and_its_proposal():
    async with SessionLocal() as session:
        await load_mysql(session, FakeConn(ROWS))
        await run(session)

        editado = copy.deepcopy(ROWS)
        editado["simat:seguimiento"][0]["situacionactual"] = "Seguimiento MySQL corregido"
        r = await load_mysql(session, FakeConn(editado))
        assert r["simat:seguimiento"] == {"leidos": 1, "nuevos": 0, "actualizados": 1}

        assert await run(session) == {"staging_simat_seguimiento": 1}
        seg = await _staging(session, StagingSimatSeguimiento, "simat:seguimiento", "7001")
        props = (
            await session.scalars(select(Propuesta).where(Propuesta.objeto_id == seg.id))
        ).all()

    # The unreviewed proposal for the old text is replaced, not duplicated.
    assert len(props) == 1
    assert props[0].contenido["limpio"]["situacionactual"] == "Seguimiento MySQL corregido"
