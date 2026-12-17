"""B2-26: one overdue definition on Hoy (list and board) and on the crisis room TV 3."""

import uuid
from datetime import timedelta

from app.core.dates import hoy_la_paz
from app.core.db import SessionLocal
from app.models import Caso, Demanda
from app.models.base import Alcance, Origen, Rol
from app.models.caso import TipoOrigen
from app.models.demanda import EstadoDemanda
from tests.conftest import codigo_caso, login


async def test_incumplida_overdue_point_counts_the_same_on_hoy_board_and_tv3(
    client, institucion, make_user
):
    hoy = hoy_la_paz()
    async with SessionLocal() as s:
        caso = Caso(id=uuid.uuid4(), codigo=codigo_caso(), tipo_origen=TipoOrigen.acuerdo,
                    titulo="Incumplida", estado="acuerdo", alcance=Alcance.nacional,
                    institucion_propietaria_id=institucion.id, origen=Origen.manual)  # fmt: skip
        s.add(caso)
        await s.flush()
        dem = Demanda(
            caso_id=caso.id,
            numero=1,
            texto="Punto incumplido",
            origen=Origen.manual,
            estado=EstadoDemanda.incumplida,
            plazo=hoy - timedelta(days=4),
        )
        s.add(dem)
        await s.commit()
    await login(client, (await make_user(Rol.admin)).email)
    lista = (await client.get("/api/urgente")).json()["items"]
    item = next(i for i in lista if i["id"] == f"punto_vencido:{dem.id}")
    assert item["banda"] == "vencido"
    tablero = (await client.get("/api/urgente/tablero")).json()["plazos"]
    assert (tablero["vencidos"], tablero["vencidos_puntos"]) == (1, 1)
    await login(client, (await make_user(Rol.pantalla)).email)
    sala = (await client.get("/api/sala/plazos")).json()["vencidos"]
    assert sala["total"] == 1 and sala["items"][0]["texto"] == "Punto incumplido"
