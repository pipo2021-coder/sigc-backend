import io
import uuid

import pytest
from PIL import Image

from app.core.config import settings
from app.core.db import SessionLocal
from app.models import Caso, CasoDocumento, Documento, Entidad
from app.models.base import Alcance, Origen, Rol
from app.models.caso import TipoOrigen
from app.services.almacen import guardar_documento
from tests.conftest import codigo_caso, login


@pytest.fixture(autouse=True)
def dir_tmp(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "documentos_dir", str(tmp_path))


def _png() -> bytes:
    b = io.BytesIO()
    Image.new("L", (50, 50), 200).save(b, "PNG")
    return b.getvalue()


async def _caso_con_doc(institucion, ligar=True):
    contenido = _png() + uuid.uuid4().bytes  # trailing bytes keep the sha unique
    async with SessionLocal() as s:
        caso = Caso(
            id=uuid.uuid4(),
            codigo=codigo_caso(),
            tipo_origen=TipoOrigen.pliego,
            titulo="Caso",
            estado="en_atencion",
            alcance=Alcance.nacional,
            institucion_propietaria_id=institucion.id,
            origen=Origen.manual,
        )
        s.add(caso)
        await s.flush()
        doc = await guardar_documento(s, contenido, "pliego")
        if ligar:
            s.add(CasoDocumento(caso_id=caso.id, documento_id=doc.id, origen=Origen.manual))
        await s.commit()
        return caso, doc, contenido


async def test_analista_descarga_y_ficha_lista(client, institucion, make_user):
    caso, doc, contenido = await _caso_con_doc(institucion)
    await login(client, (await make_user(Rol.analista)).email)
    r = await client.get(f"/api/documentos/{doc.id}/archivo")
    assert r.status_code == 200
    assert r.content == contenido
    assert r.headers["content-type"] == "image/png"
    assert r.headers["content-disposition"] == f'attachment; filename="pliego-{caso.codigo}.png"'
    ficha = (await client.get(f"/api/casos/{caso.id}")).json()
    assert [d["id"] for d in ficha["documentos"]] == [str(doc.id)]
    assert ficha["documentos"][0]["tipo"] == "pliego"
    assert ficha["documentos"][0]["metodo_texto"] is None
    assert "texto" not in ficha["documentos"][0]
    t = await client.get(f"/api/documentos/{doc.id}/texto")
    assert t.status_code == 409 and t.json()["detail"] == "El texto todavía no se extrajo."
    async with SessionLocal() as s:  # the request never extracts: the text arrives with the scan
        d = await s.get(Documento, doc.id)
        d.texto_extraido = "hola"
        await s.commit()
    t = await client.get(f"/api/documentos/{doc.id}/texto")
    assert t.status_code == 200 and t.json() == {"texto": "hola"}


async def test_otra_institucion_entidad_y_no_ligado_dan_404(client, institucion, make_user):
    caso, doc, _ = await _caso_con_doc(institucion)
    _, suelto, _ = await _caso_con_doc(institucion, ligar=False)
    async with SessionLocal() as s:
        otra = Entidad(
            nombre=f"Otra {uuid.uuid4().hex[:6]}", nivel=Alcance.nacional, origen=Origen.manual
        )
        s.add(otra)
        await s.commit()
    await login(client, (await make_user(Rol.analista, institucion_id=otra.id)).email)
    assert (await client.get(f"/api/documentos/{doc.id}/archivo")).status_code == 404
    await login(client, (await make_user(Rol.admin)).email)
    assert (await client.get(f"/api/documentos/{suelto.id}/archivo")).status_code == 404
    assert (await client.get(f"/api/documentos/{uuid.uuid4()}/texto")).status_code == 404
    await login(client, (await make_user(Rol.entidad, entidad_id=institucion.id)).email)
    assert (await client.get(f"/api/documentos/{doc.id}/archivo")).status_code == 404
    assert (await client.get(f"/api/documentos/{doc.id}/texto")).status_code == 404


async def test_un_documento_en_validacion_se_ve_antes_de_ligarlo(
    client, institucion, make_user, monkeypatch
):
    # Validación shows a proposal to join a document to a case: it must open before approval.
    from app.models import Propuesta

    _, suelto, contenido = await _caso_con_doc(institucion, ligar=False)
    async with SessionLocal() as s:
        s.add(
            Propuesta(agente="detector", version_prompt="v", objeto_tipo="reactivacion_caso",
                      objeto_id=uuid.uuid4(), contenido={"documento_id": str(suelto.id)})
        )  # fmt: skip
        await s.commit()
    monkeypatch.setattr(settings, "admin_institucion", institucion.nombre)
    await login(client, (await make_user(Rol.analista)).email)
    r = await client.get(f"/api/documentos/{suelto.id}/archivo")
    assert r.status_code == 200 and r.content == contenido
    # Rule 8: another institution's validator still gets 404.
    async with SessionLocal() as s:
        otra = Entidad(nombre=f"O {uuid.uuid4().hex[:6]}", nivel=Alcance.nacional,
                       origen=Origen.manual)  # fmt: skip
        s.add(otra)
        await s.commit()
    await login(client, (await make_user(Rol.analista, institucion_id=otra.id)).email)
    assert (await client.get(f"/api/documentos/{suelto.id}/archivo")).status_code == 404
