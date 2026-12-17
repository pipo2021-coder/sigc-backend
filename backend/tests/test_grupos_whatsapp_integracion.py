"""End to end: an entity's notice becomes one group row per case and reaches that entity's
group and the authorities' group, with the personal-number setting empty."""

import json
import uuid

import httpx
import pytest
from sqlalchemy import select, update

from app.core.config import settings
from app.core.db import SessionLocal
from app.integrations.whatsapp import WhatsApp
from app.models import Aviso, Caso, Entidad
from app.models.alerta import TipoAlerta
from app.models.base import Alcance, Origen
from app.models.caso import TipoOrigen
from app.models.escalamiento import EstadoAviso
from app.models.grupo_whatsapp import GrupoWhatsapp
from app.services.avisos import _avisos_grupo
from app.services.envio_avisos import enviar_avisos
from app.services.grupos_whatsapp import claves_para
from tests.conftest import codigo_caso

pytestmark = pytest.mark.usefixtures("grupos_limpios")

JIDS = {
    "autoridades": "1@g.us",
    "ent:SENAVEX": "2@g.us",
    "admin": "3@g.us",
    "analistas": "4@g.us",
}


async def _jids():
    async with SessionLocal() as s:
        for clave, jid in JIDS.items():
            await s.execute(
                update(GrupoWhatsapp).where(GrupoWhatsapp.clave == clave).values(jid=jid)
            )
        await s.commit()


async def _caso_y_entidad(institucion):
    async with SessionLocal() as s:
        ent = Entidad(
            nombre=f"Senavex {uuid.uuid4().hex[:4]}", sigla="SENAVEX", nivel=Alcance.nacional,
            origen=Origen.manual, padre_id=institucion.id,
        )  # fmt: skip
        caso = Caso(
            id=uuid.uuid4(), codigo=codigo_caso(), tipo_origen=TipoOrigen.acuerdo, titulo="C",
            estado="acuerdo", alcance=Alcance.nacional,
            institucion_propietaria_id=institucion.id, origen=Origen.manual,
        )  # fmt: skip
        s.add_all([ent, caso])
        await s.commit()
        return caso, ent


async def test_a_point_of_senavex_goes_to_authorities_and_senavex():
    async with SessionLocal() as s:
        ent = Entidad(nombre="S", sigla="SENAVEX", nivel=Alcance.nacional, origen=Origen.manual)
        s.add(ent)
        await s.flush()
        claves = await claves_para(s, entidad_id=ent.id)
        assert claves == ["autoridades", "ent:SENAVEX", "analistas"]


async def test_system_alerts_also_reach_admins():
    async with SessionLocal() as s:
        claves = await claves_para(s, tipo_alerta=TipoAlerta.integracion_caida)
    assert claves == ["autoridades", "analistas", "admin"]


async def test_group_rows_are_created_once_per_case_and_delivered(institucion, monkeypatch):
    await _jids()
    monkeypatch.setattr(settings, "evolution_api_url", "http://evo.test")
    monkeypatch.setattr(settings, "evolution_instance_name", "sigc")
    monkeypatch.setattr(settings, "evolution_api_key", "k")
    monkeypatch.setattr(settings, "smtp_host", None)
    caso, ent = await _caso_y_entidad(institucion)
    async with SessionLocal() as s:
        for _ in range(2):  # same text twice while pending: one row per group
            await _avisos_grupo(
                s, caso.id, "Punto sin respuesta\nVer caso: http://x", entidad_id=ent.id
            )
        await s.commit()
        filas = list(await s.scalars(select(Aviso).where(Aviso.caso_id == caso.id)))
    assert sorted(f.destino for f in filas) == ["analistas", "autoridades", "ent:SENAVEX"]
    assert {f.canal for f in filas} == {"whatsapp"}

    enviados = []

    def handler(request: httpx.Request) -> httpx.Response:
        enviados.append(json.loads(request.content)["number"])
        return httpx.Response(201, json={})

    async with SessionLocal() as s:
        await enviar_avisos(s, whatsapp=WhatsApp(transport=httpx.MockTransport(handler)))
        estados = [a.estado for a in await s.scalars(select(Aviso).where(Aviso.caso_id == caso.id))]
    assert sorted(enviados) == ["1@g.us", "2@g.us", "4@g.us"]
    assert set(estados) == {EstadoAviso.enviado}


def test_destino_que_no_es_clave_de_grupo_se_enmascara():
    from app.services.envio_avisos import _etiqueta

    assert _etiqueta("whatsapp", "vm:VSHASByR") == "vm:VSHASByR"
    assert _etiqueta("whatsapp", "59170000000") == "grupo-desconocido"
