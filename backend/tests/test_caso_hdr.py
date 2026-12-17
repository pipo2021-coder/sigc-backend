import importlib.util
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from sqlalchemy import delete, select, text, update
from sqlalchemy.exc import IntegrityError

from app.agents.detector.agent import _duplicada
from app.core.db import SessionLocal
from app.models import Alerta, Auditoria, Caso, CasoHdr, Compromiso, Demanda, Respuesta
from app.models.alerta import NivelAlerta, TipoAlerta
from app.models.base import Alcance, Origen, Rol
from app.models.caso import TipoOrigen
from app.services import hdr_sql
from app.services.hdr import BACKFILL_SQL, hdr_con_caso
from tests.conftest import codigo_caso, login
from tests.test_asignacion import _caso as _caso_con_demanda
from tests.test_asignacion import _unidad
from tests.test_carga_codice import _propuesta, duena, limpio  # noqa: F401


async def _caso_simple(institucion, expediente=None) -> uuid.UUID:
    async with SessionLocal() as s:
        caso = Caso(
            id=uuid.uuid4(), codigo=codigo_caso(),
            tipo_origen=TipoOrigen.pliego, titulo="Caso HDR", estado="recibido",
            alcance=Alcance.nacional, institucion_propietaria_id=institucion.id,
            origen=Origen.manual, codice_expediente=expediente,
        )  # fmt: skip
        s.add(caso)
        await s.commit()
        return caso.id


@pytest.fixture(autouse=True)
async def limpia_hdr():
    async def borrar():
        async with SessionLocal() as s:
            await s.execute(delete(Caso).where(Caso.titulo == "Caso HDR"))
            await s.commit()

    await borrar()
    yield
    await borrar()


async def test_backfill_creates_a_link_per_case_and_skips_malformed(institucion):
    nur = f"BF{uuid.uuid4().hex[:8]}"
    bueno = await _caso_simple(institucion, f"codice2:{nur}")
    malo = await _caso_simple(institucion, "sin-dos-puntos")
    vacio = await _caso_simple(institucion, None)
    async with SessionLocal() as s:
        await s.execute(BACKFILL_SQL)
        await s.execute(BACKFILL_SQL)  # idempotent
        await s.commit()
        ids = [bueno, malo, vacio]
        filas = list(await s.scalars(select(CasoHdr).where(CasoHdr.caso_id.in_(ids))))
    assert [(f.caso_id, f.fuente, f.nur, f.origen) for f in filas] == [
        (bueno, "codice2", nur, "codice")
    ]


async def test_same_hdr_cannot_link_two_cases(institucion):
    a, b = await _caso_simple(institucion), await _caso_simple(institucion)
    nur = f"U{uuid.uuid4().hex[:8]}"
    async with SessionLocal() as s:
        s.add(CasoHdr(caso_id=a, fuente="codice2", nur=nur, origen="codice"))
        await s.commit()
        s.add(CasoHdr(caso_id=b, fuente="codice2", nur=nur, origen="manual"))
        with pytest.raises(IntegrityError):
            await s.commit()


async def test_detector_skips_a_secondary_hdr_of_a_case(institucion):
    caso_id = await _caso_simple(institucion)
    nur = f"S{uuid.uuid4().hex[:8]}"
    async with SessionLocal() as s:
        assert not await _duplicada(s, "codice2", nur)
        s.add(CasoHdr(caso_id=caso_id, fuente="codice2", nur=nur, origen="manual"))
        await s.commit()
        assert await _duplicada(s, "codice2", nur)
        assert await hdr_con_caso(s, "codice2", nur) == caso_id
        assert await hdr_con_caso(s, "codice1", nur) is None


async def test_approving_a_codice_proposal_links_its_hdr(client, make_user, duena):  # noqa: F811
    pid, nur = await _propuesta()
    await login(client, (await make_user(Rol.analista)).email)
    assert (await client.post(f"/api/propuestas/{pid}/aprobar")).status_code == 200
    async with SessionLocal() as s:
        h = await s.scalar(select(CasoHdr).where(CasoHdr.nur == nur))
        assert (h.fuente, h.origen) == ("codice2", "codice")
    # A second case for the same HDR is refused through the link table, too.
    pid2, _ = await _propuesta(nur=nur, id_=f"{nur}b")
    r = await client.post(f"/api/propuestas/{pid2}/aprobar")
    assert r.status_code == 409


async def test_assigning_stamps_asignado_at(client, make_user, institucion):
    unidad = await _unidad(institucion.id)
    _, demanda, compromiso = await _caso_con_demanda(institucion)
    await login(client, (await make_user(Rol.analista)).email)
    casos = (("demanda", demanda, Demanda), ("compromiso", compromiso, Compromiso))
    for tipo, objeto, modelo in casos:
        body = {"objeto_tipo": tipo, "objeto_id": str(objeto.id), "entidad_id": str(unidad.id)}
        r = await client.post("/api/asignaciones", json=body)
        assert r.status_code == 200, r.text
        async with SessionLocal() as s:
            assert (await s.get(modelo, objeto.id)).asignado_at is not None


async def test_evaluation_catalog_is_served(client, make_user):
    await login(client, (await make_user(Rol.analista)).email)
    cat = (await client.get("/api/catalogos")).json()
    assert [e["codigo"] for e in cat["evaluaciones_respuesta"]] == [
        "satisface", "parcial", "no_satisface",
    ]  # fmt: skip


def test_migration_backfill_matches_the_tested_sql():
    ruta = Path(__file__).parents[1] / "alembic/versions/0013_case_hdr_and_responses.py"
    spec = importlib.util.spec_from_file_location("m0013", ruta)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    assert mod.BACKFILL.strip() == hdr_sql.BACKFILL.strip()


async def test_backfill_first_case_wins_on_duplicates(institucion):
    nur = f"DUP{uuid.uuid4().hex[:8]}"
    primero = await _caso_simple(institucion, f"codice2:{nur}")
    await _caso_simple(institucion, f"codice2:{nur}")
    async with SessionLocal() as s:
        await s.execute(BACKFILL_SQL)
        await s.commit()
        assert await hdr_con_caso(s, "codice2", nur) == primero


async def test_origin_check_rejects_unknown_values(institucion):
    caso_id = await _caso_simple(institucion)
    async with SessionLocal() as s:
        s.add(CasoHdr(caso_id=caso_id, fuente="codice2", nur="X1", origen="otro"))
        with pytest.raises(IntegrityError):
            await s.commit()


async def test_duplicate_codice_response_is_rejected(institucion):
    _, demanda, _ = await _caso_con_demanda(institucion)

    def nueva():
        return Respuesta(
            demanda_id=demanda.id, codice_fuente="codice2", codice_documento_id=77,
            origen=Origen.codice,
        )  # fmt: skip

    async with SessionLocal() as s:
        s.add(nueva())
        await s.commit()
        s.add(nueva())
        with pytest.raises(IntegrityError):
            await s.commit()


async def test_alert_enum_accepts_respondido():
    async with SessionLocal() as s:
        s.add(
            Alerta(
                tipo=TipoAlerta.respondido, nivel=NivelAlerta.info, objeto_tipo="demanda",
                objeto_id=uuid.uuid4(), destinatarios=[],
            )
        )  # fmt: skip
        await s.commit()


def _m0014():
    ruta = Path(__file__).parents[1] / "alembic/versions/0014_response_nur_and_assigned_at.py"
    spec = importlib.util.spec_from_file_location("m0014", ruta)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


async def test_asignado_at_backfill_uses_the_latest_assignment_else_now(institucion):
    unidad, otra = await _unidad(institucion.id), await _unidad(institucion.id)
    _, demanda, compromiso = await _caso_con_demanda(institucion)
    marzo, enero = datetime(2026, 3, 1, tzinfo=UTC), datetime(2026, 1, 5, tzinfo=UTC)

    def fila(fecha, antes, despues):
        return Auditoria(
            accion="actualizar", objeto_tipo="demanda", objeto_id=str(demanda.id), fecha=fecha,
            antes={"entidad_responsable_id": antes and str(antes)},
            despues={"entidad_responsable_id": str(despues)},
        )  # fmt: skip

    async with SessionLocal() as s:
        for cls, i in ((Demanda, demanda.id), (Compromiso, compromiso.id)):
            await s.execute(update(cls).where(cls.id == i).values(entidad_responsable_id=unidad.id))
        s.add_all(
            [
                fila(enero, None, otra.id),
                fila(marzo, otra.id, unidad.id),
                fila(marzo + timedelta(days=9), unidad.id, unidad.id),  # deadline-only edit
            ]
        )
        await s.commit()
        mod = _m0014()
        for tabla in ("demanda", "compromiso"):
            await s.execute(text(mod.BACKFILL.format(tabla=tabla)))
        await s.commit()
        assert (await s.get(Demanda, demanda.id)).asignado_at == marzo
        ahora = (await s.get(Compromiso, compromiso.id)).asignado_at
        assert abs(ahora - datetime.now(UTC)) < timedelta(minutes=5)
