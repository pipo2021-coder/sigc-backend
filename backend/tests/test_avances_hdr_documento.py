import asyncio
import io
import uuid
from datetime import timedelta

import pytest
from PIL import Image
from sqlalchemy import select

from app.agents import llm
from app.agents.evaluador import agent, tasks
from app.core.config import settings
from app.core.dates import hoy_la_paz
from app.core.db import SessionLocal
from app.models import (
    Caso,
    CasoDocumento,
    Compromiso,
    Demanda,
    Documento,
    Entidad,
    Escalamiento,
    Propuesta,
    Respuesta,
    Seguimiento,
)
from app.models.base import Alcance, Calidad, Origen, Rol
from app.models.demanda import EstadoDemanda
from app.models.propuesta import EstadoPropuesta
from app.services import almacen
from app.services import respuestas as svc
from app.services.propuestas import RevisionError, revisar
from app.services.texto_documento import TextoExtraido
from tests.conftest import login
from tests.test_avances_hdr import FakeCodice, _doc, _escenario, _id, _registrar, _segs
from tests.test_evaluador import _Codice

pytestmark = pytest.mark.usefixtures("sin_aplicacion_automatica")


def _png() -> bytes:
    b = io.BytesIO()
    Image.new("L", (50, 50), 200).save(b, "PNG")
    return b.getvalue() + uuid.uuid4().bytes


class _Lector:
    """A scan of its own: test_enriquecer deletes the shared one by sha."""

    def leer(self, sub, nombre):
        return _png()

    def leer_adjunto(self, a):
        return self.leer(a["sub_directorio"], a["nombre_archivo"])


@pytest.fixture(autouse=True)
def _almacen(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "documentos_dir", str(tmp_path))


@pytest.fixture
def cola(monkeypatch):
    encolados = []
    monkeypatch.setattr(tasks.evaluar_seguimiento, "delay", encolados.append)
    return encolados


@pytest.fixture
def llm_falso(monkeypatch):
    def usar(datos):
        llamadas = []

        async def fake(sistema, usuario, esquema, *, contexto=None, agente=None, **_):
            llamadas.append((usuario, agente))
            return llm.Resultado(esquema.model_validate(datos, context=contexto), 1, 10)

        monkeypatch.setattr(llm, "completar_json", fake)
        return llamadas

    return usar


def _salida(confianza=0.9):
    return {
        "puntos": [
            {"numero": 1, "respondido": "Se coordina el agua", "estado": "parcial"},
            {"numero": 2, "respondido": "", "estado": "no_trata"},
        ],
        "resultado": "parcial",
        "justificacion": "Trata el agua, no el pozo.",
        "confianza": confianza,
        "destinatario": "interno",
    }


async def _seguimiento(institucion):
    """A CÓDICE internal-document seguimiento of the APIA-like case."""
    caso, nur, of = await _escenario(institucion)
    await _registrar(caso, nur, [_doc(_id(), nur, of["avicultura"], "2026-08-19 10:00:00")])
    (seg,) = await _segs(caso.id)
    return caso, seg


async def _con_texto(seg, texto="Remitimos la solicitud de agua potable."):
    async with SessionLocal() as s:
        doc = Documento(
            tipo="otro", archivo_path="x", sha256=uuid.uuid4().hex * 2, texto_extraido=texto,
            extraccion={"metodo": "pdf_texto", "paginas": 1},
        )  # fmt: skip
        s.add(doc)
        await s.flush()
        s.add(CasoDocumento(caso_id=seg.caso_id, documento_id=doc.id, origen=Origen.manual))
        (await s.get(Seguimiento, seg.id)).documento_id = doc.id
        await s.commit()
        return doc


async def _evaluar(seg_id, **kw):
    async with SessionLocal() as s:
        return await agent.evaluar_seguimiento(s, seg_id, **kw)


def _url(caso_id, seg_id):
    return f"/api/casos/{caso_id}/seguimientos/{seg_id}/documento"


async def _subir(client, caso_id, seg_id, contenido=None):
    archivo = {"archivo": ("a.png", contenido if contenido is not None else _png())}
    return await client.post(_url(caso_id, seg_id), files=archivo)


async def test_upload_links_document_and_queues_evaluation(institucion, client, make_user, cola):
    caso, seg = await _seguimiento(institucion)
    cola.clear()  # the sync queued it already (for a CÓDICE scan)
    await login(client, (await make_user()).email)
    r = await _subir(client, caso.id, seg.id)
    assert r.status_code == 202, r.text
    doc_id = uuid.UUID(r.json()["documento_id"])
    async with SessionLocal() as s:
        assert (await s.get(Seguimiento, seg.id)).documento_id == doc_id
        assert (await s.get(Documento, doc_id)).tipo == "otro"
        enlace = await s.scalar(
            select(CasoDocumento).where(
                CasoDocumento.caso_id == caso.id, CasoDocumento.documento_id == doc_id
            )
        )
        assert enlace.origen == Origen.manual
    assert cola == [str(seg.id)]
    r = await _subir(client, caso.id, seg.id)  # not read yet (B2-35): the stored one is re-queued
    assert r.status_code == 202 and r.json()["documento_id"] == str(doc_id)
    assert cola == [str(seg.id)] * 2
    ficha = (await client.get(f"/api/casos/{caso.id}")).json()
    (s,) = [x for x in ficha["seguimientos"] if x["id"] == str(seg.id)]
    # not read yet: the upload stays offered to re-queue it (B2-35 fix round 1)
    assert s["documento_id"] == str(doc_id) and s["puede_subir"] is True


async def test_upload_scope_and_roles(institucion, client, make_user, cola, monkeypatch):
    caso, seg = await _seguimiento(institucion)
    cola.clear()
    async with SessionLocal() as s:
        otra = Entidad(nombre=f"Otra {uuid.uuid4().hex[:6]}", nivel=Alcance.nacional,
                       origen=Origen.manual)  # fmt: skip
        manual = Seguimiento(caso_id=caso.id, situacion="a mano", origen=Origen.manual)
        s.add_all([otra, manual])
        await s.commit()
    await login(client, (await make_user(institucion_id=otra.id)).email)
    assert (await _subir(client, caso.id, seg.id)).status_code == 404
    await login(client, (await make_user(Rol.entidad, entidad_id=institucion.id)).email)
    assert (await _subir(client, caso.id, seg.id)).status_code == 403
    await login(client, (await make_user()).email)
    assert (await _subir(client, caso.id, manual.id)).status_code == 404
    assert (await _subir(client, uuid.uuid4(), seg.id)).status_code == 404
    assert (await _subir(client, caso.id, seg.id, b"no es un archivo")).status_code == 422
    monkeypatch.setattr(settings, "documento_max_bytes", 10)
    assert (await _subir(client, caso.id, seg.id)).status_code == 422
    assert cola == []
    async with SessionLocal() as s:
        assert (await s.get(Seguimiento, seg.id)).documento_id is None


async def test_codice_scan_is_fetched_and_linked(institucion, cola, llm_falso, monkeypatch):
    caso, nur, of = await _escenario(institucion)
    docs = [_doc(_id(), nur, of["avicultura"], "2026-08-19 10:00:00", codigo="NI 0127/2026")]
    pasos = [
        {
            "id": _id(), "nur": nur, "id_de_oficina": of["despacho"], "id_a_oficina": of["vice"],
            "estado": 4, "accion": 1, "fecha_emision": "2026-08-10 17:43:11",
            "observacion": None, "proveido": "Su atencion",
        }
    ]  # fmt: skip
    async with SessionLocal() as s:
        assert (await svc.sincronizar(s, FakeCodice(docs, pasos, {})))["errores"] == {}
    (seg,) = [x for x in await _segs(caso.id) if x.codice_documento_id]
    assert cola == [str(seg.id)]  # only the internal document, never a route step

    async def texto(session, doc):
        return TextoExtraido("Remitimos la solicitud de agua potable.", "ocr", 1)

    monkeypatch.setattr(almacen, "texto_de", texto)
    llm_falso(_salida())
    p = await _evaluar(seg.id, codice=_Codice(), lector=_Lector())
    assert p is not None and p.objeto_tipo == "evaluacion_seguimiento"
    async with SessionLocal() as s:
        seg = await s.get(Seguimiento, seg.id)
        assert seg.documento_id is not None and str(seg.documento_id) == p.contenido["documento_id"]
        enlace = await s.scalar(
            select(CasoDocumento).where(CasoDocumento.documento_id == seg.documento_id)
        )
        assert enlace.caso_id == caso.id and enlace.origen == Origen.codice


async def test_evaluacion_seguimiento_proposal_shape(institucion, llm_falso, client, make_user):
    caso, seg = await _seguimiento(institucion)
    doc = await _con_texto(seg)
    llamadas = llm_falso(_salida())
    p = await _evaluar(seg.id)
    assert p.estado == EstadoPropuesta.pendiente and p.agente == "evaluador"
    assert p.objeto_id == seg.id
    c = p.contenido
    assert {"caso_id", "seguimiento_id", "documento_id", "puntos", "resultado", "justificacion",
            "confianza"} <= set(c)  # fmt: skip
    assert c["caso_id"] == str(caso.id) and c["seguimiento_id"] == str(seg.id)
    assert c["documento_id"] == str(doc.id) and c["resultado"] == "parcial"
    async with SessionLocal() as s:
        d = await s.scalar(select(Demanda).where(Demanda.caso_id == caso.id))
    agua, pozo = c["puntos"]
    assert agua == {
        "demanda_id": str(d.id), "pedido": d.texto, "respondido": "Se coordina el agua",
        "estado": "parcial", "promesa": None, "proyecto": None,
    }  # fmt: skip
    assert "compromiso_id" in pozo and pozo["estado"] == "no_trata"
    assert pozo["pedido"] == "Construir el pozo"
    assert llamadas[0][1] == "evaluador" and "Construir el pozo" in llamadas[0][0]
    async with SessionLocal() as s:  # an evaluation of a seguimiento never escalates
        assert not (
            await s.scalars(select(Escalamiento).where(Escalamiento.caso_id == caso.id))
        ).all()
    assert await _evaluar(seg.id) is None  # retry-safe: one proposal per seguimiento
    await login(client, (await make_user()).email)
    lista = (await client.get("/api/propuestas", params={"tipo": "evaluacion_seguimiento"})).json()
    assert str(p.id) in {x["id"] for x in lista["items"]}
    ctx = (await client.get(f"/api/propuestas/{p.id}")).json()["contexto"]
    assert ctx["seguimiento"]["cite"] == seg.codice_cite
    assert ctx["seguimiento"]["fecha"] == "2026-08-19"
    assert ctx["documento"] == {"id": str(doc.id), "tiene_texto": True}
    assert [x["texto"] for x in ctx["puntos"]] == [d.texto, "Construir el pozo"]


async def test_low_confidence_or_unreadable_needs_review(institucion, llm_falso):
    _, seg = await _seguimiento(institucion)
    await _con_texto(seg)
    llm_falso(_salida(confianza=0.4))
    assert (await _evaluar(seg.id)).estado == EstadoPropuesta.requiere_revision
    _, seg = await _seguimiento(institucion)
    await _con_texto(seg, texto="   ")
    llamadas = llm_falso(_salida())
    p = await _evaluar(seg.id)
    assert p.estado == EstadoPropuesta.requiere_revision and llamadas == []


async def _propuesta(institucion, llm_falso):
    caso, seg = await _seguimiento(institucion)
    doc = await _con_texto(seg)
    llm_falso(_salida())
    return caso, seg, doc, await _evaluar(seg.id)


async def test_convert_to_response_creates_respuesta_and_recalculates(
    institucion, llm_falso, make_user, monkeypatch
):
    caso, seg, doc, p = await _propuesta(institucion, llm_falso)
    recalculos = []
    original = svc.recalcular_estado

    async def espia(session, caso_id):
        recalculos.append(caso_id)
        return await original(session, caso_id)

    monkeypatch.setattr(svc, "recalcular_estado", espia)
    cid = next(x["compromiso_id"] for x in p.contenido["puntos"] if x.get("compromiso_id"))
    async with SessionLocal() as s:
        d = await s.scalar(select(Demanda).where(Demanda.caso_id == caso.id))
        c = await s.get(Compromiso, uuid.UUID(cid))  # this case's, not another module's
    user = await make_user()
    async with SessionLocal() as s:
        p = await revisar(
            s, p.id, user, EstadoPropuesta.corregida, {"demanda_id": str(d.id)}, "responde el agua"
        )
    assert p.estado == EstadoPropuesta.corregida
    async with SessionLocal() as s:
        (r,) = (await s.scalars(select(Respuesta).where(Respuesta.demanda_id == d.id))).all()
        assert r.documento_id == doc.id and r.cite == seg.codice_cite and r.fecha == seg.fecha
        assert r.origen == Origen.manual and r.evaluacion["resultado"] == "parcial"
        emisor = await s.get(Entidad, r.entidad_id)  # the issuing unit (Avicultura)
        assert emisor.nombre == "Unidad de Ganado Menor y Avicultura"
        assert r.entidad_id == seg.entidad_id
        assert (await s.get(Seguimiento, seg.id)).evaluacion["resultado"] == "parcial"
        assert not (await s.scalars(select(Respuesta).where(Respuesta.compromiso_id == c.id))).all()
    assert recalculos == [caso.id]


async def test_converted_satisface_closes_the_item_like_any_reply(
    institucion, llm_falso, make_user
):
    """Álvaro (01/11): the analyst's conversion is a human decision; it counts under R5 even
    though the issuing unit is not the assigned one, and `satisface` closes the point."""
    caso, seg, doc, p = await _propuesta(institucion, llm_falso)
    async with SessionLocal() as s:
        d = await s.scalar(select(Demanda).where(Demanda.caso_id == caso.id))
    user = await make_user()
    with pytest.raises(RevisionError) as e:  # a demand needs the fulfilment answer, as always
        async with SessionLocal() as s:
            await revisar(
                s, p.id, user, EstadoPropuesta.corregida,
                {"demanda_id": str(d.id), "resultado": "satisface"}, "resuelto",
            )  # fmt: skip
    assert e.value.status_code == 422
    async with SessionLocal() as s:
        await revisar(
            s, p.id, user, EstadoPropuesta.corregida,
            {"demanda_id": str(d.id), "resultado": "satisface",
             "cumplimiento": {"tipo": "en_el_acto"}}, "resuelto",
        )  # fmt: skip
    async with SessionLocal() as s:
        (r,) = (await s.scalars(select(Respuesta).where(Respuesta.demanda_id == d.id))).all()
        assert r.evaluacion["resultado"] == "satisface" and r.evaluacion["convertida"] is True
        assert r.evaluacion["propuesta_id"] == str(p.id)
        assert (await s.get(Demanda, d.id)).estado == EstadoDemanda.cumplida
        assert (await s.get(Seguimiento, seg.id)).evaluacion["respuesta_id"] == str(r.id)


async def test_convert_several_points_in_one_correction(institucion, llm_falso, make_user):
    """Álvaro (01/11, CAR 0455 of Tihuanacu): one document can answer several points; the
    correction takes a list and every point gets its own converted, evaluated response."""
    caso, seg, doc, p = await _propuesta(institucion, llm_falso)
    cid = next(x["compromiso_id"] for x in p.contenido["puntos"] if x.get("compromiso_id"))
    async with SessionLocal() as s:
        d = await s.scalar(select(Demanda).where(Demanda.caso_id == caso.id))
        c = await s.get(Compromiso, uuid.UUID(cid))  # this case's, not an earlier test's
    user = await make_user()
    puntos = [
        {"demanda_id": str(d.id), "resultado": "satisface", "cumplimiento": {"tipo": "en_el_acto"}},
        {"compromiso_id": str(c.id), "resultado": "satisface"},
    ]
    with pytest.raises(RevisionError) as e:  # the list and the single fields never mix
        async with SessionLocal() as s:
            await revisar(s, p.id, user, EstadoPropuesta.corregida,
                          {"demanda_id": str(d.id), "puntos": puntos}, "x")  # fmt: skip
    assert e.value.status_code == 422
    with pytest.raises(RevisionError) as e:  # a point once
        async with SessionLocal() as s:
            await revisar(s, p.id, user, EstadoPropuesta.corregida,
                          {"puntos": [puntos[1], puntos[1]]}, "x")  # fmt: skip
    assert e.value.status_code == 422
    async with SessionLocal() as s:
        await revisar(s, p.id, user, EstadoPropuesta.corregida, {"puntos": puntos}, "los dos")
    async with SessionLocal() as s:
        (rd,) = (await s.scalars(select(Respuesta).where(Respuesta.demanda_id == d.id))).all()
        (rc,) = (await s.scalars(select(Respuesta).where(Respuesta.compromiso_id == c.id))).all()
        assert rd.documento_id == rc.documento_id == doc.id
        assert rd.evaluacion["convertida"] is True and rc.evaluacion["convertida"] is True
        assert (await s.get(Demanda, d.id)).estado == EstadoDemanda.cumplida
        assert (await s.get(Compromiso, c.id)).estado.value == "cumplido"
        ev = (await s.get(Seguimiento, seg.id)).evaluacion
        assert ev["respuesta_ids"] == [str(rd.id), str(rc.id)] and ev["respuesta_id"] == str(rd.id)


async def test_convert_refuses_an_item_of_another_case(institucion, llm_falso, make_user):
    _, _, _, p = await _propuesta(institucion, llm_falso)
    otro, *_ = await _seguimiento(institucion)
    async with SessionLocal() as s:
        ajena = await s.scalar(select(Demanda).where(Demanda.caso_id == otro.id))
    with pytest.raises(RevisionError) as e:
        async with SessionLocal() as s:
            await revisar(
                s, p.id, await make_user(), EstadoPropuesta.corregida,
                {"demanda_id": str(ajena.id)}, "otro caso",
            )  # fmt: skip
    assert e.value.status_code == 422


async def test_approve_without_conversion_leaves_no_response(institucion, llm_falso, make_user):
    caso, seg, doc, p = await _propuesta(institucion, llm_falso)
    async with SessionLocal() as s:
        await revisar(s, p.id, await make_user(), EstadoPropuesta.aprobada)
    async with SessionLocal() as s:
        assert not (
            await s.scalars(select(Respuesta).where(Respuesta.documento_id == doc.id))
        ).all()
        seg = await s.get(Seguimiento, seg.id)
        assert seg.evaluacion["resultado"] == "parcial" and len(seg.evaluacion["puntos"]) == 2
        assert (await s.get(Caso, caso.id)).estado == "derivado"
        assert (await s.get(Propuesta, p.id)).estado == EstadoPropuesta.aprobada


async def test_auto_fetched_document_converts_as_codice(
    institucion, cola, llm_falso, make_user, monkeypatch
):
    caso, seg = await _seguimiento(institucion)

    async def texto(session, doc):
        return TextoExtraido("Remitimos la solicitud de agua potable.", "ocr", 1)

    monkeypatch.setattr(almacen, "texto_de", texto)
    llm_falso(_salida())
    p = await _evaluar(seg.id, codice=_Codice(), lector=_Lector())
    async with SessionLocal() as s:
        d = await s.scalar(select(Demanda).where(Demanda.caso_id == caso.id))
    async with SessionLocal() as s:
        await revisar(
            s, p.id, await make_user(), EstadoPropuesta.corregida, {"demanda_id": str(d.id)}, "sí"
        )
    async with SessionLocal() as s:
        (r,) = (await s.scalars(select(Respuesta).where(Respuesta.demanda_id == d.id))).all()
        assert r.origen == Origen.codice and str(r.documento_id) == p.contenido["documento_id"]
        assert r.codice_documento_id == seg.codice_documento_id


async def test_model_error_needs_review_and_conversion_needs_a_result(
    institucion, make_user, monkeypatch
):
    caso, seg = await _seguimiento(institucion)
    await _con_texto(seg)

    async def falla(*a, **k):
        raise TimeoutError

    monkeypatch.setattr(llm, "completar_json", falla)
    p = await _evaluar(seg.id)
    assert p.estado == EstadoPropuesta.requiere_revision and p.justificacion == "Error del modelo"
    assert p.contenido["error"] == "TimeoutError" and "puntos" not in p.contenido
    async with SessionLocal() as s:
        d = await s.scalar(select(Demanda).where(Demanda.caso_id == caso.id))
    user = await make_user()
    with pytest.raises(RevisionError) as e:
        async with SessionLocal() as s:
            await revisar(s, p.id, user, EstadoPropuesta.corregida, {"demanda_id": str(d.id)}, "x")
    assert e.value.status_code == 422
    async with SessionLocal() as s:
        await revisar(
            s, p.id, user, EstadoPropuesta.corregida,
            {"demanda_id": str(d.id), "resultado": "satisface",
             "cumplimiento": {"tipo": "en_el_acto"}}, "la leí yo",
        )  # fmt: skip
    async with SessionLocal() as s:
        (r,) = (await s.scalars(select(Respuesta).where(Respuesta.demanda_id == d.id))).all()
        assert r.evaluacion["resultado"] == "satisface"


async def test_convert_refuses_a_closed_item(institucion, llm_falso, make_user):
    caso, _, _, p = await _propuesta(institucion, llm_falso)
    async with SessionLocal() as s:
        d = await s.scalar(select(Demanda).where(Demanda.caso_id == caso.id))
        d.estado = EstadoDemanda.cumplida
        await s.commit()
    with pytest.raises(RevisionError) as e:
        async with SessionLocal() as s:
            await revisar(
                s, p.id, await make_user(), EstadoPropuesta.corregida,
                {"demanda_id": str(d.id)}, "cerrado",
            )  # fmt: skip
    assert e.value.status_code == 422


async def test_concurrent_evaluations_propose_once(institucion, llm_falso):
    _, seg = await _seguimiento(institucion)
    await _con_texto(seg)
    llm_falso(_salida())
    a, b = await asyncio.gather(_evaluar(seg.id), _evaluar(seg.id))
    assert (a is None) != (b is None)
    async with SessionLocal() as s:
        q = select(Propuesta).where(Propuesta.objeto_id == seg.id)
        assert len((await s.scalars(q)).all()) == 1


async def test_converted_parcial_with_pending_promise_creates_the_commitment(
    institucion, llm_falso, make_user
):
    caso, seg, doc, p = await _propuesta(institucion, llm_falso)
    async with SessionLocal() as s:
        d = await s.scalar(select(Demanda).where(Demanda.caso_id == caso.id))
    fecha = hoy_la_paz() + timedelta(days=20)
    async with SessionLocal() as s:
        await revisar(
            s, p.id, await make_user(), EstadoPropuesta.corregida,
            {"puntos": [{"demanda_id": str(d.id), "resultado": "parcial",
                         "cumplimiento": {"tipo": "pendiente", "texto": "Terminar el tramo",
                                          "fecha_limite": fecha.isoformat()}}]}, "promesa",
        )  # fmt: skip
    async with SessionLocal() as s:
        (k,) = (await s.scalars(select(Compromiso).where(Compromiso.demanda_id == d.id))).all()
        assert k.texto == "Terminar el tramo" and k.fecha_limite == fecha
        assert (await s.get(Demanda, d.id)).estado == EstadoDemanda.pendiente


async def test_seguimiento_point_promise_is_kept_only_when_cited(institucion, llm_falso):
    _, seg = await _seguimiento(institucion)
    await _con_texto(seg, "Remitimos la solicitud. La inspección se hará el 20 de noviembre.")
    salida = _salida()
    prom = {
        "texto": "Inspección",
        "fecha": "2026-11-20",
        "cita": "La inspección se hará el 20 de noviembre",
    }
    salida["puntos"][0]["promesa"] = prom
    salida["puntos"][1] = {
        **salida["puntos"][1],
        "estado": "parcial",
        "promesa": {**prom, "cita": "inventada por el modelo"},
    }
    llm_falso(salida)
    p = await _evaluar(seg.id)
    agua, pozo = p.contenido["puntos"]
    assert p.version_prompt == "prompt_seg_v7"
    assert agua["promesa"] == prom
    assert pozo["promesa"] is None


async def test_seguimiento_message_carries_the_seguimiento_date(institucion, llm_falso):
    _, seg = await _seguimiento(institucion)
    await _con_texto(seg)
    llamadas = llm_falso(_salida())
    async with SessionLocal() as s:
        fecha = (await s.get(Seguimiento, seg.id)).fecha or hoy_la_paz()
    await _evaluar(seg.id)
    assert f"FECHA DE LA RESPUESTA: {fecha:%d/%m/%Y}" in llamadas[0][0]


async def test_a_manual_follow_up_with_its_document_is_evaluated_once(institucion, llm_falso):
    _, seg = await _seguimiento(institucion)
    await _con_texto(seg)
    async with SessionLocal() as s:  # as a response document uploaded through Carga
        fila = await s.get(Seguimiento, seg.id)
        fila.origen, fila.codice_documento_id = Origen.manual, None
        await s.commit()
    llm_falso(_salida())
    p = await _evaluar(seg.id)
    assert p is not None and p.objeto_tipo == "evaluacion_seguimiento"
    assert await _evaluar(seg.id) is None  # a task retry does not propose twice


async def test_seguimiento_point_names_a_zone_project_by_its_real_id(
    institucion, llm_falso, monkeypatch
):
    from app.services import lectura_proyectos as lp
    from tests.test_evaluador import CANDIDATOS, _lectura

    async def zona(session, caso):
        return CANDIDATOS

    monkeypatch.setattr(lp, "candidatos", zona)
    caso, seg = await _seguimiento(institucion)
    await _con_texto(seg, "Se ampliará el riego Chuñavi.")
    await _lectura(caso.id, CANDIDATOS[0]["id"], "ampliable")
    salida = _salida()
    salida["puntos"][0]["proyecto"] = 1
    llamadas = llm_falso(salida)
    p = await _evaluar(seg.id)
    assert (
        "[1] CONST. SISTEMA DE RIEGO CHUÑAVI (PUCARANI) · Pucarani · ejecucion · (sugerido: "
        "ampliable)" in llamadas[0][0]
    )
    agua, pozo = p.contenido["puntos"]
    assert agua["proyecto"] == CANDIDATOS[0]["id"] and pozo["proyecto"] is None


async def test_converted_reply_dated_before_the_assignment_still_closes_the_point(
    institucion, llm_falso, make_user
):
    """Simulacro Tarija (05/11/2026): the reply letter was dated the day before the case (and
    its assignment) was registered; the system linked it to the point and judged `satisface`,
    yet the point stayed open. A converted reply is an explicit judgment of that document
    against that point: it counts whatever its date, as it already does whatever its unit."""
    from app.core.dates import ahora

    caso, seg, doc, p = await _propuesta(institucion, llm_falso)
    async with SessionLocal() as s:
        d = await s.scalar(select(Demanda).where(Demanda.caso_id == caso.id))
        d.asignado_at = ahora()  # assigned today; the seguimiento is dated 2026-08-19
        await s.commit()
    async with SessionLocal() as s:
        await revisar(
            s, p.id, await make_user(), EstadoPropuesta.corregida,
            {"demanda_id": str(d.id), "resultado": "satisface",
             "cumplimiento": {"tipo": "en_el_acto"}}, "resuelto",
        )  # fmt: skip
    async with SessionLocal() as s:
        assert (await s.get(Demanda, d.id)).estado == EstadoDemanda.cumplida


# E12 (Álvaro, 05/11/2026): an acta read against the case's open points links its own
# commitments to the points they answer; they are never read as open points themselves.
async def _acta_del_documento(seg, doc, texto="Perforar el pozo hasta fin de mes"):
    from app.models import Acuerdo

    async with SessionLocal() as s:
        a = Acuerdo(
            caso_id=seg.caso_id, documento_id=doc.id, fecha_firma=hoy_la_paz(),
            origen=Origen.ia, calidad=Calidad.validado,
        )  # fmt: skip
        s.add(a)
        await s.flush()
        k = Compromiso(
            acuerdo_id=a.id, texto=texto, fecha_limite=hoy_la_paz() + timedelta(days=20),
            origen=Origen.ia, calidad=Calidad.validado,
        )  # fmt: skip
        s.add(k)
        await s.commit()
        return k


async def test_an_acta_links_its_commitment_to_the_point_it_answers(institucion, llm_falso):
    caso, seg = await _seguimiento(institucion)
    doc = await _con_texto(seg, "ACTA. El Ministerio perforará el pozo hasta fin de mes.")
    k = await _acta_del_documento(seg, doc)
    salida = _salida()
    salida["puntos"][0]["compromiso"] = 1  # point 1 is a demand
    salida["puntos"][1]["compromiso"] = 1  # point 2 is a commitment: never linked
    llamadas = llm_falso(salida)
    p = await _evaluar(seg.id)
    assert "COMPROMISOS DEL ACTA:\n[1] Perforar el pozo hasta fin de mes" in llamadas[0][0]
    assert len(p.contenido["puntos"]) == 2  # the acta's own commitment is not an open point
    agua, pozo = p.contenido["puntos"]
    assert agua["compromiso_acta_id"] == str(k.id)
    assert "compromiso_acta_id" not in pozo
    assert p.version_prompt == "prompt_seg_v7"


def test_seguimiento_commitment_number_must_be_in_the_list():
    from pydantic import ValidationError

    from app.agents.evaluador.schema import EvaluacionSeguimiento

    salida = _salida()
    salida["puntos"][0]["compromiso"] = 2
    with pytest.raises(ValidationError):
        EvaluacionSeguimiento.model_validate(salida, context={"n": 2, "compromisos": 1})
    salida["puntos"][0]["compromiso"] = 1
    EvaluacionSeguimiento.model_validate(salida, context={"n": 2, "compromisos": 1})


async def test_a_document_closes_a_fulfilment_commitment_and_its_demand(
    institucion, llm_falso, make_user
):
    """The fulfilment detector is this evaluation: the open fulfilment commitment is a point of
    the document, and a converted `satisface` closes it (and the demand once none is left)."""
    from app.services import cumplimiento as cump  # noqa: PLC0415

    caso, seg = await _seguimiento(institucion)
    async with SessionLocal() as s:
        d = await s.scalar(select(Demanda).where(Demanda.caso_id == caso.id))
        d.estado = EstadoDemanda.atendida
        k = await cump.crear(
            s, await s.get(Caso, caso.id), d, "Entregar el pozo", hoy_la_paz() + timedelta(days=9)
        )
        await s.commit()
        kid = k.id
    doc = await _con_texto(seg, "Se entregó el pozo.")
    llm_falso(_salida())
    p = await _evaluar(seg.id)
    assert str(kid) in {x.get("compromiso_id") for x in p.contenido["puntos"]}
    async with SessionLocal() as s:
        await revisar(
            s, p.id, await make_user(), EstadoPropuesta.corregida,
            {"compromiso_id": str(kid), "resultado": "satisface"}, "entregado",
        )  # fmt: skip
    async with SessionLocal() as s:
        (r,) = (await s.scalars(select(Respuesta).where(Respuesta.compromiso_id == kid))).all()
        assert r.documento_id == doc.id
        assert (await s.get(Compromiso, kid)).estado.value == "cumplido"
        assert (await s.get(Demanda, d.id)).estado == EstadoDemanda.cumplida
