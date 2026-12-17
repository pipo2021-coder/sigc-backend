import io
import uuid

import pytest
from PIL import Image

from app.core.config import settings
from app.models.base import Rol
from tests.conftest import login
from tests.test_asignacion import _unidad
from tests.test_enlace_responde import _asignada


def _png() -> bytes:
    b = io.BytesIO()
    Image.new("L", (50, 50), 200).save(b, "PNG")
    return b.getvalue() + uuid.uuid4().bytes


@pytest.fixture(autouse=True)
def _almacen(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "documentos_dir", str(tmp_path))


async def _subir(client, tipo, caso_id=None):
    data = {"tipo": tipo, **({"caso_id": str(caso_id)} if caso_id else {})}
    return await client.post(
        "/api/documentos/carga", files={"archivo": ("a.png", _png())}, data=data
    )


async def test_enlace_sube_prueba_a_su_caso(client, make_user, institucion):
    _, unidad, caso, *_ = await _asignada(client, make_user, institucion)
    enlace = await make_user(Rol.entidad, entidad_id=unidad.id)
    await login(client, enlace.email)
    for tipo in ("evidencia", "respuesta"):
        r = await _subir(client, tipo, caso.id)
        assert r.status_code == 202 and r.json()["documento_id"]


async def test_enlace_no_sube_a_caso_ajeno(client, make_user, institucion):
    _, _, caso, *_ = await _asignada(client, make_user, institucion)
    hermana = await _unidad(institucion.id)
    ajeno = await make_user(Rol.entidad, entidad_id=hermana.id)
    await login(client, ajeno.email)
    assert (await _subir(client, "evidencia", caso.id)).status_code == 404


async def test_enlace_no_sube_otros_tipos_ni_sin_caso(client, make_user, institucion):
    _, unidad, caso, *_ = await _asignada(client, make_user, institucion)
    enlace = await make_user(Rol.entidad, entidad_id=unidad.id)
    await login(client, enlace.email)
    for tipo in ("pliego", "acta", "acuerdo", "otro"):
        assert (await _subir(client, tipo, caso.id)).status_code == 403
    assert (await _subir(client, "evidencia")).status_code == 403


async def test_consulta_sigue_sin_subir(client, make_user, institucion):
    _, _, caso, *_ = await _asignada(client, make_user, institucion)
    u = await make_user(Rol.consulta)
    await login(client, u.email)
    assert (await _subir(client, "evidencia", caso.id)).status_code == 403
