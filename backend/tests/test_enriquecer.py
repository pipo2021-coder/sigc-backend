import errno
import hashlib
import io

import pytest
from PIL import Image
from pydantic import ValidationError
from sqlalchemy import delete, select, text, update

from app.agents import llm
from app.agents.detector import enriquecer as mod
from app.agents.detector.agent import VERSIONES_VIGENTES
from app.agents.detector.enriquecer import enriquecer
from app.agents.detector.schema import ParaInvestigar, Puntos, PuntosV4, PuntosV5
from app.agents.investigador import agent as investigador
from app.core.config import settings
from app.core.db import SessionLocal
from app.models import Caso, Conocimiento, Demanda, Documento, Propuesta, StagingCodiceDocumento
from app.models.base import Rol
from app.models.propuesta import EstadoPropuesta
from app.services import aprobacion_automatica
from app.services import conocimiento as memoria
from app.services.texto_documento import ExtraccionFallida, TextoExtraido
from tests.conftest import login
from tests.test_carga_codice import duena  # noqa: F401 (fixture)
from tests.test_derivacion import destinos  # noqa: F401 (fixture)

pytestmark = pytest.mark.usefixtures("sin_aplicacion_automatica")  # the analyst's review
INTENTAR = aprobacion_automatica.intentar  # the real one, before the fixture switches it off

TRES = {
    "puntos": [{"texto": f"Punto {i}", "plazo": None} for i in range(3)],
    "confianza": 0.8,
}


def _png() -> bytes:
    b = io.BytesIO()
    Image.new("L", (200, 100), 251).save(b, "PNG")
    return b.getvalue()


SHA = hashlib.sha256(_png()).hexdigest()


class Lector:
    def __init__(self, error=None):
        self.error = error

    def leer(self, sub, nombre):
        if self.error:
            raise self.error
        return _png()

    def leer_adjunto(self, a):
        return self.leer(a["sub_directorio"], a["nombre_archivo"])


class Codice:
    def __init__(self, adjuntos=1):
        self.n = adjuntos

    def hdr(self, fuente, nur):
        return "Texto de la HDR"

    def adjuntos(self, fuente, id_documento, interno=False):
        return [
            {"id": i, "sub_directorio": "2026_01", "nombre_archivo": f"a{i}.png", "extension": "x"}
            for i in range(self.n)
        ]


def _llm(textos=None, antes=None):
    async def completar(sistema, texto, esquema, *, contexto=None, **kw):
        if esquema is ParaInvestigar:  # nothing to research: these tests are about the points
            return llm.Resultado(ParaInvestigar(), 1, 0)
        if textos is not None:
            textos.append(texto)
        if antes:
            await antes()
        return llm.Resultado(esquema.model_validate(TRES), 1, 100)

    return completar


@pytest.fixture(autouse=True)
async def limpio(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "documentos_dir", str(tmp_path))
    ocr = TextoExtraido("Texto del escaneo", "ocr", 1, False)

    async def texto(session, doc):
        doc.texto_extraido = ocr.texto  # like the real texto_de
        return ocr

    monkeypatch.setattr(mod, "texto_de", texto)

    async def borrar():
        async with SessionLocal() as s:
            await s.execute(delete(Propuesta).where(Propuesta.objeto_tipo == "caso_codice"))
            await s.execute(delete(StagingCodiceDocumento))
            await s.execute(delete(Documento).where(Documento.sha256 == SHA))
            await s.commit()

    await borrar()
    yield
    await borrar()


@pytest.fixture(autouse=True)  # no test here touches the real integration alert
def fallas(monkeypatch):
    llamadas = []

    async def falla(session, integracion, detalle, tarea=None):
        llamadas.append(("falla", integracion))

    async def exito(session, integracion, tarea=None):
        llamadas.append(("exito", integracion))

    monkeypatch.setattr(mod, "registrar_falla", falla)
    monkeypatch.setattr(mod, "registrar_exito", exito)
    return llamadas


async def _crear(tipo="pliego", puntos=(), fuente="codice2", n=77):
    payload = {"id": n, "nur": "N1", "referencia": "Pliego"}
    async with SessionLocal() as s:
        fila = StagingCodiceDocumento(
            archivo=fuente, id_fuente=str(n), payload=payload, hash_registro="h" * 64
        )
        s.add(fila)
        await s.flush()
        p = Propuesta(
            agente="detector", version_prompt=VERSIONES_VIGENTES[0], objeto_tipo="caso_codice",
            objeto_id=fila.id, justificacion="x", estado=EstadoPropuesta.pendiente,
            contenido={
                "fuente": fuente, "nur": "N1", "fecha": "2026-03-01", "referencia": "Pliego",
                "deteccion": {"tipo": tipo, "puntos": list(puntos)}, "revision": [],
            },
        )  # fmt: skip
        s.add(p)
        await s.commit()
        return p.id


async def _get(pid):
    async with SessionLocal() as s:
        return await s.scalar(
            select(Propuesta).where(Propuesta.id == pid).execution_options(populate_existing=True)
        )


async def _run(**kw):
    kw.setdefault("completar", _llm())
    kw.setdefault("lector", Lector())
    kw.setdefault("codice", Codice())
    async with SessionLocal() as s:
        return await enriquecer(s, **kw)


async def test_enriquece_y_no_repite():
    pid = await _crear()
    r = await _run()
    assert r["enriquecidas"] == 1
    c = (await _get(pid)).contenido
    assert len(c["deteccion"]["puntos"]) == 3
    assert len(c["escaneo"]["documento_ids"]) == 1
    async with SessionLocal() as s:
        assert await s.scalar(select(Documento.id).where(Documento.sha256 == SHA))
    r2 = await _run()
    assert r2["enriquecidas"] == 0


async def test_anterior_case_is_enriched_but_does_not_open(monkeypatch):
    """Spec decision 6: a CÓDICE case waiting from before automatic mode stays for a person."""
    monkeypatch.setattr(aprobacion_automatica, "intentar", INTENTAR)
    pid = await _crear()
    async with SessionLocal() as s:
        await s.execute(
            update(Propuesta)
            .where(Propuesta.id == pid)
            .values(contenido=Propuesta.contenido.op("||")(text("""'{"anterior": true}'::jsonb""")))
        )
        await s.commit()
    assert (await _run())["enriquecidas"] == 1
    p = await _get(pid)
    assert p.estado == EstadoPropuesta.pendiente and not p.aprobada_por_sistema
    assert "fallo_aplicar" not in p.contenido["revision"] and p.contenido["anterior"] is True


async def test_aprobada_mientras_corre_queda_intacta():
    pid = await _crear()

    async def aprobar():
        async with SessionLocal() as s:
            await s.execute(
                update(Propuesta).where(Propuesta.id == pid).values(estado=EstadoPropuesta.aprobada)
            )
            await s.commit()

    await _run(completar=_llm(antes=aprobar))
    c = (await _get(pid)).contenido
    assert "escaneo" not in c and c["deteccion"]["puntos"] == []


async def test_error_transitorio_deja_la_propuesta():
    pid = await _crear()
    r = await _run(lector=Lector(OSError("caído")))
    assert "escaneo" not in (await _get(pid)).contenido
    assert r["fallidos"] == 1


async def test_sin_adjuntos():
    pid = await _crear()
    r = await _run(codice=Codice(0))
    assert r["sin_adjunto"] == 1
    assert (await _get(pid)).contenido["escaneo"]["documento_ids"] == []


async def test_telefono_del_ocr_llega_al_llm(monkeypatch):
    async def texto(session, doc):
        return TextoExtraido("Llamar al 71234567 hoy", "ocr", 1, False)

    monkeypatch.setattr(mod, "texto_de", texto)
    await _crear()
    textos = []
    await _run(completar=_llm(textos))
    assert textos and "71234567" in textos[0] and "Texto de la HDR" in textos[0]


async def test_truncado_marca_revision(monkeypatch):
    async def texto(session, doc):
        return TextoExtraido("x", "ocr", 9, True)

    monkeypatch.setattr(mod, "texto_de", texto)
    pid = await _crear()
    await _run()
    assert "escaneo_truncado" in (await _get(pid)).contenido["revision"]


async def test_manual_se_ignora_y_truncado_no_reemplaza_con_menos_puntos(monkeypatch):
    await _crear(fuente="manual")
    assert (await _run())["enriquecidas"] == 0

    async def texto(session, doc):
        return TextoExtraido("x", "ocr", 9, True)

    monkeypatch.setattr(mod, "texto_de", texto)
    pid = await _crear(puntos=[{"texto": str(i), "plazo": None} for i in range(5)])
    await _run()
    assert len((await _get(pid)).contenido["deteccion"]["puntos"]) == 5


async def test_escaneo_reemplaza_el_punto_generico_aunque_traiga_uno():
    # The HDR only said the points were in an attached acta (prompt_v3 placeholder point).
    generico = {"texto": "Atender los puntos planteados en el acta", "plazo": None}
    pid = await _crear(puntos=[generico])
    async with SessionLocal() as s:
        p = await s.get(Propuesta, pid)
        p.contenido = {
            **p.contenido,
            "deteccion": {**p.contenido["deteccion"], "faltantes": ["organizacion", "puntos"]},
        }
        await s.commit()

    async def uno(sistema, texto, esquema, *, contexto=None):
        real = {
            "puntos": [{"texto": "Considerar acciones de reactivación"}],
            "confianza": 0.6, "faltantes": ["organizacion"],
        }  # fmt: skip
        return llm.Resultado(esquema.model_validate(real), 1, 100)

    await _run(completar=uno)
    d = (await _get(pid)).contenido["deteccion"]
    assert [x["texto"] for x in d["puntos"]] == ["Considerar acciones de reactivación"]
    assert d["faltantes"] == ["organizacion"]


def test_puntos_rechaza_mas_de_50():
    with pytest.raises(ValidationError):
        Puntos(puntos=[{"texto": "x"}] * 51, confianza=0.5)


async def test_salida_invalida_del_llm_pasa_a_revision():
    async def invalido(sistema, texto, esquema, *, contexto=None):
        return llm.Resultado(None, 2, 10, "no validó")

    pid = await _crear()
    await _run(completar=invalido)
    p = await _get(pid)
    assert p.estado == EstadoPropuesta.requiere_revision
    assert p.contenido["escaneo"]["error"] == "SalidaInvalida"
    assert "escaneo_error" in p.contenido["revision"]
    assert (await _run())["fallidos"] == 0  # no longer a candidate


async def test_formato_no_admitido_pasa_a_revision():
    class Malo(Lector):
        def leer(self, sub, nombre):
            return b"MZ\x90\x00"

    pid = await _crear()
    await _run(lector=Malo())
    p = await _get(pid)
    assert p.estado == EstadoPropuesta.requiere_revision
    assert p.contenido["escaneo"]["error"] == "ValueError"


async def test_escaneos_inaccesibles_no_cortan_la_corrida(fallas):
    class PorDocumento(Codice):
        def adjuntos(self, fuente, id_documento, interno=False):
            return super().adjuntos(fuente, id_documento, interno) if id_documento == 1 else []

    llamadas = []
    a, b = await _crear(n=1), await _crear(n=2)
    r = await _run(
        lector=Lector(ConnectionResetError("caído")), codice=PorDocumento(),
        completar=_llm(llamadas),
    )  # fmt: skip
    assert "abortado" not in r and r["fallidos"] == 1 and r["sin_adjunto"] == 1 and not llamadas
    caida = (await _get(a)).contenido
    # Retried next run: no `escaneo` yet, but the analyst is told.
    assert "escaneo" not in caida and caida["aviso_escaneo"] == "No se pudo leer el escaneo"
    assert "escaneo" in (await _get(b)).contenido
    assert fallas == [("falla", "escaneos")]
    # The next run reads it and withdraws the notice and the alert.
    await _run()
    assert "aviso_escaneo" not in (await _get(a)).contenido
    assert fallas[-1] == ("exito", "escaneos")


async def test_ocr_vacio_no_llama_al_llm(monkeypatch):
    async def texto(session, doc):
        return TextoExtraido("  \n ", "ocr", 1, False)

    monkeypatch.setattr(mod, "texto_de", texto)
    llamadas = []
    pid = await _crear()
    await _run(completar=_llm(llamadas))
    c = (await _get(pid)).contenido
    assert not llamadas and c["escaneo"]["vacio"] and "escaneo_vacio" in c["revision"]


async def test_error_permanente_deja_documentos_confirmados():
    async def invalido(sistema, texto, esquema, *, contexto=None):
        return llm.Resultado(None, 2, 10, "no validó")

    pid = await _crear()
    await _run(completar=invalido)
    ids = (await _get(pid)).contenido["escaneo"]["documento_ids"]
    assert len(ids) == 1
    async with SessionLocal() as s:
        doc = await s.get(Documento, ids[0])
        assert doc is not None and doc.texto_extraido


@pytest.mark.parametrize("error", [FileNotFoundError("llave"), RuntimeError("hostkey")])
async def test_fallo_al_abrir_escaneos_avisa_y_sigue(monkeypatch, fallas, error):
    aperturas = []

    def abrir(*a, **k):
        aperturas.append(1)
        raise error

    monkeypatch.setattr(mod, "lector_para", abrir)
    llamadas = []
    a, b = await _crear(n=1), await _crear(n=2)
    r = await _run(lector=None, completar=_llm(llamadas))
    assert "abortado" not in r and not llamadas and len(aperturas) == 1
    for pid in (a, b):
        c = (await _get(pid)).contenido
        assert "escaneo" not in c and c["aviso_escaneo"] == "No se pudo leer el escaneo"
    assert fallas == [("falla", "escaneos")]


async def test_fallo_al_abrir_codice_aborta(monkeypatch):
    def abrir(fuente):
        raise RuntimeError("sin red")

    monkeypatch.setattr(mod, "connect_codice", abrir)
    pid = await _crear()
    r = await _run(codice=None)
    assert r["abortado"] == 1
    assert "escaneo" not in (await _get(pid)).contenido


async def test_fallo_de_extraccion_es_permanente(monkeypatch):
    async def malo(session, doc):
        raise ExtraccionFallida("tesseract falló")

    monkeypatch.setattr(mod, "texto_de", malo)
    pid = await _crear()
    r = await _run()
    p = await _get(pid)
    assert p.estado == EstadoPropuesta.requiere_revision and "abortado" not in r
    assert p.contenido["escaneo"]["error"] == "ExtraccionFallida"


async def test_permiso_denegado_estaciona_y_sigue():
    class UnaVez(Lector):
        n = 0

        def leer(self, sub, nombre):
            UnaVez.n += 1
            if UnaVez.n == 1:
                raise OSError(errno.EACCES, "denied")
            return _png()

    a, b = await _crear(n=1), await _crear(n=2)
    r = await _run(lector=UnaVez())
    estados = {(await _get(x)).estado for x in (a, b)}
    assert "abortado" not in r and r["enriquecidas"] == 1
    assert estados == {EstadoPropuesta.requiere_revision, EstadoPropuesta.pendiente}


async def test_bad_request_del_llm_es_permanente():
    import litellm

    async def malo(sistema, texto, esquema, *, contexto=None):
        raise litellm.ContextWindowExceededError("x", model="m", llm_provider="openai")

    pid = await _crear()
    r = await _run(completar=malo)
    p = await _get(pid)
    assert "abortado" not in r and p.estado == EstadoPropuesta.requiere_revision
    assert p.contenido["escaneo"]["error"] == "ContextWindowExceededError"


@pytest.mark.parametrize("falta", ["tesseract", "pdftoppm"])
async def test_sin_binarios_ocr_aborta_sin_tocar(monkeypatch, falta):
    monkeypatch.setattr(mod.shutil, "which", lambda n: None if n == falta else "/bin/" + n)
    pid = await _crear()
    r = await _run()
    assert r["abortado"] == 1 and "escaneo" not in (await _get(pid)).contenido


async def test_texto_de_escaneos_se_corta_en_el_prompt(monkeypatch):
    async def texto(session, doc):
        return TextoExtraido("a" * 50_000, "ocr", 1, False)

    monkeypatch.setattr(mod, "texto_de", texto)
    await _crear()
    textos = []
    await _run(completar=_llm(textos))
    assert 20_000 <= len(textos[0]) < 20_500


async def test_paginas_leidas_se_suman(monkeypatch):
    async def texto(session, doc):
        return TextoExtraido("x", "ocr", 9, True, paginas_leidas=3)

    monkeypatch.setattr(mod, "texto_de", texto)
    pid = await _crear()
    await _run(codice=Codice(2))
    e = (await _get(pid)).contenido["escaneo"]
    assert e["paginas"] == 18 and e["paginas_leidas"] == 6


async def test_permiso_denegado_local_aborta(monkeypatch):
    async def texto(session, doc):
        raise OSError(errno.EACCES, "documentos no escribible")

    monkeypatch.setattr(mod, "texto_de", texto)
    pid = await _crear()
    r = await _run()
    assert r["abortado"] == 1
    assert "escaneo" not in (await _get(pid)).contenido


async def test_enriched_points_keep_their_derivation_and_reach_the_demands(
    client,
    make_user,
    destinos,  # noqa: F811
    duena,  # noqa: F811
):
    activa, _, entidad = destinos
    puntos = [
        {"texto": "Un canal", "que_piden": "Canal", "cargo_id": str(activa.id)},
        {"texto": "Una represa", "que_piden": "Represa", "entidad_sigla": "IPD-PACU"},
        {"texto": "Una carretera", "que_piden": "Carretera", "fuera_de_competencia": True},
    ]
    textos = []

    async def completar(sistema, texto, esquema, *, contexto=None, **kw):
        if esquema is ParaInvestigar:
            return llm.Resultado(ParaInvestigar(), 1, 0)
        textos.append(texto)
        datos = {"puntos": [p | {"por_que": "Por el tema."} for p in puntos], "confianza": 0.8}
        return llm.Resultado(esquema.model_validate(datos, context=contexto), 1, 10)

    pid = await _crear()
    assert (await _run(completar=completar))["enriquecidas"] == 1
    assert f"id: {activa.id} |" in textos[0] and "ENTIDADES BAJO TUICION" in textos[0]
    p = await _get(pid)
    assert p.contenido["escaneo"]["version"] == "prompt_puntos_v8"
    assert [x["que_piden"] for x in p.contenido["deteccion"]["puntos"]] == [
        "Canal", "Represa", "Carretera",
    ]  # fmt: skip
    assert p.justificacion.startswith("Qué piden: Canal; Represa; Carretera\nDerivar a:\n")
    assert "Dirección de Riego" in p.justificacion and "otro ministerio" in p.justificacion

    analista = await make_user(Rol.analista)
    await login(client, analista.email)
    r = await client.post(f"/api/propuestas/{pid}/aprobar")
    assert r.status_code == 200, r.text
    async with SessionLocal() as s:
        caso = await s.scalar(select(Caso).where(Caso.codice_expediente == "codice2:N1"))
        d = list(
            await s.scalars(
                select(Demanda).where(Demanda.caso_id == caso.id).order_by(Demanda.numero)
            )
        )
    assert d[0].cargo_competente_id == activa.id
    assert d[1].entidad_responsable_id == entidad.id
    assert d[2].fuera_de_competencia
    async with SessionLocal() as s:  # the autouse cleanup deletes the scan its case links to
        await s.execute(delete(Caso).where(Caso.id == caso.id))
        await s.commit()


def test_scan_pliego_point_without_destination_is_rejected():
    sin = {"puntos": [{"texto": "Gestión ante Salud", "que_piden": "Gestionar"}], "confianza": 0.7}
    with pytest.raises(ValidationError, match="destino"):
        PuntosV4.model_validate(sin, context={"tipo": "pliego"})
    PuntosV4.model_validate(sin, context={"tipo": "acta"})  # agreements are not derived


async def test_scan_points_replace_the_reference_ones_even_with_the_same_count():
    adivinados = [{"texto": f"De la referencia {i}", "plazo": None} for i in range(3)]
    pid = await _crear(puntos=adivinados)
    await _run()
    assert [x["texto"] for x in (await _get(pid)).contenido["deteccion"]["puntos"]] == [
        "Punto 0", "Punto 1", "Punto 2",
    ]  # fmt: skip


async def test_scan_updates_place_confidence_and_missing_on_the_header():
    pid = await _crear()
    async with SessionLocal() as s:
        p = await s.get(Propuesta, pid)
        p.confianza = 0.5
        p.contenido = {
            **p.contenido,
            "deteccion": {**p.contenido["deteccion"], "confianza": 0.5,
                          "faltantes": ["lugar", "tipo", "destino"]},
            "revision": ["confianza_baja"],
        }  # fmt: skip
        await s.commit()
    vistos = []

    async def completar(sistema, texto, esquema, *, contexto=None, **kw):
        if esquema is ParaInvestigar:
            return llm.Resultado(ParaInvestigar(), 1, 0)
        vistos.append(contexto)
        datos = {**TRES, "confianza": 0.85, "departamento": "Chuquisaca", "municipio": "Sucre",
                 "faltantes": []}  # fmt: skip
        return llm.Resultado(esquema.model_validate(datos), 1, 10)

    await _run(completar=completar)
    p = await _get(pid)
    d = p.contenido["deteccion"]
    assert vistos[0]["tipo"] == "pliego"
    assert p.confianza == 0.85 and d["confianza"] == 0.85
    assert d["faltantes"] == [] and (d["departamento"], d["municipio"]) == ("Chuquisaca", "Sucre")
    assert p.contenido["municipio_ine"] == "010101"
    assert "confianza_baja" not in p.contenido["revision"]


async def test_scan_with_low_confidence_and_unknown_place_is_flagged():
    pid = await _crear()

    async def completar(sistema, texto, esquema, *, contexto=None):
        datos = {**TRES, "confianza": 0.4, "municipio": "Ningunlado", "faltantes": ["lugar"]}
        return llm.Resultado(esquema.model_validate(datos), 1, 10)

    await _run(completar=completar)
    c = (await _get(pid)).contenido
    assert c["municipio_ine"] is None
    assert {"confianza_baja", "departamento_no_reconocido"} <= set(c["revision"])


# ---- researched context (Investigador) -------------------------------------------------------

ACTOR = {"nombre": "Asociación de Regantes Pruebas", "tipo": "organizacion", "rol": "actor",
         "contexto": "firma el pliego"}  # fmt: skip
REFERENTE = {"nombre": "Juana Pruebas", "tipo": "persona", "rol": "referente",
             "representa": "Asociación de Regantes Pruebas", "cargo": "presidenta"}  # fmt: skip
CITA = {"nombre": "Ley Pruebas del Riego", "tipo": "norma", "rol": "cita"}


def _fases(items=(), puntos=None, vistos=None):
    """Fake model: the items call, then the points call (the points carry `por_que`)."""

    async def completar(sistema, texto, esquema, *, contexto=None, **kw):
        if vistos is not None:
            vistos.append((esquema, texto, contexto))
        if esquema is ParaInvestigar:
            return llm.Resultado(esquema.model_validate({"items": list(items)}), 1, 5)
        datos = puntos(contexto) if callable(puntos) else (puntos or TRES)
        return llm.Resultado(esquema.model_validate(datos, context=contexto), 1, 10)

    return completar


@pytest.fixture
def investigacion_falsa(monkeypatch):
    """The Investigador answers from memory: real cards, no model call."""
    recibidos = []

    async def investigar(session, items, institucion_id):
        recibidos.append([i.nombre for i in items])
        r = {}
        for it in items:
            datos = {"administra": {"entidad_sigla": "IPD-PACU"}} if it.tipo == "norma" else {}
            r[(it.tipo, memoria.clave(it.nombre))] = await memoria.guardar_investigacion(
                session, it.tipo, it.nombre, resumen=f"Resumen de {it.nombre}.", datos=datos,
                fuentes=[{"url": "https://x.bo"}], confianza=0.8, pais="Bolivia",
                departamento=None, alias=[],
            )  # fmt: skip
        return r

    monkeypatch.setattr(mod, "investigar", investigar)
    return recibidos


async def _ficha(nombre, tipo="norma"):
    async with SessionLocal() as s:
        return await memoria.buscar(s, tipo, nombre)


async def test_scan_reading_runs_items_research_then_points(
    investigacion_falsa,
    destinos,  # noqa: F811
    duena,  # noqa: F811
):
    largo = {"nombre": "Otra", "tipo": "otro", "rol": "cita", "contexto": "x" * 200}  # invalid
    telefono = {"nombre": "Comité", "tipo": "organizacion", "rol": "cita",
                "contexto": "llamar al 71234567"}  # fmt: skip
    vistos = []
    pid = await _crear()
    punto = {"texto": "Riego", "fuera_de_competencia": True, "por_que": "Otro nivel."}
    completar = _fases(
        [ACTOR, REFERENTE, CITA, largo, telefono], {"puntos": [punto], "confianza": 0.8}, vistos
    )
    assert (await _run(completar=completar))["enriquecidas"] == 1

    assert [v[0] for v in vistos] == [ParaInvestigar, PuntosV5]
    items_msg, puntos_msg = vistos[0][1], vistos[1][1]
    assert "Texto del escaneo" in items_msg and "DIRECCIONES" not in items_msg
    assert investigacion_falsa == [[ACTOR["nombre"], REFERENTE["nombre"], CITA["nombre"]]]
    ley = await _ficha(CITA["nombre"])
    assert (
        f"[{ley.id}] norma · Ley Pruebas del Riego: Resumen de Ley Pruebas del Riego. · "
        "administra: Instituto de Pruebas (IPD-PACU)"
    ) in puntos_msg
    assert puntos_msg.index("CONTEXTO INVESTIGADO") > puntos_msg.index("DIRECCIONES")
    assert vistos[1][2]["citas"] >= {ley.id}

    c = (await _get(pid)).contenido
    assert c["escaneo"]["version"] == "prompt_puntos_v8"
    inv = c["investigacion"]
    actor = await _ficha(ACTOR["nombre"], "organizacion")
    assert inv["actor"]["nombre"] == ACTOR["nombre"]
    assert inv["actor"]["conocimiento_id"] == str(actor.id)
    assert [r["representa"] for r in inv["referentes"]] == [ACTOR["nombre"]]
    assert inv["citas"] == [str(ley.id)] and inv["no_investigados"] == 2


async def test_points_carry_reason_and_valid_citations(
    investigacion_falsa,
    destinos,  # noqa: F811
    duena,  # noqa: F811
):
    activa, _, _ = destinos

    def puntos(ctx):
        (ley,) = [i for i in ctx["citas"]]
        return {
            "puntos": [{"texto": "Riego", "que_piden": "Riego", "cargo_id": str(activa.id),
                        "por_que": "La ley citada la administra Riego.", "citas": [str(ley)]}],
            "confianza": 0.8,
        }  # fmt: skip

    pid = await _crear()
    await _run(completar=_fases([CITA], puntos))
    (p,) = (await _get(pid)).contenido["deteccion"]["puntos"]
    ley = await _ficha(CITA["nombre"])
    assert p["por_que"] == "La ley citada la administra Riego." and p["citas"] == [str(ley.id)]

    sin = {"puntos": [{"texto": "Riego", "cargo_id": str(activa.id)}], "confianza": 0.8}
    ctx = {"tipo": "pliego", "cargos": {activa.id}, "citas": set()}
    with pytest.raises(ValidationError, match="por_que"):
        PuntosV5.model_validate(sin, context=ctx)
    for malo in ("x" * 301, "   "):
        sin["puntos"][0]["por_que"] = malo
        with pytest.raises(ValidationError, match="por_que"):
            PuntosV5.model_validate(sin, context=ctx)
    PuntosV5.model_validate({"puntos": [{"texto": "Acuerdo"}], "confianza": 0.8},
                            context={"tipo": "acta", "citas": set()})  # fmt: skip


def test_invalid_citation_id_rejected():
    import uuid

    conocida = uuid.uuid4()
    punto = {"texto": "Riego", "fuera_de_competencia": True, "por_que": "Otro ministerio."}
    ctx = {"tipo": "pliego", "citas": {conocida}}
    PuntosV5.model_validate({"puntos": [punto | {"citas": [str(conocida)]}], "confianza": 0.8},
                            context=ctx)  # fmt: skip
    with pytest.raises(ValidationError, match="citas"):
        PuntosV5.model_validate(
            {"puntos": [punto | {"citas": [str(uuid.uuid4())]}], "confianza": 0.8}, context=ctx
        )


@pytest.mark.parametrize("falla", ["web_caida", "sin_presupuesto", "items_invalidos"])
async def test_web_down_or_no_budget_still_writes_points(
    monkeypatch,
    falla,
    destinos,  # noqa: F811
    duena,  # noqa: F811
):
    activa, _, _ = destinos
    nombre = f"Federación Caída {falla.replace('_', ' ')}"
    llamadas = []

    async def web(*a, **kw):  # the Investigador's own web-enabled call
        llamadas.append(kw.get("busqueda_web"))
        raise ConnectionError("sin internet")

    async def presupuesto(session):
        return falla != "sin_presupuesto"

    monkeypatch.setattr(llm, "completar_json", web)
    monkeypatch.setattr(investigador, "investigador_habilitado", presupuesto)
    punto = {"texto": "Riego", "cargo_id": str(activa.id), "por_que": "Riego lo atiende."}
    completar = _fases([{"nombre": nombre, "tipo": "organizacion", "rol": "actor"}],
                       {"puntos": [punto], "confianza": 0.7})  # fmt: skip
    if falla == "items_invalidos":  # the items call fails: research is skipped, not the points
        base = completar

        async def completar(sistema, texto, esquema, **kw):
            if esquema is ParaInvestigar:
                return llm.Resultado(None, 2, 5, "no validó")
            return await base(sistema, texto, esquema, **kw)

    pid = await _crear()
    assert (await _run(completar=completar))["enriquecidas"] == 1
    c = (await _get(pid)).contenido
    assert c["deteccion"]["puntos"][0]["cargo_id"] == str(activa.id)
    ficha = await _ficha(nombre, "organizacion")
    if falla == "items_invalidos":
        assert llamadas == [] and ficha is None
    else:  # pending either way: rebuscar retries it once the web or the budget is back
        assert llamadas == ([True] if falla == "web_caida" else [])
        assert ficha.estado == "pendiente" and ficha.intentos == 1
        assert c["investigacion"]["actor"]["conocimiento_id"] == str(ficha.id)


async def test_rebuscar_retries_pending_research_up_to_3(monkeypatch):
    llamadas = []

    async def web(sistema, usuario, esquema, **kw):
        llamadas.append(usuario)
        return llm.Resultado(None, 2, 5, "falló")

    async def presupuesto(session):
        return True

    monkeypatch.setattr(llm, "completar_json", web)
    monkeypatch.setattr(investigador, "investigador_habilitado", presupuesto)
    async with SessionLocal() as s:
        pendiente = await memoria.marcar(s, "organizacion", "Sindicato Reintento", "pendiente")
        cita = await memoria.marcar(s, "norma", "Decreto Reintento", "pendiente")
        revisada = await memoria.marcar(s, "organizacion", "Gremio Revisado", "pendiente")
        await s.commit()
    actor = {"nombre": "Sindicato Reintento", "tipo": "organizacion", "rol": "actor",
             "contexto": "", "representa": None, "cargo": None,
             "conocimiento_id": str(pendiente.id)}  # fmt: skip
    pid, otra = await _crear(n=91), await _crear(n=92)
    async with SessionLocal() as s:
        for x, inv in (
            (pid, {"actor": actor, "referentes": [], "citas": [str(cita.id)]}),
            (otra, {"actor": {**actor, "nombre": "Gremio Revisado",
                              "conocimiento_id": str(revisada.id)}, "referentes": [],
                    "citas": []}),
        ):  # fmt: skip
            p = await s.get(Propuesta, x)
            p.contenido = {**p.contenido, "investigacion": inv | {"no_investigados": 0}}
        (await s.get(Propuesta, otra)).estado = EstadoPropuesta.aprobada
        await s.commit()
    antes = (await _get(pid)).contenido["deteccion"]

    async with SessionLocal() as s:
        for _ in range(3):
            await mod.rebuscar(s, completar=_llm(), lector=Lector(), codice=Codice())
    assert len(llamadas) == 2  # intentos 1 -> 2 -> 3, then it stops
    assert "Sindicato Reintento" in llamadas[0] and "Decreto Reintento" in llamadas[0]
    assert all("Gremio Revisado" not in m for m in llamadas)  # reviewed: not retried
    async with SessionLocal() as s:
        assert (await s.get(Conocimiento, pendiente.id)).intentos == 3
        assert (await s.get(Conocimiento, revisada.id)).intentos == 1
    assert (await _get(pid)).contenido["deteccion"] == antes  # points not rewritten


async def test_demand_gets_reason_and_citations_on_approval(
    client,
    make_user,
    investigacion_falsa,
    destinos,  # noqa: F811
    duena,  # noqa: F811
):
    activa, _, _ = destinos

    def puntos(ctx):
        return {
            "puntos": [{"texto": "Riego", "que_piden": "Riego", "cargo_id": str(activa.id),
                        "por_que": "La ley la administra Riego.",
                        "citas": [str(i) for i in ctx["citas"]]}],
            "confianza": 0.8,
        }  # fmt: skip

    pid = await _crear(n=93)
    await _run(completar=_fases([CITA], puntos))
    ley = await _ficha(CITA["nombre"])
    await login(client, (await make_user(Rol.analista)).email)
    r = await client.post(f"/api/propuestas/{pid}/aprobar")
    assert r.status_code == 200, r.text
    async with SessionLocal() as s:
        caso = await s.scalar(select(Caso).where(Caso.codice_expediente == "codice2:N1"))
        (d,) = await s.scalars(select(Demanda).where(Demanda.caso_id == caso.id))
        assert d.por_que == "La ley la administra Riego." and d.citas == [str(ley.id)]
        await s.execute(delete(Caso).where(Caso.id == caso.id))
        await s.commit()


def test_items_list_is_cut_to_15_not_voided():
    items = [{"nombre": f"Org {chr(97 + i)}", "tipo": "organizacion", "rol": "cita"}
             for i in range(16)]  # fmt: skip
    assert len(ParaInvestigar.model_validate({"items": items}).items) == 15


def test_corrected_destination_drops_the_ai_reason():
    from app.services.carga_codice import _con_correccion

    puntos = [{"texto": "Riego", "fuera_de_competencia": True, "por_que": "Otro nivel.",
               "citas": ["c1"]}]  # fmt: skip
    (p,) = _con_correccion(puntos, [{"numero": 1, "entidad_sigla": "IPD-PACU"}])
    assert p["entidad_sigla"] == "IPD-PACU" and p["por_que"] is None and p["citas"] is None
    (p,) = _con_correccion(puntos, [{"numero": 1, "entidad_sigla": "X", "por_que": "Analista."}])
    assert p["por_que"] == "Analista."


async def test_rebuscar_research_waits_for_the_lock(monkeypatch):
    llamadas = []

    async def web(sistema, usuario, esquema, **kw):
        llamadas.append(usuario)
        return llm.Resultado(None, 2, 5, "falló")

    async def presupuesto(session):
        return True

    monkeypatch.setattr(llm, "completar_json", web)
    monkeypatch.setattr(investigador, "investigador_habilitado", presupuesto)
    async with SessionLocal() as s:
        ficha = await memoria.marcar(s, "organizacion", "Sindicato Bloqueado", "pendiente")
        await s.commit()
    pid = await _crear(n=94)
    actor = {"nombre": "Sindicato Bloqueado", "tipo": "organizacion", "rol": "actor",
             "conocimiento_id": str(ficha.id)}  # fmt: skip
    async with SessionLocal() as s:
        p = await s.get(Propuesta, pid)
        inv = {"actor": actor, "referentes": [], "citas": [], "no_investigados": 0}
        p.contenido = {**p.contenido, "investigacion": inv}
        await s.commit()
    async with mod.engine.connect() as otra:  # another rebuscar run is in progress
        await otra.scalar(text("SELECT pg_advisory_lock(:k)"), {"k": mod.LOCK_REBUSCAR})
        try:
            async with SessionLocal() as s:
                r = await mod.rebuscar(s, completar=_llm(), lector=Lector(), codice=Codice())
        finally:
            await otra.scalar(text("SELECT pg_advisory_unlock(:k)"), {"k": mod.LOCK_REBUSCAR})
    assert r == {"omitido": 1} and llamadas == []
    async with SessionLocal() as s:
        assert (await s.get(Conocimiento, ficha.id)).intentos == 1


async def test_v2_row_uses_object_reader(monkeypatch):
    leidos = []

    class Objetos(Lector):
        def leer_adjunto(self, a):
            leidos.append(a["clave"])
            return _png()

    abiertos = []
    monkeypatch.setattr(mod, "lector_para", lambda f: abiertos.append(f) or _Cm(Objetos()))

    class V2(Codice):
        def adjuntos(self, fuente, id_documento, interno=False):
            return [{"id": 1, "clave": "k"}]

    pid = await _crear(fuente="codice_v2")
    await _run(lector=None, codice=V2())
    assert abiertos == ["codice_v2"] and leidos == ["k"]
    assert "escaneo" in (await _get(pid)).contenido


class _Cm:
    def __init__(self, x):
        self.x = x

    def __enter__(self):
        return self.x

    def __exit__(self, *a):
        return False

    def leer_adjunto(self, a):
        return self.x.leer_adjunto(a)
