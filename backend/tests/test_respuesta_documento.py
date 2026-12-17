import uuid

import pytest
from sqlalchemy import select

from app.agents.evaluador import tasks
from app.core.config import settings
from app.core.db import SessionLocal
from app.models import Auditoria, CasoDocumento, Documento, Entidad, Respuesta
from app.models.base import Alcance, Origen, Rol
from tests.conftest import login
from tests.test_asignacion import _caso
from tests.test_avances_hdr_documento import _png

FUENTE = "codice_test"


@pytest.fixture(autouse=True)
def _almacen(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "documentos_dir", str(tmp_path))


@pytest.fixture
def cola(monkeypatch):
    encolados = []
    monkeypatch.setattr(tasks.evaluar_respuesta, "delay", encolados.append)
    return encolados


async def _respuesta(*, demanda_id=None, compromiso_id=None, doc=1, origen=Origen.codice):
    async with SessionLocal() as s:
        r = Respuesta(
            demanda_id=demanda_id, compromiso_id=compromiso_id, origen=origen,
            codice_fuente=FUENTE, codice_documento_id=doc,
        )  # fmt: skip
        s.add(r)
        await s.commit()
        return r


def _url(caso_id, respuesta_id):
    return f"/api/casos/{caso_id}/respuestas/{respuesta_id}/documento"


async def _subir(client, caso_id, respuesta_id, contenido=None):
    archivo = {"archivo": ("a.png", contenido if contenido is not None else _png())}
    return await client.post(_url(caso_id, respuesta_id), files=archivo)


async def test_upload_links_every_response_of_that_codice_document_and_queues_evaluations(
    institucion, client, make_user, cola
):
    caso, demanda, compromiso = await _caso(institucion)
    otro_caso, otra_demanda, _ = await _caso(institucion)
    doc = uuid.uuid4().int % 10**9
    a = await _respuesta(demanda_id=demanda.id, doc=doc)
    b = await _respuesta(compromiso_id=compromiso.id, doc=doc)
    distinta = await _respuesta(demanda_id=demanda.id, doc=doc + 1)
    ajena = await _respuesta(demanda_id=otra_demanda.id, doc=doc)
    await login(client, (await make_user()).email)
    r = await _subir(client, caso.id, a.id)
    assert r.status_code == 202, r.text
    assert r.json()["respuestas"] == 2
    doc_id = uuid.UUID(r.json()["documento_id"])
    async with SessionLocal() as s:
        assert (await s.get(Documento, doc_id)).tipo == "respuesta"
        for x in (a, b):
            assert (await s.get(Respuesta, x.id)).documento_id == doc_id
        for x in (distinta, ajena):
            assert (await s.get(Respuesta, x.id)).documento_id is None
        enlaces = (
            await s.scalars(select(CasoDocumento).where(CasoDocumento.documento_id == doc_id))
        ).all()
        assert [(e.caso_id, e.origen) for e in enlaces] == [(caso.id, Origen.manual)]
        assert await s.scalar(
            select(Auditoria.id).where(
                Auditoria.objeto_tipo == "respuesta", Auditoria.objeto_id == str(a.id)
            )
        )
    assert sorted(cola) == sorted([str(a.id), str(b.id)])
    assert (await _subir(client, caso.id, b.id)).status_code == 409


async def test_upload_scope_roles_and_conflict(institucion, client, make_user, cola, monkeypatch):
    caso, demanda, _ = await _caso(institucion)
    otro_caso, _, _ = await _caso(institucion)
    resp = await _respuesta(demanda_id=demanda.id)
    manual = await _respuesta(demanda_id=demanda.id, doc=2, origen=Origen.manual)
    async with SessionLocal() as s:
        otra = Entidad(nombre=f"Otra {uuid.uuid4().hex[:6]}", nivel=Alcance.nacional,
                       origen=Origen.manual)  # fmt: skip
        s.add(otra)
        await s.commit()
    await login(client, (await make_user(institucion_id=otra.id)).email)
    assert (await _subir(client, caso.id, resp.id)).status_code == 404
    await login(client, (await make_user(Rol.entidad, entidad_id=institucion.id)).email)
    assert (await _subir(client, caso.id, resp.id)).status_code == 403
    await login(client, (await make_user()).email)
    assert (await _subir(client, otro_caso.id, resp.id)).status_code == 404
    assert (await _subir(client, caso.id, manual.id)).status_code == 404
    assert (await _subir(client, caso.id, uuid.uuid4())).status_code == 404
    assert (await _subir(client, caso.id, resp.id, b"no es un archivo")).status_code == 422
    monkeypatch.setattr(settings, "documento_max_bytes", 10)
    assert (await _subir(client, caso.id, resp.id)).status_code == 422
    assert cola == []
    async with SessionLocal() as s:
        assert (await s.get(Respuesta, resp.id)).documento_id is None


async def test_ficha_exposes_documento_and_puede_subir(institucion, client, make_user, cola):
    caso, demanda, compromiso = await _caso(institucion)
    sube = await _respuesta(demanda_id=demanda.id, doc=1)
    manual = await _respuesta(compromiso_id=compromiso.id, doc=2, origen=Origen.manual)

    async def filas():
        ficha = (await client.get(f"/api/casos/{caso.id}")).json()
        todas = (
            ficha["demandas"][0]["respuestas"]
            + ficha["acuerdos"][0]["compromisos"][0]["respuestas"]
        )
        return {x["id"]: x for x in todas}

    await login(client, (await make_user()).email)
    f = await filas()
    assert f[str(sube.id)]["documento_id"] is None and f[str(sube.id)]["puede_subir"] is True
    assert f[str(manual.id)]["puede_subir"] is False
    doc_id = (await _subir(client, caso.id, sube.id)).json()["documento_id"]
    f = await filas()
    assert f[str(sube.id)]["documento_id"] == doc_id and f[str(sube.id)]["puede_subir"] is False
    await login(client, (await make_user(Rol.consulta)).email)
    ficha = (await client.get(f"/api/casos/{caso.id}")).json()
    assert ficha["demandas"][0]["respuestas"][0]["puede_subir"] is False
