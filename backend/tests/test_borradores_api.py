import io
import uuid
from datetime import date, datetime, timedelta
from unittest.mock import patch

import pytest
from PIL import Image
from sqlalchemy import func, select

from app.api.documentos import LIMITE
from app.core.config import settings
from app.core.dates import LA_PAZ, ahora, hoy_la_paz
from app.core.db import SessionLocal
from app.models import (
    Auditoria,
    BorradorRespuesta,
    Caso,
    CasoDocumento,
    Demanda,
    Documento,
    Entidad,
    Escalamiento,
    Propuesta,
    Respuesta,
)
from app.models.base import Alcance, Origen, Rol
from app.models.borrador import EstadoBorrador
from app.models.demanda import EstadoDemanda
from app.services.detalle_propuesta import contexto
from tests.conftest import login
from tests.test_asignacion import _unidad
from tests.test_enlace_responde import _asignada, _ficha_item

TASK = "app.agents.evaluador.tasks.revisar_borrador.delay"


@pytest.fixture(autouse=True)
def dir_tmp(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "documentos_dir", str(tmp_path))


def _png() -> bytes:
    b = io.BytesIO()
    Image.new("L", (50, 50), 200).save(b, "PNG")
    return b.getvalue() + uuid.uuid4().bytes


def _subir(client, demanda_id, contenido=None, **datos):
    return client.post(
        f"/api/demandas/{demanda_id}/borradores",
        files={"archivo": ("secreto-juan.png", contenido or _png(), "image/png")},
        data=datos,
    )


async def _estado_oficial(caso_id, demanda_id):
    async with SessionLocal() as s:
        d = await s.get(Demanda, demanda_id)
        c = await s.get(Caso, caso_id)
        n = await s.scalar(
            select(func.count()).select_from(Escalamiento).where(Escalamiento.caso_id == caso_id)
        )
        return (
            d.estado, d.entidad_responsable_id, d.plazo_interno, d.fecha_atencion,
            n, c.riesgo_calculado, c.riesgo_nivel, c.riesgo_estado, c.riesgo_manual,
        )  # fmt: skip


async def test_enlace_sube_borrador_y_no_toca_nada(client, make_user, institucion):
    _, unidad, caso, demanda, _ = await _asignada(client, make_user, institucion)
    enlace = await make_user(Rol.entidad, entidad_id=unidad.id)
    antes = await _estado_oficial(caso.id, demanda.id)
    await login(client, enlace.email)
    with patch(TASK) as delay:
        r = await _subir(client, demanda.id, comentario="  versión 1 ")
    assert r.status_code == 202
    j = r.json()
    assert j["estado"] == "revisando" and j["revision"] is None
    assert j["comentario"] == "versión 1" and j["autor"] == enlace.nombre
    delay.assert_called_once_with(j["id"])
    async with SessionLocal() as s:
        b = await s.get(BorradorRespuesta, uuid.UUID(j["id"]))
        assert b.estado == EstadoBorrador.revisando and b.entidad_id == unidad.id
        assert b.autor_id == enlace.id
        ligados = await s.scalar(
            select(func.count())
            .select_from(CasoDocumento)
            .where(CasoDocumento.documento_id == b.documento_id)
        )
        assert ligados == 0
        assert (await s.get(Documento, b.documento_id)).tipo == "borrador"
    assert await _estado_oficial(caso.id, demanda.id) == antes


async def test_mismos_bytes_dos_filas(client, make_user, institucion):
    _, unidad, _, demanda, _ = await _asignada(client, make_user, institucion)
    enlace = await make_user(Rol.entidad, entidad_id=unidad.id)
    await login(client, enlace.email)
    contenido = _png()
    with patch(TASK):
        a = await _subir(client, demanda.id, contenido)
        b = await _subir(client, demanda.id, contenido)
    assert a.status_code == b.status_code == 202 and a.json()["id"] != b.json()["id"]
    lista = (await client.get(f"/api/demandas/{demanda.id}/borradores")).json()
    assert [x["id"] for x in lista] == [b.json()["id"], a.json()["id"]]  # newest first


async def test_otra_unidad_e_institucion_404(client, make_user, institucion):
    _, unidad, _, demanda, _ = await _asignada(client, make_user, institucion)
    enlace = await make_user(Rol.entidad, entidad_id=unidad.id)
    await login(client, enlace.email)
    with patch(TASK):
        creado = (await _subir(client, demanda.id)).json()
    hermana = await _unidad(institucion.id)
    ajeno = await make_user(Rol.entidad, entidad_id=hermana.id)
    await login(client, ajeno.email)
    with patch(TASK) as delay:
        assert (await _subir(client, demanda.id)).status_code == 404
    delay.assert_not_called()
    assert (await client.get(f"/api/demandas/{demanda.id}/borradores")).status_code == 404
    assert (await client.get(f"/api/borradores/{creado['id']}/archivo")).status_code == 404
    async with SessionLocal() as s:
        n = await s.scalar(
            select(func.count())
            .select_from(BorradorRespuesta)
            .where(BorradorRespuesta.demanda_id == demanda.id)
        )
        assert n == 1
        otra = Entidad(nombre="Otra", nivel=Alcance.nacional, origen=Origen.manual)
        s.add(otra)
        await s.flush()
        otra_unidad = Entidad(
            nombre="Unidad otra", nivel=Alcance.nacional, origen=Origen.manual, padre_id=otra.id
        )
        s.add(otra_unidad)
        await s.commit()
    foraneo = await make_user(Rol.entidad, entidad_id=otra_unidad.id, institucion_id=otra.id)
    await login(client, foraneo.email)
    assert (await _subir(client, demanda.id)).status_code == 404
    assert (await client.get(f"/api/demandas/{demanda.id}/borradores")).status_code == 404


async def test_analista_lee_pero_no_sube(client, make_user, institucion):
    _, unidad, _, demanda, _ = await _asignada(client, make_user, institucion)
    enlace = await make_user(Rol.entidad, entidad_id=unidad.id)
    contenido = _png()
    await login(client, enlace.email)
    with patch(TASK):
        creado = (await _subir(client, demanda.id, contenido)).json()
    await login(client, (await make_user(Rol.analista)).email)
    assert (await _subir(client, demanda.id)).status_code == 403
    lista = await client.get(f"/api/demandas/{demanda.id}/borradores")
    assert lista.status_code == 200 and [x["id"] for x in lista.json()] == [creado["id"]]
    f = await client.get(f"/api/borradores/{creado['id']}/archivo")
    assert f.status_code == 200 and f.content == contenido
    assert "secreto-juan" not in f.headers["content-disposition"]
    assert f.headers["content-type"] == "image/png"


async def test_enlace_ve_la_revision(client, make_user, institucion):
    _, unidad, _, demanda, _ = await _asignada(client, make_user, institucion)
    enlace = await make_user(Rol.entidad, entidad_id=unidad.id)
    await login(client, enlace.email)
    with patch(TASK):
        creado = (await _subir(client, demanda.id)).json()
    async with SessionLocal() as s:
        b = await s.get(BorradorRespuesta, uuid.UUID(creado["id"]))
        b.estado = EstadoBorrador.listo
        b.revision = {
            "resultado": "parcial",
            "puntos": [{"pedido": "x", "estado": "falta", "cita": None}],
            "falta": ["el monto"],
            "justificacion": "interno",
        }
        await s.commit()
    (item,) = (await client.get(f"/api/demandas/{demanda.id}/borradores")).json()
    assert item["revision"] == {
        "resultado": "parcial",
        "puntos": [{"pedido": "x", "estado": "falta", "cita": None}],
        "falta": ["el monto"],
    }


async def test_cerrada_409_sin_archivo_422_grande_413(client, make_user, institucion, monkeypatch):
    _, unidad, _, demanda, _ = await _asignada(client, make_user, institucion)
    enlace = await make_user(Rol.entidad, entidad_id=unidad.id)
    await login(client, enlace.email)
    r = await client.post(f"/api/demandas/{demanda.id}/borradores", data={"comentario": "x"})
    assert r.status_code == 422
    assert (await _subir(client, demanda.id, comentario="x" * 2001)).status_code == 422
    with monkeypatch.context() as m:
        m.setattr(settings, "documento_max_bytes", 10)
        r = await _subir(client, demanda.id)
    assert r.status_code == 413 and r.json()["detail"] == LIMITE
    for estado in (EstadoDemanda.cumplida, EstadoDemanda.atendida, EstadoDemanda.rechazada):
        async with SessionLocal() as s:
            (await s.get(Demanda, demanda.id)).estado = estado
            await s.commit()
        with patch(TASK) as delay:
            r = await _subir(client, demanda.id)
        assert r.status_code == 409 and r.json()["detail"] == "El punto ya no está abierto."
        delay.assert_not_called()


async def test_ficha_puede_subir_borrador(client, make_user, institucion):
    analista, unidad, caso, demanda, _ = await _asignada(client, make_user, institucion)
    enlace = await make_user(Rol.entidad, entidad_id=unidad.id)
    await login(client, enlace.email)
    ficha = (await client.get(f"/api/casos/{caso.id}")).json()
    assert _ficha_item(ficha, demanda.id)["puede_subir_borrador"] is True
    await login(client, analista.email)
    ficha = (await client.get(f"/api/casos/{caso.id}")).json()
    assert _ficha_item(ficha, demanda.id)["puede_subir_borrador"] is False
    async with SessionLocal() as s:
        (await s.get(Demanda, demanda.id)).estado = EstadoDemanda.cumplida
        await s.commit()
    await login(client, enlace.email)
    ficha = (await client.get(f"/api/casos/{caso.id}")).json()
    assert _ficha_item(ficha, demanda.id)["puede_subir_borrador"] is False


async def test_contexto_revision_previa(make_user, institucion, client):
    _, unidad, caso, demanda, _ = await _asignada(client, make_user, institucion)
    otra = await _unidad(institucion.id)
    autor = await make_user(Rol.entidad, entidad_id=unidad.id)
    t = ahora()
    async with SessionLocal() as s:
        docs = [
            Documento(tipo="borrador", archivo_path="x.pdf", sha256=uuid.uuid4().hex * 2)
            for _ in range(3)
        ]
        s.add_all(docs)
        await s.flush()

        def borrador(ent, doc, resultado, minutos):
            return BorradorRespuesta(
                demanda_id=demanda.id, entidad_id=ent, autor_id=autor.id, documento_id=doc.id,
                estado=EstadoBorrador.listo,
                revision={"resultado": resultado, "puntos": [], "falta": []},
                created_at=t - timedelta(minutes=minutos),
                revisado_at=t - timedelta(minutes=minutos),
            )  # fmt: skip

        s.add_all(
            [
                borrador(unidad.id, docs[0], "parcial", 30),
                borrador(unidad.id, docs[1], "satisface", 20),
                borrador(otra.id, docs[2], "no_satisface", 10),
            ]
        )
        # Replies: one of the drafting unit (after its drafts), one of the other unit sent
        # before its draft, one of a third unit with no draft at all.
        tercera = await _unidad(institucion.id)
        r = Respuesta(demanda_id=demanda.id, entidad_id=unidad.id, cite="1/2026",
                      origen=Origen.manual, created_at=t)  # fmt: skip
        r_antes = Respuesta(demanda_id=demanda.id, entidad_id=otra.id, cite="2/2026",
                            origen=Origen.manual, created_at=t - timedelta(minutes=40))  # fmt: skip
        r_ajena = Respuesta(demanda_id=demanda.id, entidad_id=tercera.id, cite="3/2026",
                            origen=Origen.manual, created_at=t)  # fmt: skip
        s.add_all([r, r_antes, r_ajena])
        await s.flush()
        props = []
        for resp in (r, r_antes, r_ajena):
            p = Propuesta(agente="evaluador", objeto_tipo="evaluacion_respuesta",
                          objeto_id=resp.id, contenido={"caso_id": str(caso.id)})  # fmt: skip
            s.add(p)
            props.append(p)
        await s.commit()
        esperado = {
            "fecha": (t - timedelta(minutes=20)).astimezone(LA_PAZ).date().isoformat(),
            "resultado": "satisface",
        }
        got = [(await contexto(s, p, institucion.id))["evaluacion"]["revision_previa"]
               for p in props]  # fmt: skip
        assert got == [esperado, None, None]


async def _reasignar(demanda_id, entidad_id):
    async with SessionLocal() as s:
        (await s.get(Demanda, demanda_id)).entidad_responsable_id = entidad_id
        await s.commit()


async def test_borrador_de_padre_lo_ve_la_unidad_hija(client, make_user, institucion):
    _, unidad, caso, demanda, _ = await _asignada(client, make_user, institucion)
    hija = await _unidad(unidad.id)
    await _reasignar(demanda.id, hija.id)
    padre = await make_user(Rol.entidad, entidad_id=unidad.id)
    de_hija = await make_user(Rol.entidad, entidad_id=hija.id)
    await login(client, padre.email)
    with patch(TASK):
        creado = (await _subir(client, demanda.id)).json()
    await login(client, de_hija.email)
    lista = (await client.get(f"/api/demandas/{demanda.id}/borradores")).json()
    assert [x["id"] for x in lista] == [creado["id"]]
    assert (await client.get(f"/api/borradores/{creado['id']}/archivo")).status_code == 200
    async with SessionLocal() as s:
        b = await s.get(BorradorRespuesta, uuid.UUID(creado["id"]))
        assert b.entidad_id == hija.id
        b.estado = EstadoBorrador.listo
        b.revision = {"resultado": "parcial", "puntos": [], "falta": []}
        r = Respuesta(demanda_id=demanda.id, entidad_id=hija.id, cite="9/2026",
                      origen=Origen.manual, fecha=hoy_la_paz() + timedelta(days=1))  # fmt: skip
        s.add(r)
        await s.flush()
        p = Propuesta(agente="evaluador", objeto_tipo="evaluacion_respuesta", objeto_id=r.id,
                      contenido={"caso_id": str(caso.id)})  # fmt: skip
        s.add(p)
        await s.commit()
        ev = (await contexto(s, p, institucion.id))["evaluacion"]
        assert ev["revision_previa"]["resultado"] == "parcial"


async def test_borrador_posterior_a_la_fecha_de_la_respuesta_no_cuenta(
    client, make_user, institucion
):
    _, unidad, caso, demanda, _ = await _asignada(client, make_user, institucion)
    enlace = await make_user(Rol.entidad, entidad_id=unidad.id)
    await login(client, enlace.email)
    with patch(TASK):
        creado = (await _subir(client, demanda.id)).json()
    async with SessionLocal() as s:
        b = await s.get(BorradorRespuesta, uuid.UUID(creado["id"]))
        b.estado = EstadoBorrador.listo
        b.revision = {"resultado": "parcial", "puntos": [], "falta": []}
        # the reply is dated yesterday but its row was created after the draft
        r = Respuesta(demanda_id=demanda.id, entidad_id=unidad.id, cite="8/2026",
                      origen=Origen.manual, fecha=hoy_la_paz() - timedelta(days=1),
                      created_at=ahora() + timedelta(minutes=5))  # fmt: skip
        s.add(r)
        await s.flush()
        p = Propuesta(agente="evaluador", objeto_tipo="evaluacion_respuesta", objeto_id=r.id,
                      contenido={"caso_id": str(caso.id)})  # fmt: skip
        s.add(p)
        await s.commit()
        ev = (await contexto(s, p, institucion.id))["evaluacion"]
        assert ev["revision_previa"] is None


async def test_carga_reusa_documento_de_borrador_y_cambia_su_tipo(client, make_user, institucion):
    _, unidad, caso, demanda, _ = await _asignada(client, make_user, institucion)
    enlace = await make_user(Rol.entidad, entidad_id=unidad.id)
    await login(client, enlace.email)
    contenido = _png()
    with patch(TASK):
        creado = (await _subir(client, demanda.id, contenido)).json()
    r = await client.post(
        "/api/documentos/carga",
        files={"archivo": ("x.png", contenido, "image/png")},
        data={"tipo": "respuesta", "caso_id": str(caso.id)},
    )
    assert r.status_code == 202
    async with SessionLocal() as s:
        b = await s.get(BorradorRespuesta, uuid.UUID(creado["id"]))
        assert (await s.get(Documento, b.documento_id)).tipo == "respuesta"


async def test_revision_incompleta_no_rompe_la_lista(client, make_user, institucion):
    _, unidad, _, demanda, _ = await _asignada(client, make_user, institucion)
    enlace = await make_user(Rol.entidad, entidad_id=unidad.id)
    await login(client, enlace.email)
    with patch(TASK):
        creado = (await _subir(client, demanda.id)).json()
    async with SessionLocal() as s:
        b = await s.get(BorradorRespuesta, uuid.UUID(creado["id"]))
        b.estado = EstadoBorrador.listo
        b.revision = {"justificacion": "x"}
        await s.commit()
    r = await client.get(f"/api/demandas/{demanda.id}/borradores")
    assert r.status_code == 200 and r.json()[0]["revision"] is None


async def test_roles_y_otra_institucion(client, make_user, institucion):
    from app.models import Entidad

    _, unidad, _, demanda, _ = await _asignada(client, make_user, institucion)
    enlace = await make_user(Rol.entidad, entidad_id=unidad.id)
    await login(client, enlace.email)
    with patch(TASK):
        creado = (await _subir(client, demanda.id)).json()
    url_l = f"/api/demandas/{demanda.id}/borradores"
    url_f = f"/api/borradores/{creado['id']}/archivo"
    await login(client, (await make_user(Rol.admin)).email)
    assert (await client.get(url_l)).status_code == 200
    assert (await client.get(url_f)).status_code == 200
    assert (await _subir(client, demanda.id)).status_code == 403
    for rol in (Rol.consulta, Rol.autoridad):
        await login(client, (await make_user(rol)).email)
        assert (await client.get(url_l)).status_code == 404
        assert (await client.get(url_f)).status_code == 404
        assert (await _subir(client, demanda.id)).status_code == 403
    async with SessionLocal() as s:
        otra = Entidad(nombre="Otra inst", nivel=Alcance.nacional, origen=Origen.manual)
        s.add(otra)
        await s.commit()
    ajeno = await make_user(Rol.analista, institucion_id=otra.id)
    await login(client, ajeno.email)
    assert (await client.get(url_l)).status_code == 404
    assert (await client.get(url_f)).status_code == 404


async def test_lista_no_muestra_borradores_de_otra_unidad(client, make_user, institucion):
    _, unidad, _, demanda, _ = await _asignada(client, make_user, institucion)
    otra = await _unidad(institucion.id)
    enlace_a = await make_user(Rol.entidad, entidad_id=unidad.id)
    enlace_b = await make_user(Rol.entidad, entidad_id=otra.id)
    await login(client, enlace_a.email)
    with patch(TASK):
        de_a = (await _subir(client, demanda.id)).json()
    await _reasignar(demanda.id, otra.id)
    await login(client, enlace_b.email)
    with patch(TASK):
        de_b = (await _subir(client, demanda.id)).json()
    lista = (await client.get(f"/api/demandas/{demanda.id}/borradores")).json()
    assert [x["id"] for x in lista] == [de_b["id"]] and de_a["id"] not in str(lista)


async def test_ficha_puede_ver_borradores(client, make_user, institucion):
    analista, unidad, caso, demanda, _ = await _asignada(client, make_user, institucion)
    enlace = await make_user(Rol.entidad, entidad_id=unidad.id)
    await login(client, analista.email)
    ficha = (await client.get(f"/api/casos/{caso.id}")).json()
    assert all(d["puede_ver_borradores"] is True for d in ficha["demandas"])
    async with SessionLocal() as s:
        (await s.get(Demanda, demanda.id)).estado = EstadoDemanda.cumplida
        await s.commit()
    await login(client, enlace.email)
    item = _ficha_item((await client.get(f"/api/casos/{caso.id}")).json(), demanda.id)
    assert item["puede_subir_borrador"] is False and item["puede_ver_borradores"] is True
    hermana = await _unidad(institucion.id)
    async with SessionLocal() as s:
        propia = Demanda(
            caso_id=caso.id, numero=99, texto="Otro punto", origen=Origen.manual,
            entidad_responsable_id=hermana.id,
        )  # fmt: skip
        s.add(propia)
        await s.commit()
        propia_id = propia.id
    ajeno = await make_user(Rol.entidad, entidad_id=hermana.id)
    await login(client, ajeno.email)
    ficha = (await client.get(f"/api/casos/{caso.id}")).json()
    assert _ficha_item(ficha, demanda.id)["puede_ver_borradores"] is False
    assert _ficha_item(ficha, propia_id)["puede_ver_borradores"] is True


async def test_subida_de_borrador_deja_auditoria(client, make_user, institucion):
    _, unidad, _, demanda, _ = await _asignada(client, make_user, institucion)
    enlace = await make_user(Rol.entidad, entidad_id=unidad.id)
    await login(client, enlace.email)
    with patch(TASK):
        await _subir(client, demanda.id, _png())
    async with SessionLocal() as s:
        filas = list(await s.scalars(select(Auditoria).where(Auditoria.objeto_tipo == "documento")))
    assert [f for f in filas if (f.despues or {}).get("demanda_id") == str(demanda.id)]


async def test_si_falla_el_encolado_la_fila_queda_en_error(client, make_user, institucion):
    _, unidad, _, demanda, _ = await _asignada(client, make_user, institucion)
    enlace = await make_user(Rol.entidad, entidad_id=unidad.id)
    await login(client, enlace.email)
    with patch(TASK, side_effect=RuntimeError("redis down")):
        r = await _subir(client, demanda.id)
    assert r.status_code == 202 and r.json()["estado"] == "error"
    async with SessionLocal() as s:
        b = await s.get(BorradorRespuesta, uuid.UUID(r.json()["id"]))
        assert b.estado == EstadoBorrador.error


async def test_fecha_de_revision_previa_es_la_de_la_paz(make_user, institucion, client):
    from app.core.dates import LA_PAZ

    _, unidad, caso, demanda, _ = await _asignada(client, make_user, institucion)
    autor = await make_user(Rol.entidad, entidad_id=unidad.id)
    t = datetime(2026, 10, 20, 21, 0, tzinfo=LA_PAZ)  # already the 21st in UTC
    async with SessionLocal() as s:
        doc = Documento(tipo="borrador", archivo_path="x.pdf", sha256=uuid.uuid4().hex * 2)
        s.add(doc)
        await s.flush()
        s.add(BorradorRespuesta(
            demanda_id=demanda.id, entidad_id=unidad.id, autor_id=autor.id, documento_id=doc.id,
            estado=EstadoBorrador.listo, created_at=t, revisado_at=None,
            revision={"resultado": "parcial", "puntos": [], "falta": []},
        ))  # fmt: skip
        r = Respuesta(demanda_id=demanda.id, entidad_id=unidad.id, cite="7/2026",
                      origen=Origen.manual, fecha=date(2026, 10, 21))  # fmt: skip
        s.add(r)
        await s.flush()
        p = Propuesta(agente="evaluador", objeto_tipo="evaluacion_respuesta", objeto_id=r.id,
                      contenido={"caso_id": str(caso.id)})  # fmt: skip
        s.add(p)
        await s.commit()
        ev = (await contexto(s, p, institucion.id))["evaluacion"]
        assert ev["revision_previa"]["fecha"] == "2026-10-20"
