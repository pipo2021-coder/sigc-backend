from sqlalchemy import select

from app.core.db import SessionLocal
from app.integrations.simat.extract import load_mysql
from app.models import Propuesta, StagingSimatCaso
from app.models.base import Rol
from tests.conftest import login
from tests.test_classifier import normalize_only
from tests.test_propuestas import _preparar, duena  # noqa: F401 (fixture)
from tests.test_simat_mysql import FakeConn


async def _caso_sin_puntos(simat_id: int):
    filas = {
        "simat:principal": [
            {"idprincipal": simat_id, "tipo": "DEMANDA", "descripcion": "Sin puntos vencidos"}
        ]
    }
    async with SessionLocal() as session:
        await load_mysql(session, FakeConn(filas))
        await normalize_only(session, [str(simat_id)])
        staging = await session.scalar(
            select(StagingSimatCaso).where(StagingSimatCaso.id_fuente == str(simat_id))
        )
        p = Propuesta(
            agente="classifier",
            version_prompt="prompt_v3",
            objeto_tipo="clasificacion_caso",
            objeto_id=staging.id,
            contenido={"clasificacion": {}, "revision": []},
            confianza=0.1,  # lowest confidence: without the priority it would be listed first
        )
        session.add(p)
        await session.commit()
        return p.id


async def test_cases_with_overdue_points_come_first(client, make_user, duena):  # noqa: F811
    # _preparar's case has an agreement point due 30/09/2025 still "EN PROCESO": overdue.
    # Ids far from every other test's SIMAT ids (8xxx, 9001).
    con_vencidos, _ = await _preparar(desplazamiento=20_000)
    sin_vencidos = await _caso_sin_puntos(29_999)
    analista = await make_user(Rol.analista)
    await login(client, analista.email)

    items = (
        await client.get(
            "/api/propuestas",
            params={"tipo": "clasificacion_caso", "limit": 200, "orden": "vencidos"},
        )
    ).json()["items"]
    orden = [i["id"] for i in items]
    assert orden.index(str(con_vencidos)) < orden.index(str(sin_vencidos))
    por_id = {i["id"]: i for i in items}
    assert por_id[str(con_vencidos)]["puntos_vencidos"] == 1
    assert por_id[str(sin_vencidos)]["puntos_vencidos"] == 0


async def test_impossible_simat_dates_do_not_break_the_inbox(client, make_user, duena):  # noqa: F811
    filas = {
        "simat:principal": [
            {"idprincipal": 29_998, "tipo": "DEMANDA", "descripcion": "Fecha sucia"}
        ],
        "simat:demandapunto": [
            {"iddemandapunto": 29_997, "idprincipal": 29_998, "fechaplazo": "2026-02-31 00:00:00"}
        ],
    }
    async with SessionLocal() as session:
        await load_mysql(session, FakeConn(filas))
    analista = await make_user(Rol.analista)
    await login(client, analista.email)
    r = await client.get("/api/propuestas", params={"tipo": "clasificacion_caso"})
    assert r.status_code == 200
