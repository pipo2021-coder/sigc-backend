from sqlalchemy import select

from app.core.db import SessionLocal
from app.core.permissions import PERMISOS
from app.models import RecomendacionCaso
from app.models.alerta import TipoAlerta
from app.models.base import Origen, Rol
from app.models.caso import TipoOrigen
from app.models.evento import Seguimiento, TipoDialogo
from tests.conftest import login
from tests.test_tablero import _nuevo_caso


async def test_cache_table_dialogue_and_people_exist(institucion):
    async with SessionLocal() as s:
        caso = _nuevo_caso(institucion.id, TipoOrigen.pliego, "conflicto")
        s.add(caso)
        await s.flush()
        s.add(
            RecomendacionCaso(caso_id=caso.id, huella="x" * 64, contenido={"recomendaciones": []})
        )
        s.add(
            Seguimiento(
                caso_id=caso.id,
                situacion="Mesa",
                fuente_tipo="otra",
                tipo_dialogo=TipoDialogo.mesa_instalada,
                origen=Origen.manual,
            )
        )
        await s.commit()
        caso_id = caso.id
    async with SessionLocal() as s:
        seg = (
            await s.execute(select(Seguimiento).where(Seguimiento.caso_id == caso_id))
        ).scalar_one()
        rec = await s.get(RecomendacionCaso, caso_id)
        assert seg.tipo_dialogo == TipoDialogo.mesa_instalada
        assert rec.valoraciones == []
    assert TipoAlerta.reporte_urgente.value == "reporte_urgente"
    assert TipoAlerta.decision_autoridad.value == "decision_autoridad"


async def test_post_decisiones_no_existe(client, institucion, make_user):
    assert "decidir_urgente" not in PERMISOS
    for rol in (Rol.autoridad, Rol.admin):
        await login(client, (await make_user(rol)).email)
        r = await client.post("/api/urgente/decisiones", json={"caso_id": "x", "opcion": "Sí"})
        assert r.status_code in (404, 405), rol
