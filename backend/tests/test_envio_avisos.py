import json
import logging
import smtplib
import uuid

import httpx
import pytest
from sqlalchemy import delete, select, update

from app.core.config import settings
from app.core.db import SessionLocal
from app.integrations.whatsapp import WhatsApp, WhatsAppError
from app.models import Alerta, Aviso, Caso
from app.models.alerta import TipoAlerta
from app.models.base import Alcance, Origen, Rol
from app.models.caso import TipoOrigen
from app.models.escalamiento import EstadoAviso
from app.models.grupo_whatsapp import GrupoWhatsapp
from app.services.envio_avisos import enviar_avisos
from tests.conftest import SmtpFalso, codigo_caso

NUMERO = "120363000000000001@g.us"  # JID of the autoridades group
GRUPO = "autoridades"


@pytest.fixture(autouse=True)
async def _jid_autoridades(grupos_limpios):
    async with SessionLocal() as s:
        await s.execute(
            update(GrupoWhatsapp).where(GrupoWhatsapp.clave == GRUPO).values(jid=NUMERO)
        )
        await s.commit()


@pytest.fixture(autouse=True)
async def _sin_pendientes():
    # Leftovers from other test modules must not inflate this module's counts.
    async with SessionLocal() as s:
        await s.execute(delete(Aviso).where(Aviso.estado == EstadoAviso.pendiente))
        await s.commit()


def _wa(status=200, llamadas=None):
    def handler(request: httpx.Request) -> httpx.Response:
        if llamadas is not None:
            llamadas.append(request)
        return httpx.Response(status, json={})

    return WhatsApp(transport=httpx.MockTransport(handler))


async def _caso(institucion, titulo="Caso aviso") -> Caso:
    async with SessionLocal() as s:
        caso = Caso(
            id=uuid.uuid4(),
            codigo=codigo_caso(),
            tipo_origen=TipoOrigen.acuerdo,
            titulo=titulo,
            estado="acuerdo",
            alcance=Alcance.nacional,
            institucion_propietaria_id=institucion.id,
            origen=Origen.manual,
        )
        s.add(caso)
        await s.commit()
        return caso


async def _avisos(caso, n=1, canal="whatsapp", destino=GRUPO) -> list[uuid.UUID]:
    async with SessionLocal() as s:
        filas = [
            Aviso(
                caso_id=caso.id,
                canal=canal,
                destino=destino,
                asunto=f"SIGC - Aviso {i}" if canal == "email" else None,
                texto=f"Pliego {i} sin respuesta\nVer caso: http://x/casos/{caso.id}",
            )
            for i in range(n)
        ]
        s.add_all(filas)
        await s.commit()
        return [f.id for f in filas]


async def _estados(ids) -> list[Aviso]:
    async with SessionLocal() as s:
        return list(await s.scalars(select(Aviso).where(Aviso.id.in_(ids))))


def _config(monkeypatch, wa=True, smtp=True):
    monkeypatch.setattr(settings, "evolution_api_url", "http://evo.test" if wa else None)
    monkeypatch.setattr(settings, "evolution_instance_name", "sigc")
    monkeypatch.setattr(settings, "evolution_api_key", "k3y")
    monkeypatch.setattr(settings, "smtp_host", "smtp.sigc.test" if smtp else None)
    SmtpFalso.enviados.clear()


async def test_envia_whatsapp_y_correo(institucion, monkeypatch):
    _config(monkeypatch)
    caso = await _caso(institucion)
    ids = await _avisos(caso) + await _avisos(caso, canal="email", destino="a@x.bo")
    llamadas = []
    async with SessionLocal() as s:
        await enviar_avisos(s, whatsapp=_wa(llamadas=llamadas), smtp=SmtpFalso)
    assert len(llamadas) == 1
    r = llamadas[0]
    assert r.url.path == "/message/sendText/sigc" and r.headers["apikey"] == "k3y"
    assert b'"number"' in r.content and NUMERO.encode() in r.content
    assert len(SmtpFalso.enviados) == 1 and SmtpFalso.enviados[0]["To"] == "a@x.bo"
    assert all(a.estado == EstadoAviso.enviado and a.enviado_at for a in await _estados(ids))


async def test_agrupa_por_caso_y_destino(institucion, monkeypatch):
    _config(monkeypatch)
    caso, otro = await _caso(institucion, "Uno"), await _caso(institucion, "Otro")
    ids = await _avisos(caso, n=3)
    ids_otro = await _avisos(otro)
    llamadas = []
    async with SessionLocal() as s:
        await enviar_avisos(s, whatsapp=_wa(llamadas=llamadas), smtp=SmtpFalso)
    assert len(llamadas) == 2
    textos = [json.loads(r.content)["text"] for r in llamadas]
    unido = next(t for t in textos if t.startswith("SIGC — Uno"))
    assert unido.count("Ver caso:") == 1 and unido.endswith(f"/casos/{caso.id}")
    assert all(a.estado == EstadoAviso.enviado for a in await _estados(ids + ids_otro))


async def test_correo_agrupado_asunto(institucion, monkeypatch):
    _config(monkeypatch)
    caso = await _caso(institucion)
    await _avisos(caso, n=2, canal="email", destino="a@x.bo")
    async with SessionLocal() as s:
        await enviar_avisos(s, whatsapp=_wa(), smtp=SmtpFalso)
    assert SmtpFalso.enviados[0]["Subject"] == f"SIGC - 2 avisos del caso {caso.codigo}"


async def test_reintenta_y_marca_error(institucion, monkeypatch):
    _config(monkeypatch)
    caso = await _caso(institucion)
    ids = await _avisos(caso)
    async with SessionLocal() as s:
        from app.core.security import hash_password
        from app.models import Usuario as U

        admin = U(
            email=f"adm-{uuid.uuid4().hex[:6]}@sigc.test",
            nombre="Adm",
            password_hash=hash_password("x"),
            rol=Rol.admin,
            institucion_id=institucion.id,
        )
        s.add(admin)
        await s.commit()
    ultimo = settings.avisos_max_intentos

    async def _esperar():  # the wait between attempts is over (B3-03)
        async with SessionLocal() as s:
            (await s.get(Aviso, ids[0])).no_antes = None
            await s.commit()

    for i in range(1, ultimo):
        async with SessionLocal() as s:
            await enviar_avisos(s, whatsapp=_wa(503), smtp=SmtpFalso)
        (a,) = await _estados(ids)
        assert a.estado == EstadoAviso.pendiente and a.intentos == i
        assert NUMERO not in a.error
        await _esperar()
    async with SessionLocal() as s:
        await enviar_avisos(s, whatsapp=_wa(503), smtp=SmtpFalso)
        (a,) = await _estados(ids)
        assert a.estado == EstadoAviso.error and a.intentos == ultimo
        alerta = await s.scalar(
            select(Alerta).where(Alerta.objeto_id == ids[0], Alerta.tipo == TipoAlerta.escalamiento)
        )
    assert alerta and [d["usuario_id"] for d in alerta.destinatarios] == [str(admin.id)]
    assert NUMERO not in str(alerta.destinatarios)


async def test_no_loguea_numero_completo(institucion, monkeypatch, caplog):
    _config(monkeypatch)
    caso = await _caso(institucion)
    await _avisos(caso)
    await _avisos(caso)
    with caplog.at_level(logging.DEBUG):
        async with SessionLocal() as s:
            await enviar_avisos(s, whatsapp=_wa(), smtp=SmtpFalso)
        async with SessionLocal() as s:
            await enviar_avisos(s, whatsapp=_wa(500), smtp=SmtpFalso)
    assert NUMERO not in caplog.text
    assert "k3y" not in caplog.text
    assert GRUPO in caplog.text


async def test_sin_configuracion_queda_pendiente(institucion, monkeypatch):
    _config(monkeypatch, wa=False, smtp=False)
    caso = await _caso(institucion)
    ids = await _avisos(caso) + await _avisos(caso, canal="email", destino="a@x.bo")
    async with SessionLocal() as s:
        await enviar_avisos(s, smtp=SmtpFalso)
    assert all(a.estado == EstadoAviso.pendiente and a.intentos == 0 for a in await _estados(ids))


async def test_cliente_whatsapp_sin_url_falla(monkeypatch):
    monkeypatch.setattr(settings, "evolution_api_url", None)
    try:
        await WhatsApp().enviar(NUMERO, "hola")
    except WhatsAppError as e:
        assert "no configurado" in str(e)
    else:
        raise AssertionError("debió fallar")


async def test_error_smtp_cuenta_intento(institucion, monkeypatch):
    _config(monkeypatch)

    class Caido(SmtpFalso):
        def send_message(self, msg):
            raise smtplib.SMTPServerDisconnected("x")

    caso = await _caso(institucion)
    ids = await _avisos(caso, canal="email", destino="a@x.bo")
    async with SessionLocal() as s:
        await enviar_avisos(s, smtp=Caido)
    (a,) = await _estados(ids)
    assert a.estado == EstadoAviso.pendiente and a.intentos == 1


async def test_excepcion_inesperada_no_bloquea_otros_grupos(institucion, monkeypatch):
    _config(monkeypatch)
    primero, segundo = await _caso(institucion, "A"), await _caso(institucion, "B")
    ids1 = await _avisos(primero)
    ids2 = await _avisos(segundo)
    (primero_id,) = ids1

    class Roto(WhatsApp):
        enviados = 0

        async def enviar(self, numero, texto):
            if texto.startswith("SIGC — A"):
                raise RuntimeError("boom")
            Roto.enviados += 1

    async with SessionLocal() as s:
        await enviar_avisos(s, whatsapp=Roto(), smtp=SmtpFalso)
    (a,) = await _estados(ids1)
    (b,) = await _estados(ids2)
    assert a.estado == EstadoAviso.pendiente and a.intentos == 1 and a.id == primero_id
    assert b.estado == EstadoAviso.enviado and Roto.enviados == 1


async def test_sin_clave_o_instancia_no_envia(institucion, monkeypatch):
    _config(monkeypatch)
    monkeypatch.setattr(settings, "evolution_api_key", None)
    with pytest.raises(WhatsAppError):
        await WhatsApp().enviar(NUMERO, "hola")
    caso = await _caso(institucion)
    ids = await _avisos(caso)
    async with SessionLocal() as s:
        await enviar_avisos(s, smtp=SmtpFalso)
    assert (await _estados(ids))[0].intentos == 0  # not configured: waits, no attempt spent


async def test_titulo_sin_contactos(institucion, monkeypatch):
    _config(monkeypatch)
    caso = await _caso(institucion, "Bloqueo, llamar a juan@x.bo o 71234567")
    await _avisos(caso)
    llamadas = []
    async with SessionLocal() as s:
        await enviar_avisos(s, whatsapp=_wa(llamadas=llamadas), smtp=SmtpFalso)
    texto = json.loads(llamadas[0].content)["text"]
    assert "juan@x.bo" not in texto and "71234567" not in texto
    assert texto.startswith("SIGC — Bloqueo, llamar a [contacto omitido]")


async def test_titulo_sin_ci(institucion, monkeypatch):  # B2-01
    _config(monkeypatch)
    caso = await _caso(institucion, "Bloqueo de Juan, C.I.: 8567890")
    await _avisos(caso)
    llamadas = []
    async with SessionLocal() as s:
        await enviar_avisos(s, whatsapp=_wa(llamadas=llamadas), smtp=SmtpFalso)
    texto = json.loads(llamadas[0].content)["text"]
    assert "8567890" not in texto and "C.I.: [contacto omitido]" in texto


async def test_whatsapp_largo_se_trunca_con_enlace(institucion, monkeypatch):
    _config(monkeypatch)
    caso = await _caso(institucion)
    async with SessionLocal() as s:
        s.add_all(
            Aviso(
                caso_id=caso.id,
                canal="whatsapp",
                destino=GRUPO,
                texto=f"{'x' * 1500}\nVer caso: http://x/casos/{caso.id}",
            )
            for _ in range(4)
        )
        await s.commit()
    llamadas = []
    async with SessionLocal() as s:
        await enviar_avisos(s, whatsapp=_wa(llamadas=llamadas), smtp=SmtpFalso)
    texto = json.loads(llamadas[0].content)["text"]
    assert len(texto) <= 4000 and texto.endswith(f"Ver caso: http://x/casos/{caso.id}")
