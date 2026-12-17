import uuid
from datetime import date, datetime, timedelta

import pytest
from pydantic import ValidationError
from sqlalchemy import select

from app.agents import llm
from app.agents.evaluador import agent
from app.agents.evaluador.schema import Evaluacion
from app.core.dates import hoy_la_paz
from app.core.db import SessionLocal
from app.models import Acuerdo, Compromiso, Demanda, Documento, Entidad, Propuesta, Respuesta
from app.models.base import Alcance, Origen
from app.models.escalamiento import MotivoEscalamiento
from app.models.propuesta import EstadoPropuesta
from app.services.propuestas import RevisionError, revisar, validar_correccion
from tests.test_escalamiento import T0, _esc, _escenario, _otra_institucion, _run

PUNTO = {"pedido": "Asfaltar", "respondido": "Se asfaltará", "estado": "atendido", "cita": "x"}

pytestmark = pytest.mark.usefixtures("sin_aplicacion_automatica")


def _evaluacion(resultado="parcial", confianza=0.9, estado="parcial"):
    return {
        "puntos": [{**PUNTO, "estado": estado}],
        "resultado": resultado,
        "justificacion": "porque sí",
        "confianza": confianza,
        "destinatario": "interno",
    }


@pytest.fixture
def llm_falso(monkeypatch):
    llamadas = []

    def usar(datos):
        async def fake(sistema, usuario, esquema, *, contexto=None, **_):
            llamadas.append((sistema, usuario))
            if datos is None:
                return llm.Resultado(None, 2, 10, "no validó")
            return llm.Resultado(esquema.model_validate(datos, context=contexto), 1, 10)

        monkeypatch.setattr(llm, "completar_json", fake)
        return llamadas

    return usar


async def _respuesta(caso, demanda_id=None, compromiso_id=None, texto="Se asfaltará en marzo."):
    async with SessionLocal() as s:
        doc = None
        if texto is not None:
            doc = Documento(
                tipo="pliego",
                archivo_path="x",
                sha256=uuid.uuid4().hex * 2,
                texto_extraido=texto,
                extraccion={"metodo": "pdf_texto", "paginas": 1},
            )
            s.add(doc)
            await s.flush()
        r = Respuesta(
            demanda_id=demanda_id,
            compromiso_id=compromiso_id,
            fecha=date(2026, 10, 27),
            origen=Origen.manual,
            documento_id=doc.id if doc else None,
        )
        s.add(r)
        await s.commit()
        return r


async def _evaluar(rid):
    async with SessionLocal() as s:
        return await agent.evaluar_respuesta(s, rid)


async def test_propone_sin_aplicar(institucion, llm_falso):
    llm_falso(_evaluacion())
    caso, d, *_ = await _escenario(institucion)
    r = await _respuesta(caso, d.id)
    p = await _evaluar(r.id)
    assert p.objeto_tipo == "evaluacion_respuesta" and p.agente == "evaluador"
    assert p.version_prompt == "prompt_v6" and p.estado == EstadoPropuesta.pendiente
    async with SessionLocal() as s:
        assert (await s.get(Respuesta, r.id)).evaluacion is None


async def test_incompleta_escala_al_aplicarse(institucion, make_user, llm_falso):
    llm_falso(_evaluacion())
    caso, d, dire, *_ = await _escenario(institucion)
    r = await _respuesta(caso, d.id)
    p = await _evaluar(r.id)
    assert await _esc(r.id) == []  # B2-04: a verdict waiting for a person does not climb
    async with SessionLocal() as s:
        await revisar(s, p.id, await make_user(), EstadoPropuesta.aprobada)
    (esc,) = await _esc(r.id, MotivoEscalamiento.respuesta_incompleta)
    assert esc.objeto_tipo == "respuesta" and esc.cargo_id == dire.id


async def test_satisface_no_escala(institucion, llm_falso):
    llm_falso(_evaluacion("satisface", estado="atendido"))
    caso, d, *_ = await _escenario(institucion)
    r = await _respuesta(caso, d.id)
    await _evaluar(r.id)
    assert await _esc(r.id) == []


async def test_baja_confianza_requiere_revision_y_no_escala(institucion, llm_falso):
    llm_falso(_evaluacion(confianza=0.3))
    caso, d, *_ = await _escenario(institucion)
    r = await _respuesta(caso, d.id)
    p = await _evaluar(r.id)
    assert p.estado == EstadoPropuesta.requiere_revision
    assert await _esc(r.id) == []


async def test_salida_invalida_requiere_revision(institucion, llm_falso):
    llm_falso(None)
    caso, d, *_ = await _escenario(institucion)
    r = await _respuesta(caso, d.id)
    p = await _evaluar(r.id)
    assert p.estado == EstadoPropuesta.requiere_revision and p.confianza is None
    assert await _esc(r.id) == []


def test_satisface_inconsistente_no_valida():
    with pytest.raises(ValidationError):
        Evaluacion.model_validate(_evaluacion("satisface", estado="parcial"))
    with pytest.raises(ValidationError):
        Evaluacion.model_validate(_evaluacion("parcial", estado="atendido"))


async def test_sin_texto_no_propone(institucion, llm_falso):
    llamadas = llm_falso(_evaluacion())
    caso, d, *_ = await _escenario(institucion)
    r = await _respuesta(caso, d.id, texto=None)
    assert await _evaluar(r.id) is None and llamadas == []


async def test_prompt_con_contactos(institucion, llm_falso):
    llamadas = llm_falso(_evaluacion())
    caso, d, *_ = await _escenario(institucion)
    r = await _respuesta(caso, d.id, texto="Llame al 71234567 o escriba a juan@mmaya.gob.bo")
    await _evaluar(r.id)
    usuario = llamadas[0][1]
    assert "71234567" in usuario and "juan@mmaya.gob.bo" in usuario  # full text (2026-10-30)
    assert "[contacto omitido]" not in usuario


async def _compromiso(caso):
    async with SessionLocal() as s:
        unidad = Entidad(nombre=f"U {uuid.uuid4().hex[:6]}", nivel=Alcance.nacional,
                         origen=Origen.manual)  # fmt: skip
        s.add(unidad)
        a = Acuerdo(caso_id=caso.id, origen=Origen.manual)
        s.add(a)
        await s.flush()
        c = Compromiso(
            acuerdo_id=a.id,
            texto="Perforar pozo",
            entidad_responsable_id=unidad.id,
            asignado_at=datetime(2026, 10, 1, tzinfo=T0.tzinfo),
            origen=Origen.manual,
        )
        s.add(c)
        await s.commit()
        return c, unidad


async def _con_propuesta(institucion, llm_falso, datos):
    llm_falso(datos)
    caso, *_ = await _escenario(institucion)
    c, unidad = await _compromiso(caso)
    r = await _respuesta(caso, compromiso_id=c.id)
    async with SessionLocal() as s:
        (await s.get(Respuesta, r.id)).entidad_id = unidad.id
        await s.commit()
    return caso, c, r, await _evaluar(r.id)


async def test_aprobar_aplica_evaluar(institucion, make_user, llm_falso):
    _, c, r, p = await _con_propuesta(institucion, llm_falso, _evaluacion())
    analista = await make_user()
    async with SessionLocal() as s:
        await revisar(s, p.id, analista, EstadoPropuesta.aprobada)
    async with SessionLocal() as s:
        ev = (await s.get(Respuesta, r.id)).evaluacion
    assert ev["resultado"] == "parcial" and ev["usuario_id"] == str(analista.id)


async def test_corregir_a_satisface_no_escala(institucion, make_user, llm_falso):
    _, c, r, p = await _con_propuesta(institucion, llm_falso, _evaluacion())
    assert await _esc(r.id, MotivoEscalamiento.respuesta_incompleta) == []
    analista = await make_user()
    async with SessionLocal() as s:
        await revisar(
            s, p.id, analista, EstadoPropuesta.corregida, {"resultado": "satisface"}, "sí cumple"
        )
    await _run(T0)
    assert await _esc(r.id, MotivoEscalamiento.respuesta_incompleta) == []
    async with SessionLocal() as s:
        assert (await s.get(Respuesta, r.id)).evaluacion["resultado"] == "satisface"


def test_correccion_solo_resultado():
    assert validar_correccion("evaluacion_respuesta", {"resultado": "parcial"})
    for malo in ({"resultado": "otro"}, {"resultado": "parcial", "x": 1}, {}):
        with pytest.raises(RevisionError):
            validar_correccion("evaluacion_respuesta", malo)


async def test_otra_institucion_no_ve_ni_aprueba(institucion, make_user, llm_falso):
    from app.api.propuestas import filtro_bandeja

    propio = await make_user()
    ajeno = await make_user(institucion_id=(await _otra_institucion()).id)
    _, _, _, p = await _con_propuesta(institucion, llm_falso, _evaluacion())
    async with SessionLocal() as s:
        with pytest.raises(RevisionError) as e:
            await revisar(s, p.id, ajeno, EstadoPropuesta.aprobada)
        assert e.value.status_code == 404
        for user, esperado in ((ajeno, 0), (propio, 1)):
            filtro = await filtro_bandeja(s, user)
            ids = (await s.scalars(select(Propuesta.id).where(*filtro, Propuesta.id == p.id))).all()
            assert len(ids) == esperado


async def test_registrar_manual_encola_tras_commit(institucion, make_user, monkeypatch):
    from app.agents.evaluador import tasks
    from app.services import respuestas

    cola = []
    monkeypatch.setattr(tasks.evaluar_respuesta, "delay", cola.append)
    caso, *_ = await _escenario(institucion)
    c, _ = await _compromiso(caso)
    analista = await make_user()
    async with SessionLocal() as s:
        out = await respuestas.registrar_manual(
            s, analista, "compromiso", c.id, "MMAYA-1", date(2026, 10, 27), None
        )
    assert cola == [out["id"]]


# --- fix round 1 ---


class _Codice:
    def __init__(self, adjuntos=1):
        self.n = adjuntos

    def adjuntos(self, fuente, id_documento, interno=False):
        return [
            {"id": i, "sub_directorio": "2026_01", "nombre_archivo": f"a{i}.png", "extension": "x"}
            for i in range(self.n)
        ]

    def cerrar(self):
        pass


class _Lector:
    def leer_adjunto(self, a):
        return self.leer(a["sub_directorio"], a["nombre_archivo"])

    def leer(self, sub, nombre):
        import io

        from PIL import Image

        b = io.BytesIO()
        Image.new("L", (200, 100), 251).save(b, "PNG")
        return b.getvalue()


async def _respuesta_codice(d):
    async with SessionLocal() as s:
        r = Respuesta(
            demanda_id=d.id,
            fecha=date(2026, 10, 27),
            origen=Origen.codice,
            codice_fuente="codice2",
            codice_documento_id=777,
        )
        s.add(r)
        await s.commit()
        return r


async def test_codice_lee_adjunto_y_enlaza_documento(institucion, llm_falso, monkeypatch):
    from app.services import almacen
    from app.services.texto_documento import TextoExtraido

    async def texto(session, doc):
        return TextoExtraido("Se asfaltará en marzo.", "ocr", 1)

    monkeypatch.setattr(almacen, "texto_de", texto)
    llm_falso(_evaluacion())
    _, d, *_ = await _escenario(institucion)
    r = await _respuesta_codice(d)
    async with SessionLocal() as s:
        p = await agent.evaluar_respuesta(s, r.id, codice=_Codice(), lector=_Lector())
    assert p is not None
    async with SessionLocal() as s:
        assert (await s.get(Respuesta, r.id)).documento_id is not None


async def test_codice_sin_adjunto_no_propone(institucion, llm_falso):
    llamadas = llm_falso(_evaluacion())
    _, d, *_ = await _escenario(institucion)
    r = await _respuesta_codice(d)
    async with SessionLocal() as s:
        assert await agent.evaluar_respuesta(s, r.id, codice=_Codice(0), lector=_Lector()) is None
    assert llamadas == []


async def test_codice_adjunto_ilegible_no_propone(institucion, llm_falso):
    llamadas = llm_falso(_evaluacion())
    _, d, *_ = await _escenario(institucion)
    r = await _respuesta_codice(d)  # a blank image has no OCR text
    async with SessionLocal() as s:
        assert await agent.evaluar_respuesta(s, r.id, codice=_Codice(), lector=_Lector()) is None
    assert llamadas == []


async def test_rechazar_no_escala(institucion, make_user, llm_falso):
    _, c, r, p = await _con_propuesta(institucion, llm_falso, _evaluacion())
    async with SessionLocal() as s:
        await revisar(s, p.id, await make_user(), EstadoPropuesta.rechazada, motivo="no aplica")
    assert await _esc(r.id, MotivoEscalamiento.respuesta_incompleta) == []


async def test_analista_parcial_abre_escalamiento(institucion, make_user):
    from app.services import respuestas

    caso, d, dire, *_ = await _escenario(institucion)
    c, unidad = await _compromiso(caso)
    r = await _respuesta(caso, compromiso_id=c.id, texto=None)
    async with SessionLocal() as s:
        (await s.get(Respuesta, r.id)).entidad_id = unidad.id
        await s.commit()
        await respuestas.evaluar(s, await make_user(), r.id, "no_satisface")
    (esc,) = await _esc(r.id, MotivoEscalamiento.respuesta_incompleta)
    assert esc.resuelto_at is None


async def test_texto_se_corta(institucion, llm_falso):
    llamadas = llm_falso(_evaluacion())
    caso, d, *_ = await _escenario(institucion)
    r = await _respuesta(caso, d.id, texto="a" * 100_000)
    await _evaluar(r.id)
    assert len(llamadas[0][1]) < 2 * agent.MAX_TEXTO + 100


async def test_error_del_modelo_requiere_revision(institucion, monkeypatch):
    async def falla(*a, **k):
        raise RuntimeError("proveedor caído")

    monkeypatch.setattr(llm, "completar_json", falla)
    caso, d, *_ = await _escenario(institucion)
    r = await _respuesta(caso, d.id)
    p = await _evaluar(r.id)
    assert p.estado == EstadoPropuesta.requiere_revision and p.justificacion == "Error del modelo"
    assert await _esc(r.id) == []


async def test_satisface_en_demanda_sin_cumplimiento_422(institucion, make_user, llm_falso):
    llm_falso(_evaluacion("satisface", estado="atendido"))
    caso, d, dire, *_ = await _escenario(institucion)
    async with SessionLocal() as s:
        unidad = Entidad(nombre="U", nivel=Alcance.nacional, origen=Origen.manual)
        s.add(unidad)
        await s.flush()
        dem = await s.get(Demanda, d.id)
        dem.entidad_responsable_id = unidad.id
        dem.asignado_at = datetime(2026, 10, 1, tzinfo=T0.tzinfo)
        await s.commit()
    r = await _respuesta(caso, d.id)
    async with SessionLocal() as s:
        (await s.get(Respuesta, r.id)).entidad_id = unidad.id
        await s.commit()
    p = await _evaluar(r.id)
    async with SessionLocal() as s:
        with pytest.raises(RevisionError) as e:
            await revisar(s, p.id, await make_user(), EstadoPropuesta.aprobada)
    assert e.value.status_code == 422 and "cumplió" in e.value.detail


async def test_bandeja_muestra_el_caso(institucion, make_user, client, llm_falso):
    from tests.conftest import login

    analista = await make_user()
    caso, _, _, p = await _con_propuesta(institucion, llm_falso, _evaluacion())
    await login(client, analista.email)
    item = next(
        i for i in (await client.get("/api/propuestas?tipo=evaluacion_respuesta")).json()["items"]
        if i["id"] == str(p.id)
    )  # fmt: skip
    assert item["caso"]["id"] == str(caso.id)
    assert (await client.get(f"/api/propuestas/{p.id}")).json()["caso"]["id"] == str(caso.id)


# --- fix round 2 ---


async def _demanda_asignada(institucion, llm_falso):
    llm_falso(_evaluacion())
    caso, d, *_ = await _escenario(institucion, plazo=date(2026, 11, 30))
    async with SessionLocal() as s:
        unidad = Entidad(nombre="U2", nivel=Alcance.nacional, origen=Origen.manual)
        s.add(unidad)
        await s.flush()
        dem = await s.get(Demanda, d.id)
        dem.entidad_responsable_id = unidad.id
        dem.asignado_at = datetime(2026, 10, 1, tzinfo=T0.tzinfo)
        await s.commit()
    r = await _respuesta(caso, d.id)
    async with SessionLocal() as s:
        (await s.get(Respuesta, r.id)).entidad_id = unidad.id
        await s.commit()
    return d, r, await _evaluar(r.id)


async def test_corregir_satisface_con_cumplimiento_en_demanda(institucion, make_user, llm_falso):
    from app.models.demanda import EstadoDemanda

    d, r, p = await _demanda_asignada(institucion, llm_falso)
    async with SessionLocal() as s:
        await revisar(
            s, p.id, await make_user(), EstadoPropuesta.corregida,
            {"resultado": "satisface", "cumplimiento": {"tipo": "en_el_acto"}}, "cumplió",
        )  # fmt: skip
    async with SessionLocal() as s:
        assert (await s.get(Demanda, d.id)).estado == EstadoDemanda.cumplida
    await _run(T0)
    assert await _esc(r.id, MotivoEscalamiento.respuesta_incompleta) == []


async def test_corregir_con_cumplimiento_invalido_422(institucion, make_user, llm_falso):
    from app.models.demanda import EstadoDemanda

    d, r, p = await _demanda_asignada(institucion, llm_falso)
    analista = await make_user()
    async with SessionLocal() as s:
        with pytest.raises(RevisionError) as e:
            await revisar(
                s, p.id, analista, EstadoPropuesta.corregida,
                {"resultado": "satisface", "cumplimiento": {"tipo": "pendiente"}}, "falta",
            )  # fmt: skip
    assert e.value.status_code == 422
    assert e.value.detail == "Corrección no válida en: cumplimiento."
    async with SessionLocal() as s:
        assert (await s.get(Demanda, d.id)).estado == EstadoDemanda.pendiente
        assert (await s.get(Respuesta, r.id)).evaluacion is None
        assert (await s.get(Propuesta, p.id)).estado == EstadoPropuesta.pendiente


def test_correccion_acepta_cumplimiento_y_rechaza_regla_rota():
    ok = validar_correccion(
        "evaluacion_respuesta",
        {"resultado": "satisface", "cumplimiento": {"tipo": "en_el_acto"}},
    )
    assert ok["cumplimiento"]["tipo"] == "en_el_acto"  # failed before: unknown key
    with pytest.raises(RevisionError):
        validar_correccion(
            "evaluacion_respuesta",
            {"resultado": "satisface", "cumplimiento": {"tipo": "pendiente", "texto": "x",
                                                         "fecha_limite": "no-es-fecha"}},
        )  # fmt: skip


async def test_cumplimiento_vencido_al_aplicar_es_422_no_500(institucion, make_user, llm_falso):
    from app.services import propuestas
    from app.services.carga_simat import CargaError

    _, _, p = await _demanda_asignada(institucion, llm_falso)
    vencida = {
        "resultado": "satisface",
        "cumplimiento": {"tipo": "pendiente", "texto": "x", "fecha_limite": "2020-01-01"},
    }
    async with SessionLocal() as s:
        with pytest.raises(CargaError) as e:
            await propuestas._evaluar_respuesta(s, p, await make_user(), vencida)
    assert e.value.status == 422


async def test_rechazar_no_cierra_si_el_analista_evaluo_incompleta(
    institucion, make_user, llm_falso
):
    from app.services import respuestas

    _, c, r, p = await _con_propuesta(institucion, llm_falso, _evaluacion())
    analista = await make_user()
    async with SessionLocal() as s:
        await respuestas.evaluar(s, analista, r.id, "parcial")
    async with SessionLocal() as s:  # B2-13: the person's verdict already decided the proposal
        with pytest.raises(RevisionError) as e:
            await revisar(s, p.id, analista, EstadoPropuesta.rechazada, motivo="no aplica")
    assert e.value.status_code == 409
    (esc,) = await _esc(r.id, MotivoEscalamiento.respuesta_incompleta)
    assert esc.resuelto_at is None


# --- dated promise in a partial reply ---


async def _con_promesa(institucion, llm_falso, fecha):
    """A demand's `parcial` proposal carrying the agent's `promesa` (set by hand: the agent's
    schema is not under test here)."""
    d, r, p = await _demanda_asignada(institucion, llm_falso)
    async with SessionLocal() as s:
        prop = await s.get(Propuesta, p.id)
        prop.contenido = {
            **prop.contenido,
            "promesa": {"texto": "Asfaltar en marzo", "fecha": fecha.isoformat(), "cita": "x"},
        }
        await s.commit()
    return d, r, p


async def _promesas(demanda_id):
    async with SessionLocal() as s:
        return list(await s.scalars(select(Compromiso).where(Compromiso.demanda_id == demanda_id)))


async def test_aprobar_parcial_con_promesa_crea_compromiso(institucion, make_user, llm_falso):
    fecha = hoy_la_paz() + timedelta(days=15)
    d, r, p = await _con_promesa(institucion, llm_falso, fecha)
    async with SessionLocal() as s:
        await revisar(s, p.id, await make_user(), EstadoPropuesta.aprobada)
    (k,) = await _promesas(d.id)
    assert k.texto == "Asfaltar en marzo" and k.fecha_limite == fecha
    assert len(await _esc(r.id, MotivoEscalamiento.respuesta_incompleta)) == 1  # still climbs


async def test_corregir_con_cumplimiento_nulo_no_crea_promesa(institucion, make_user, llm_falso):
    d, r, p = await _con_promesa(institucion, llm_falso, hoy_la_paz() + timedelta(days=15))
    async with SessionLocal() as s:
        await revisar(
            s, p.id, await make_user(), EstadoPropuesta.corregida,
            {"resultado": "parcial", "cumplimiento": None}, "sin promesa",
        )  # fmt: skip
    assert await _promesas(d.id) == []


async def test_promesa_con_fecha_pasada_no_crea_ni_falla(institucion, make_user, llm_falso):
    d, r, p = await _con_promesa(institucion, llm_falso, hoy_la_paz() - timedelta(days=1))
    async with SessionLocal() as s:
        await revisar(s, p.id, await make_user(), EstadoPropuesta.aprobada)
    assert await _promesas(d.id) == []
    async with SessionLocal() as s:
        assert (await s.get(Respuesta, r.id)).evaluacion["resultado"] == "parcial"


async def test_promesa_sin_texto_no_crea_ni_falla(institucion, make_user, llm_falso):
    d, r, p = await _con_promesa(institucion, llm_falso, hoy_la_paz() + timedelta(days=15))
    async with SessionLocal() as s:
        prop = await s.get(Propuesta, p.id)
        fecha = prop.contenido["promesa"]["fecha"]
        prop.contenido = {**prop.contenido, "promesa": {"fecha": fecha}}
        await s.commit()
    async with SessionLocal() as s:
        await revisar(s, p.id, await make_user(), EstadoPropuesta.aprobada)
    assert await _promesas(d.id) == []


def _promesa(cita="Se asfaltará en marzo"):
    return {"texto": "Asfaltar el tramo", "fecha": "2026-11-20", "cita": cita}


async def test_cited_promise_lands_in_the_proposal(institucion, llm_falso):
    llm_falso({**_evaluacion(), "promesa": _promesa("se  ASFALTARÁ en marzo")})
    caso, d, *_ = await _escenario(institucion)
    p = await _evaluar((await _respuesta(caso, d.id, texto="Se asfaltará en marzo.")).id)
    assert p.version_prompt == "prompt_v6"
    assert p.contenido["promesa"] == {
        "texto": "Asfaltar el tramo", "fecha": "2026-11-20", "cita": "se  ASFALTARÁ en marzo",
    }  # fmt: skip


async def test_uncited_promise_is_dropped(institucion, llm_falso):
    llm_falso({**_evaluacion(), "promesa": _promesa("Entregaremos el 20 de noviembre")})
    caso, d, *_ = await _escenario(institucion)
    p = await _evaluar((await _respuesta(caso, d.id, texto="Se asfaltará en marzo.")).id)
    assert p.contenido["promesa"] is None


async def test_no_promise_is_null():
    assert Evaluacion.model_validate(_evaluacion()).promesa is None


async def test_reply_message_carries_the_reply_date(institucion, llm_falso):
    llamadas = llm_falso(_evaluacion())
    caso, d, *_ = await _escenario(institucion)
    await _evaluar((await _respuesta(caso, d.id)).id)  # the reply is dated 2026-10-27
    assert "FECHA DE LA RESPUESTA: 27/10/2026" in llamadas[0][1]


async def test_promise_on_a_commitment_reply_is_not_proposed(institucion, llm_falso):
    llm_falso({**_evaluacion(), "promesa": _promesa()})
    caso, d, *_ = await _escenario(institucion)
    comp, _ = await _compromiso(caso)
    p = await _evaluar((await _respuesta(caso, compromiso_id=comp.id)).id)
    assert p.contenido["promesa"] is None


# --- the PRISMA project the reply talks about ---

CANDIDATOS = [
    {"id": str(uuid.uuid4()), "nombre": "CONST. SISTEMA DE RIEGO CHUÑAVI (PUCARANI)",
     "municipio": "Pucarani", "estado": "ejecucion"},
    {"id": str(uuid.uuid4()), "nombre": "CONST. SISTEMA DE RIEGO PRESA PATAMANTA (PUCARANI)",
     "municipio": "Pucarani", "estado": None},
]  # fmt: skip


@pytest.fixture
def zona_falsa(monkeypatch):
    from app.services import lectura_proyectos as lp

    def usar(cands):
        async def fake(session, caso):
            return cands

        monkeypatch.setattr(lp, "candidatos", fake)

    return usar


async def _lectura(caso_id, proyecto_id, papel="ampliable"):
    from app.models.analisis import AnalisisProyectos

    sug = {"proyecto_id": proyecto_id, "papel": papel, "porque": "Cerca."}
    async with SessionLocal() as s:
        s.add(AnalisisProyectos(
            caso_id=caso_id, huella="h" * 64, foto={},
            lectura={"jugada": "x", "puntos": [{"numero": 1, "proyectos": [sug]}]},
        ))  # fmt: skip
        await s.commit()


def test_project_reference_must_be_in_the_list():
    def con(proyecto, n):
        datos = _evaluacion()
        datos["puntos"][0]["proyecto"] = proyecto
        return Evaluacion.model_validate(datos, context={"proyectos": n})

    assert con(2, 2).puntos[0].proyecto == 2
    assert con(None, 0).puntos[0].proyecto is None
    for proyecto, n in ((3, 2), (0, 2), (1, 0)):
        with pytest.raises(ValidationError):
            con(proyecto, n)


async def test_reply_sees_zone_projects_and_stores_the_real_id(institucion, llm_falso, zona_falsa):
    zona_falsa(CANDIDATOS)
    datos = _evaluacion()
    datos["puntos"][0]["proyecto"] = 2
    llamadas = llm_falso(datos)
    caso, d, *_ = await _escenario(institucion)
    await _lectura(caso.id, CANDIDATOS[1]["id"])
    p = await _evaluar((await _respuesta(caso, d.id)).id)
    usuario = llamadas[0][1]
    assert "PROYECTOS DE PRISMA EN LA ZONA DEL CASO:" in usuario
    assert "[1] CONST. SISTEMA DE RIEGO CHUÑAVI (PUCARANI) · Pucarani · ejecucion\n" in usuario
    assert "PATAMANTA (PUCARANI) · Pucarani · sin estado · (sugerido: ampliable)" in usuario
    assert p.contenido["puntos"][0]["proyecto"] == CANDIDATOS[1]["id"]


async def test_reply_without_zone_projects_has_no_section(institucion, llm_falso, zona_falsa):
    zona_falsa([])
    llamadas = llm_falso(_evaluacion())
    caso, d, *_ = await _escenario(institucion)
    p = await _evaluar((await _respuesta(caso, d.id)).id)
    assert "PROYECTOS DE PRISMA" not in llamadas[0][1]
    assert p.contenido["puntos"][0]["proyecto"] is None


async def test_response_scan_asks_for_internal_pdf(institucion, llm_falso, monkeypatch):
    from app.services import almacen
    from app.services.texto_documento import TextoExtraido

    async def texto(session, doc):
        return TextoExtraido("Se asfaltará en marzo.", "ocr", 1)

    monkeypatch.setattr(almacen, "texto_de", texto)
    llm_falso(_evaluacion())
    _, d, *_ = await _escenario(institucion)
    r = await _respuesta_codice(d)
    async with SessionLocal() as s:
        (await s.get(Respuesta, r.id)).codice_fuente = "codice_v2"
        await s.commit()
    pedidos = []

    class Registra(_Codice):
        def adjuntos(self, fuente, id_documento, interno=False):
            pedidos.append((fuente, interno))
            return super().adjuntos(fuente, id_documento, interno)

    async with SessionLocal() as s:
        await agent.evaluar_respuesta(s, r.id, codice=Registra(), lector=_Lector())
    assert pedidos == [("codice_v2", True)]


async def test_invalid_output_waits_for_a_person(institucion, llm_falso):
    from tests.test_aprobacion_automatica import espera_salida_invalida

    llm_falso(None)
    caso, d, *_ = await _escenario(institucion)
    p = await _evaluar((await _respuesta(caso, d.id)).id)
    await espera_salida_invalida(p.id)
