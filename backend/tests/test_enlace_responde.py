import uuid
from datetime import date, timedelta

from app.core.dates import hoy_la_paz
from app.core.db import SessionLocal
from app.models import CasoDocumento, Compromiso, Documento, Respuesta
from app.models.base import Origen, Rol
from app.models.demanda import EstadoCompromiso
from tests.conftest import login
from tests.test_asignacion import _caso, _cuerpo, _unidad
from tests.test_devolucion import _devolver
from tests.test_escalamiento import T0, H, _compromiso_con_entidad, _esc, _escenario, _run


async def _asignada(client, make_user, institucion):
    analista = await make_user(Rol.analista)
    await login(client, analista.email)
    unidad = await _unidad(institucion.id)
    caso, demanda, compromiso = await _caso(institucion)
    for o, t in ((demanda, "demanda"), (compromiso, "compromiso")):
        await client.post("/api/asignaciones", json=_cuerpo(o.id, unidad.id, tipo=t))
    return analista, unidad, caso, demanda, compromiso


def _ficha_item(ficha, demanda_id):
    return next(d for d in ficha["demandas"] if d["id"] == str(demanda_id))


async def test_devolucion_queda_marcada_hasta_reasignar(client, make_user, institucion):
    analista, unidad, caso, demanda, _ = await _asignada(client, make_user, institucion)
    enlace = await make_user(Rol.entidad, entidad_id=unidad.id)
    await login(client, enlace.email)
    await client.post("/api/asignaciones/devolver", json=_devolver(demanda.id))
    await login(client, analista.email)
    ficha = (await client.get(f"/api/casos/{caso.id}")).json()
    dev = _ficha_item(ficha, demanda.id)["devolucion"]
    assert dev["motivo"] == "no_es_competencia" and dev["fecha"]
    await client.post("/api/asignaciones", json=_cuerpo(demanda.id, unidad.id))
    ficha = (await client.get(f"/api/casos/{caso.id}")).json()
    assert _ficha_item(ficha, demanda.id)["devolucion"] is None


async def test_enlace_registra_respuesta_de_su_unidad(client, make_user, institucion):
    _, unidad, _, demanda, _ = await _asignada(client, make_user, institucion)
    enlace = await make_user(Rol.entidad, entidad_id=unidad.id)
    await login(client, enlace.email)
    r = await client.post(
        "/api/respuestas",
        json={
            "demanda_id": str(demanda.id),
            "cite": "MMAyA-1/2026",
            "fecha": hoy_la_paz().isoformat(),
        },
    )
    assert r.status_code == 201
    async with SessionLocal() as s:
        resp = await s.get(Respuesta, uuid.UUID(r.json()["id"]))
        assert resp.evaluacion is None


async def test_respuesta_con_fecha_futura_se_rechaza(client, make_user, institucion):
    _, unidad, _, demanda, _ = await _asignada(client, make_user, institucion)
    enlace = await make_user(Rol.entidad, entidad_id=unidad.id)
    await login(client, enlace.email)
    manana = (hoy_la_paz() + timedelta(days=1)).isoformat()
    r = await client.post(
        "/api/respuestas", json={"demanda_id": str(demanda.id), "cite": "X-1/2026", "fecha": manana}
    )
    assert r.status_code == 422


async def test_enlace_no_responde_item_ajeno(client, make_user, institucion):
    _, unidad, _, demanda, _ = await _asignada(client, make_user, institucion)
    hermana = await _unidad(institucion.id)
    ajeno = await make_user(Rol.entidad, entidad_id=hermana.id)
    await login(client, ajeno.email)
    r = await client.post(
        "/api/respuestas",
        json={"demanda_id": str(demanda.id), "cite": "X", "fecha": hoy_la_paz().isoformat()},
    )
    assert r.status_code == 404


async def _documento(caso_id):
    async with SessionLocal() as s:
        doc = Documento(tipo="otro", archivo_path="x.pdf", sha256=uuid.uuid4().hex * 2)
        s.add(doc)
        await s.flush()
        s.add(CasoDocumento(caso_id=caso_id, documento_id=doc.id, origen=Origen.manual))
        await s.commit()
        return doc.id


async def test_enlace_confirma_compromiso_con_prueba(client, make_user, institucion):
    caso, *_ = await _escenario(institucion, plazo=date(2026, 11, 30))
    k, enlace = await _compromiso_con_entidad(institucion, caso, make_user, date(2026, 10, 28))
    await _run(T0)
    await _run(T0 + 24 * H)
    assert len(await _esc(k.id)) == 1
    doc = await _documento(caso.id)
    await login(client, enlace.email)
    r = await client.post(f"/api/compromisos/{k.id}/cumplir", json={"documento_id": str(doc)})
    assert r.status_code == 200
    async with SessionLocal() as s:
        assert (await s.get(Compromiso, k.id)).estado == EstadoCompromiso.cumplido
    await _run(T0 + 25 * H)
    assert (await _esc(k.id))[0].resuelto_at == T0 + 25 * H


async def test_enlace_no_confirma_ajeno(client, make_user, institucion):
    _, unidad, caso, _, compromiso = await _asignada(client, make_user, institucion)
    hermana = await _unidad(institucion.id)
    ajeno = await make_user(Rol.entidad, entidad_id=hermana.id)
    doc = await _documento(caso.id)
    await login(client, ajeno.email)
    r = await client.post(
        f"/api/compromisos/{compromiso.id}/cumplir", json={"documento_id": str(doc)}
    )
    assert r.status_code == 404


async def test_compromiso_caso_para_el_aviso(client, make_user, institucion):
    _, unidad, caso, _, compromiso = await _asignada(client, make_user, institucion)
    enlace = await make_user(Rol.entidad, entidad_id=unidad.id)
    await login(client, enlace.email)
    r = await client.get(f"/api/compromisos/{compromiso.id}/caso")
    assert r.status_code == 200 and r.json() == {"caso_id": str(caso.id)}
    hermana = await _unidad(institucion.id)
    ajeno = await make_user(Rol.entidad, entidad_id=hermana.id)
    await login(client, ajeno.email)
    assert (await client.get(f"/api/compromisos/{compromiso.id}/caso")).status_code == 404


async def test_consulta_no_responde(client, make_user, institucion):
    _, _, _, demanda, _ = await _asignada(client, make_user, institucion)
    consulta = await make_user(Rol.consulta)
    await login(client, consulta.email)
    r = await client.post(
        "/api/respuestas",
        json={"demanda_id": str(demanda.id), "cite": "X", "fecha": hoy_la_paz().isoformat()},
    )
    assert r.status_code == 403
