"""B2-01 (rule 3): phones, e-mails and CI numbers written inside a case's free texts reach only
roles with `ver_contactos`; the crisis-room screens never show them, whoever asks."""

import re
import uuid
from datetime import timedelta
from types import SimpleNamespace

import pytest
from sqlalchemy import select

from app.agents import llm
from app.agents.riesgo import rubrica
from app.core.dates import hoy_la_paz
from app.core.db import SessionLocal
from app.models import (
    Acuerdo,
    Alerta,
    Caso,
    Compromiso,
    Demanda,
    Entidad,
    Propuesta,
    Seguimiento,
)
from app.models.alerta import NivelAlerta, TipoAlerta
from app.models.base import Alcance, Origen, Rol
from app.models.caso import TipoOrigen
from app.models.propuesta import EstadoPropuesta
from app.services import notificaciones, reporte_urgente
from tests.conftest import login
from tests.test_bloqueos import mundo  # noqa: F401
from tests.test_sala_bloqueos import _evento, _medios
from tests.test_sala_noticias import _fuente, _nota, _noticia
from tests.test_tablero import _nuevo_caso

TEL, MAIL, CI = "72223333", "dirigente@correo.bo", "8567890"
SUCIO = f"Llamar al dirigente al {TEL}, escribir a {MAIL}, CI {CI} LP."
MARCAS = (TEL, MAIL, CI)
SIN_CONTACTOS = (Rol.autoridad, Rol.consulta, Rol.entidad, Rol.pantalla)
CON_CONTACTOS = (Rol.analista, Rol.admin)
RUTAS = ["/api/casos/{id}", "/api/casos?limit=200", "/api/compromisos"]


def test_quitar_contactos_ci_blanks_cedulas_only_when_asked():
    assert CI in llm.quitar_contactos(SUCIO)  # current callers (notices, SIMAT) keep their output
    limpio = llm.quitar_contactos(SUCIO, ci=True)
    assert all(m not in limpio for m in MARCAS), limpio
    assert llm.quitar_contactos("Bs 1500000 el 2026-03-01, caso SIGC-2026-00031", ci=True) == (
        "Bs 1500000 el 2026-03-01, caso SIGC-2026-00031"
    )


def test_quitar_contactos_de_walks_free_texts_and_keeps_ids():
    uid = "0b6a3a51-7123-4567-8901-a2b3c4d5e6f7"  # a phone-shaped run inside a uuid
    datos = {"id": uid, "municipio_ine": "031002", "texto": SUCIO,
             "puntos": [SUCIO], "caso": {"id": uid, "titulo": SUCIO}, "n": 3}  # fmt: skip
    limpio = llm.quitar_contactos_de(datos)
    assert limpio["id"] == uid and limpio["caso"]["id"] == uid and limpio["n"] == 3
    assert limpio["municipio_ine"] == "031002"
    assert all(m not in str(limpio) for m in MARCAS), limpio
    assert datos["texto"] == SUCIO  # the input (maybe a memoised payload) is never mutated


@pytest.fixture
async def caso_sucio(institucion):
    """A case whose every free text carries a phone, an e-mail and a CI, with a liaison unit."""
    hoy = hoy_la_paz()
    async with SessionLocal() as s:
        unidad = Entidad(nombre=f"Unidad {uuid.uuid4().hex[:6]}", nivel=Alcance.nacional,
                         origen=Origen.manual, padre_id=institucion.id)  # fmt: skip
        s.add(unidad)
        await s.flush()
        caso = _nuevo_caso(institucion.id, TipoOrigen.pliego, "en_atencion")
        caso.titulo, caso.descripcion, caso.detalle = f"Bloqueo {TEL}", SUCIO, SUCIO
        caso.arbol_causas = {
            "problema": SUCIO,
            "causas": [{"texto": SUCIO, "tipo": "inmediata", "cita": SUCIO}],
        }
        s.add(caso)
        await s.flush()
        s.add(Demanda(caso_id=caso.id, numero=1, texto=SUCIO, entidad_responsable_id=unidad.id,
                      plazo=hoy + timedelta(days=1), origen=Origen.manual))  # fmt: skip
        acuerdo = Acuerdo(caso_id=caso.id, lugar=SUCIO, origen=Origen.manual)
        s.add(acuerdo)
        await s.flush()
        s.add(Compromiso(acuerdo_id=acuerdo.id, texto=SUCIO, entidad_responsable_id=unidad.id,
                         fecha_limite=hoy - timedelta(days=2), origen=Origen.manual))  # fmt: skip
        s.add(Seguimiento(caso_id=caso.id, fecha=hoy, situacion=SUCIO, fuente=SUCIO,
                          origen=Origen.manual))  # fmt: skip
        puntos = dict.fromkeys(rubrica.FACTORES)
        puntos.update(medida_presion=3, actor=2)
        p = Propuesta(
            agente="riesgo", objeto_tipo="riesgo_caso", objeto_id=caso.id,
            version_prompt="prompt_v1", estado=EstadoPropuesta.aprobada,
            contenido={"puntos": puntos, "razones": dict.fromkeys(rubrica.FACTORES, SUCIO),
                       "evidencias": dict.fromkeys(rubrica.FACTORES, SUCIO),
                       "calculo": {"puntaje": 62, "nivel": "alto", "provisional": False}},
        )  # fmt: skip
        s.add(p)
        await s.flush()
        k = await s.get(Caso, caso.id)
        k.riesgo_propuesta_id, k.riesgo_estado, k.riesgo_nivel = p.id, "validado", "alto"
        await s.commit()
        return caso, unidad


async def _como(client, make_user, rol, unidad):
    extra = {"entidad_id": unidad.id} if rol == Rol.entidad else {}
    await login(client, (await make_user(rol, **extra)).email)


def _fuera(texto: str):
    hay = [m for m in MARCAS if m in texto]
    assert not hay, f"{hay} visible in: {texto[:4000]}"


@pytest.mark.parametrize("rol", SIN_CONTACTOS)
@pytest.mark.parametrize("ruta", RUTAS)
async def test_roles_without_ver_contactos_get_the_texts_blanked(
    client, make_user, caso_sucio, rol, ruta
):
    caso, unidad = caso_sucio
    await _como(client, make_user, rol, unidad)
    r = await client.get(ruta.format(id=caso.id))
    if rol == Rol.pantalla:  # B2-02: the TV login reads only the crisis-room allowlist
        assert r.status_code == 403, r.text
    else:
        assert r.status_code == 200, r.text
        assert caso.codigo in r.text  # the case is there, only its contacts are not
    _fuera(r.text)


@pytest.mark.parametrize("rol", CON_CONTACTOS)
@pytest.mark.parametrize("ruta", RUTAS)
async def test_analyst_and_admin_keep_the_full_texts(client, make_user, caso_sucio, rol, ruta):
    caso, unidad = caso_sucio
    await _como(client, make_user, rol, unidad)
    r = await client.get(ruta.format(id=caso.id))
    assert r.status_code == 200, r.text
    assert all(m in r.text for m in MARCAS)


async def test_ficha_fields_blanked_for_the_authority(client, make_user, caso_sucio):
    caso, unidad = caso_sucio
    await _como(client, make_user, Rol.autoridad, unidad)
    f = (await client.get(f"/api/casos/{caso.id}")).json()
    campos = [
        f["titulo"], f["descripcion"], f["detalle"], f["demandas"][0]["texto"],
        f["acuerdos"][0]["lugar"], f["acuerdos"][0]["compromisos"][0]["texto"],
        f["seguimientos"][0]["situacion"], f["seguimientos"][0]["fuente"],
        f["riesgo"]["razones"][0]["texto"], f["riesgo"]["razones"][0]["cita"],
        f["arbol_causas"]["problema"],
    ]  # fmt: skip
    assert all("[contacto omitido]" in c for c in campos), campos


@pytest.mark.parametrize("rol", (*SIN_CONTACTOS, *CON_CONTACTOS))
@pytest.mark.parametrize("ruta", ["/api/sala/caso/{id}", "/api/sala/plazos"])
async def test_crisis_room_never_shows_contacts(client, make_user, caso_sucio, rol, ruta):
    caso, unidad = caso_sucio
    await _como(client, make_user, rol, unidad)
    r = await client.get(ruta.format(id=caso.id))
    assert r.status_code == 200, r.text  # every role reads the room, pantalla included
    assert caso.codigo in r.text
    _fuera(r.text)


@pytest.mark.parametrize("ruta", ["/api/urgente", "/api/urgente/tablero"])
async def test_hoy_blanks_texts_for_the_authority(client, make_user, caso_sucio, ruta):
    caso, unidad = caso_sucio
    await _como(client, make_user, Rol.analista, unidad)
    assert TEL in (await client.get(ruta)).text  # control: the case is on Hoy
    await _como(client, make_user, Rol.autoridad, unidad)
    r = await client.get(ruta)
    assert r.status_code == 200 and caso.codigo in r.text, r.text
    _fuera(r.text)


async def test_daily_report_list_has_no_contacts(caso_sucio, institucion):
    caso, _ = caso_sucio
    async with SessionLocal() as s:
        lista = await reporte_urgente._lista(s, institucion.id)
    assert caso.codigo in str(lista)
    _fuera(str(lista))


@pytest.mark.parametrize("rol", (Rol.autoridad, Rol.entidad, Rol.analista))
async def test_alert_texts_follow_ver_contactos(client, make_user, caso_sucio, rol):
    caso, unidad = caso_sucio
    extra = {"entidad_id": unidad.id} if rol == Rol.entidad else {}
    user = await make_user(rol, **extra)
    async with SessionLocal() as s:
        demanda = await s.scalar(select(Demanda.id).where(Demanda.caso_id == caso.id))
        s.add(Alerta(tipo=TipoAlerta.por_vencer, nivel=NivelAlerta.info, objeto_tipo="demanda",
                     objeto_id=demanda, destinatarios=[{"usuario_id": str(user.id)}]))  # fmt: skip
        await s.commit()
    await login(client, user.email)
    r = await client.get("/api/alertas")
    assert r.status_code == 200 and caso.codigo in r.text, r.text
    if rol == Rol.analista:
        assert all(m in r.text for m in MARCAS)
    else:
        _fuera(r.text)


async def test_blockade_case_description(client, make_user, caso_sucio, institucion, mundo):  # noqa: F811
    """The case description inside a blockade: blanked off ver_contactos, always in the room."""
    caso, unidad = caso_sucio
    ev = await _evento(institucion, mundo, caso_id=caso.id)
    await _como(client, make_user, Rol.analista, unidad)
    control = (await client.get(f"/api/bloqueos/{ev}")).text
    assert all(m in control for m in MARCAS), control
    sala_ = (await client.get("/api/sala/bloqueos")).text
    assert ev in sala_
    _fuera(sala_)  # the room: whoever asks
    for rol in (Rol.autoridad, Rol.consulta, Rol.pantalla):
        await _como(client, make_user, rol, unidad)
        for ruta in (f"/api/bloqueos/{ev}", "/api/bloqueos", "/api/sala/bloqueos"):
            r = await client.get(ruta)
            if rol == Rol.pantalla and ruta == f"/api/bloqueos/{ev}":  # B2-02: not on its list
                assert r.status_code == 403, (ruta, r.text)
            else:
                assert r.status_code == 200 and ev in r.text, (ruta, r.text)
            _fuera(r.text)


async def test_room_press_never_shows_contacts(client, make_user, institucion, mundo):  # noqa: F811
    fid, medio = await _fuente()
    pid = str(uuid.uuid4())
    nid = await _noticia(fid, pid, cuerpo=SUCIO)
    nota = _nota(nid, medio, 9, cita=SUCIO) | {"titulo": SUCIO}
    agente, objeto, contenido = _medios(mundo["ine"], [nota], resumen=SUCIO)
    async with SessionLocal() as s:
        contenido["institucion_id"] = str(institucion.id)
        s.add(Propuesta(id=uuid.UUID(pid), agente=agente, objeto_tipo=objeto, estado="pendiente",
                        contenido=contenido))  # fmt: skip
        await s.commit()
    await login(client, (await make_user(Rol.analista)).email)
    for ruta in ("/api/sala/noticias", f"/api/sala/noticias/{nid}", "/api/sala/bloqueos"):
        r = await client.get(ruta)
        assert r.status_code == 200 and (pid in r.text or nid in r.text), (ruta, r.text)
        _fuera(r.text)


@pytest.mark.parametrize("texto", [
    "Marcha de 200000 personas", "120000 hectáreas", "Monto 1500000 Bs.", "HR 0012345/2026",
    "NUR 2026001234", "Resolución 123456", "Código INE 020101", "km 1234567", "fecha 11112026",
    "Bs 2500000", "Bs 7500000 para el puente", "2500000 bolivianos", "Bs. 3.500.000",
    "2.500.000 de bolivianos", "2500000 de dólares", "7500000 USD", "7.500.000 $us",
    "Pide 3500000 usd al Gobierno",
    "Bs 1500000 el 2026-03-01, caso SIGC-2026-00031",
])  # fmt: skip
def test_ci_rule_keeps_bare_numbers_and_amounts(texto):
    """Álvaro's ruling via the coordinator (11/11): a CI is blanked only when it is labelled."""
    assert llm.quitar_contactos(texto, ci=True) == texto


@pytest.mark.parametrize("texto", [
    "CI 4567890 LP", "C.I.: 4567890", "cédula 4567890-1B", "carnet 4567890", "C.I. 4567890 LP",
    "CI Nº 4567890", "Cédula de identidad 4567890 CB", "4567890 LP", "4567890-1B",
    "carnet 8567890", "CI Nº 8567890", "C.I.: 18567890",
])  # fmt: skip
def test_ci_rule_blanks_labelled_cedulas_with_their_suffix(texto):
    limpio = llm.quitar_contactos(texto, ci=True)
    assert "567890" not in limpio and "[contacto omitido]" in limpio, limpio
    assert not re.search(r"\b(?:LP|CB|1B)\b", limpio), limpio


async def test_manual_priority_response_blanks_risk_citations(client, make_user, caso_sucio):
    caso, unidad = caso_sucio
    await _como(client, make_user, Rol.autoridad, unidad)
    body = {"riesgo": 0.8, "motivo": "Bloqueo anunciado para el lunes"}
    r = await client.patch(f"/api/casos/{caso.id}/prioridad", json=body)
    assert r.status_code == 200, r.text
    assert r.json()["razones"], r.text  # the citations are there, blanked
    _fuera(r.text)


def test_draft_review_mail_drops_a_labelled_ci():
    caso = SimpleNamespace(id=uuid.uuid4(), codigo="SIGC-2026-00001", titulo="Bloqueo")
    msg = notificaciones._mensaje_borrador_revisado(
        {"caso": caso},
        {"email": "e@x.bo", "nombre": "E", "resultado": "parcial",
         "falta": ["Citar al dirigente, CI 8567890 LP"]},
    )  # fmt: skip
    assert "8567890" not in msg.get_content()


@pytest.mark.parametrize("rol", (Rol.autoridad, Rol.consulta, Rol.entidad, Rol.analista))
async def test_semaforo_case_titles_follow_ver_contactos(client, make_user, caso_sucio, rol):
    caso, unidad = caso_sucio  # no municipio: the case is listed under sin_municipio
    await _como(client, make_user, rol, unidad)
    r = await client.get("/api/mapa/semaforo")
    assert r.status_code == 200 and caso.codigo in r.text, r.text
    if rol == Rol.analista:
        assert TEL in r.text
    else:
        _fuera(r.text)


# Path params the dirty fixture can fill; any other GET route is skipped (listed in the report).
_LLENABLES = {"caso_id", "demanda_id", "compromiso_id", "unidad_id", "evento_id"}


def _rutas_get():
    from fastapi.routing import APIRoute  # noqa: PLC0415

    from app.main import app  # noqa: PLC0415

    return sorted(r.path for r in app.routes if isinstance(r, APIRoute) and "GET" in r.methods)


@pytest.mark.parametrize("rol", (Rol.autoridad, Rol.consulta, Rol.entidad))
async def test_no_get_route_leaks_contacts(client, make_user, caso_sucio, institucion, mundo, rol):  # noqa: F811
    """Guard against an unwrapped endpoint: every GET route, as each role without ver_contactos,
    on the dirty fixture; a 200 body must carry none of the seeded phone, e-mail or CI."""
    caso, unidad = caso_sucio
    ev = await _evento(institucion, mundo, caso_id=caso.id)
    async with SessionLocal() as s:
        demanda = await s.scalar(select(Demanda.id).where(Demanda.caso_id == caso.id))
        compromiso = await s.scalar(
            select(Compromiso.id).join(Acuerdo).where(Acuerdo.caso_id == caso.id)
        )
    valores = {"caso_id": caso.id, "demanda_id": demanda, "compromiso_id": compromiso,
               "unidad_id": unidad.id, "evento_id": ev}  # fmt: skip
    await _como(client, make_user, rol, unidad)
    vistas, fugas = 0, []
    for ruta in _rutas_get():
        params = set(re.findall(r"{(\w+)}", ruta))
        if not params <= _LLENABLES:
            continue
        r = await client.get(ruta.format(**{k: valores[k] for k in params}))
        if r.status_code == 200:
            vistas += 1
            if any(m in r.text for m in MARCAS):
                fugas.append(ruta)
    assert not fugas, fugas
    assert vistas > 20, vistas  # the sweep really reached the case's screens
