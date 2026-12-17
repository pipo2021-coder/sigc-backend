import json
import logging
import uuid

import httpx
import pytest
from sqlalchemy import update

from app.core.db import SessionLocal
from app.integrations.whatsapp import WhatsApp
from app.models import Cargo, Entidad
from app.models.alerta import TipoAlerta
from app.models.base import Alcance, Origen
from app.models.grupo_whatsapp import GrupoWhatsapp
from app.services.grupos_whatsapp import claves_para, enviar_a_grupos

AGUA = "VICEMINISTERIO DE SEGURIDAD HIDRICA, AGUA, SANEAMIENTO BASICO Y RIEGO"


async def _arbol(session):
    """Ministry → viceministerio de agua → dirección → unidad interna, plus a loose cargo."""
    inst = Entidad(
        nombre=f"Inst {uuid.uuid4().hex[:6]}", nivel=Alcance.nacional, origen=Origen.manual
    )
    session.add(inst)
    await session.flush()
    vice = Cargo(nombre="V", unidad=AGUA, nivel="viceministerio", institucion_id=inst.id)
    session.add(vice)
    await session.flush()
    direccion = Cargo(nombre="D", unidad="DIRECCION X", nivel="direccion",
                      superior_id=vice.id, institucion_id=inst.id)  # fmt: skip
    suelto = Cargo(nombre="S", unidad="UNIDAD SUELTA", nivel="direccion", institucion_id=inst.id)
    session.add_all([direccion, suelto])
    await session.flush()
    return inst, vice, direccion, suelto


async def _entidad(session, inst, sigla, tutor=None):
    e = Entidad(nombre=f"Ent {sigla}", sigla=sigla, nivel=Alcance.nacional, origen=Origen.manual,
                padre_id=inst.id, cargo_tutor_id=tutor)  # fmt: skip
    session.add(e)
    await session.flush()
    return e


async def test_desconcentrada_va_a_su_grupo():
    async with SessionLocal() as s:
        inst, *_ = await _arbol(s)
        e = await _entidad(s, inst, "SENAVEX")
        assert await claves_para(s, entidad_id=e.id) == ["autoridades", "ent:SENAVEX", "analistas"]


async def test_sigla_con_guion_o_espacio_es_la_misma():
    async with SessionLocal() as s:
        inst, *_ = await _arbol(s)
        e = await _entidad(s, inst, "IPD-PACU")
        assert "ent:IPD PACU" in await claves_para(s, entidad_id=e.id)


async def test_emapa():
    async with SessionLocal() as s:
        inst, *_ = await _arbol(s)
        e = await _entidad(s, inst, "EMAPA")
        assert "ent:EMAPA" in await claves_para(s, entidad_id=e.id)


async def test_descentralizada_va_al_viceministerio_de_su_tutor():
    async with SessionLocal() as s:
        inst, vice, *_ = await _arbol(s)
        e = await _entidad(s, inst, "EPSAS", tutor=vice.id)
        assert await claves_para(s, entidad_id=e.id) == ["autoridades", "vm:VSHASByR", "analistas"]


async def test_unidad_interna_sube_hasta_su_viceministerio():
    async with SessionLocal() as s:
        _, _, direccion, _ = await _arbol(s)
        assert await claves_para(s, cargo_id=direccion.id) == [
            "autoridades",
            "vm:VSHASByR",
            "analistas",
        ]


async def test_sin_ancestro_solo_autoridades():
    async with SessionLocal() as s:
        _, _, _, suelto = await _arbol(s)
        assert await claves_para(s, cargo_id=suelto.id) == ["autoridades", "analistas"]
        assert await claves_para(s) == ["autoridades", "analistas"]


async def test_alerta_de_sistema_agrega_admin():
    async with SessionLocal() as s:
        assert "admin" in await claves_para(s, tipo_alerta=TipoAlerta.integracion_caida)
        assert "admin" not in await claves_para(s, tipo_alerta=TipoAlerta.vencido)


def _evolution(rechaza: str | None = None):
    enviados: list[dict] = []

    def handler(req: httpx.Request) -> httpx.Response:
        cuerpo = json.loads(req.content)
        if rechaza and cuerpo["number"] == rechaza:
            return httpx.Response(500)
        enviados.append(cuerpo)
        return httpx.Response(200, json={})

    return WhatsApp(transport=httpx.MockTransport(handler)), enviados


async def _jids(**jids):
    async with SessionLocal() as s:
        for clave, jid in jids.items():
            await s.execute(
                update(GrupoWhatsapp)
                .where(GrupoWhatsapp.clave == clave.replace("_", ":"))
                .values(jid=jid)
            )
        await s.commit()


@pytest.mark.usefixtures("grupos_limpios")
async def test_enviar_omite_sin_jid_y_sigue_con_los_demas(caplog):
    await _jids(autoridades="a@g.us", ent_SENAVEX="s@g.us")
    wa, enviados = _evolution()
    async with SessionLocal() as s:
        with caplog.at_level(logging.WARNING):
            n = await enviar_a_grupos(s, ["autoridades", "ent:IBMETRO", "ent:SENAVEX"], "hola", wa)
    assert n == 2
    assert [e["number"] for e in enviados] == ["a@g.us", "s@g.us"]
    assert "ent:IBMETRO" in caplog.text


@pytest.mark.usefixtures("grupos_limpios")
async def test_un_grupo_que_falla_no_corta_a_los_demas():
    await _jids(autoridades="a@g.us", ent_SENAVEX="s@g.us")
    wa, enviados = _evolution(rechaza="a@g.us")
    async with SessionLocal() as s:
        n = await enviar_a_grupos(s, ["autoridades", "ent:SENAVEX"], "hola", wa)
    assert n == 1
    assert [e["number"] for e in enviados] == ["s@g.us"]


@pytest.mark.usefixtures("grupos_limpios")
async def test_texto_largo_se_corta_conservando_ver():
    await _jids(autoridades="a@g.us")
    wa, enviados = _evolution()
    texto = "x" * 5000 + "\nVer: https://sigc.test/casos/1"
    async with SessionLocal() as s:
        await enviar_a_grupos(s, ["autoridades"], texto, wa)
    enviado = enviados[0]["text"]
    assert len(enviado) <= 4000
    assert enviado.endswith("Ver: https://sigc.test/casos/1")


async def test_unidad_interna_como_entidad_sube_a_su_viceministerio():
    """CÓDICE office unit (an Entidad linked to its cargo by oficina id) reaches its vm."""
    async with SessionLocal() as s:
        inst, vice, direccion, _ = await _arbol(s)
        oficina = 910000 + uuid.uuid4().int % 10000
        direccion.codice_v2_oficina_id = oficina
        unidad = Entidad(nombre=f"Unidad {oficina}", nivel=Alcance.nacional, origen=Origen.manual,
                         padre_id=inst.id, codice_v2_oficina_id=oficina)  # fmt: skip
        s.add(unidad)
        await s.flush()
        claves = await claves_para(s, entidad_id=unidad.id)
        assert claves == ["autoridades", "vm:VSHASByR", "analistas"]


@pytest.mark.usefixtures("grupos_limpios")
async def test_wa_sin_jid_no_crea_filas_de_aviso():
    from app.services.avisos import _avisos_grupo

    async with SessionLocal() as s:
        assert await _avisos_grupo(s, uuid.uuid4(), "hola") == []


async def test_crear_grupo_sin_id_en_la_respuesta_falla_limpio():
    import httpx

    from app.integrations.whatsapp import WhatsApp, WhatsAppError

    wa = WhatsApp(transport=httpx.MockTransport(lambda r: httpx.Response(200, text="ok")))
    with pytest.raises(WhatsAppError):
        await wa.crear_grupo("X", ["1"])


@pytest.mark.usefixtures("grupos_limpios")
async def test_crear_reconcilia_con_un_grupo_ya_existente_en_evolution():
    from scripts.grupos_whatsapp import crear_grupos

    llamadas = []

    def handler(req):
        llamadas.append(req.url.path)
        if "fetchAllGroups" in req.url.path:
            return httpx.Response(
                200, json=[{"id": "ya@g.us", "subject": "SIGC · Administradores"}]
            )
        return httpx.Response(200, json={"id": "nuevo@g.us"})

    async with SessionLocal() as s:
        admin = await s.scalar(
            __import__("sqlalchemy").select(GrupoWhatsapp).where(GrupoWhatsapp.clave == "admin")
        )
        admin.nombre = "SIGC · Administradores"
        otros = (
            await s.scalars(
                __import__("sqlalchemy").select(GrupoWhatsapp).where(GrupoWhatsapp.clave != "admin")
            )
        ).all()
        for o in otros:
            o.jid = f"{o.clave}@g.us"
        await s.flush()
        await crear_grupos(s, WhatsApp(transport=httpx.MockTransport(handler)), "1", False, pausa=0)
        assert admin.jid == "ya@g.us"
        assert not any("group/create" in p for p in llamadas)
        await s.rollback()
