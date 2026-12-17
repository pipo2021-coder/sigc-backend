import hashlib
import io
import uuid

import pytest
from PIL import Image
from sqlalchemy import delete, func, select

from app.agents import llm
from app.agents.detector import manual as mod
from app.agents.detector import tasks
from app.agents.detector.manual import carga_manual
from app.agents.detector.schema import Deteccion
from app.core.config import settings
from app.core.db import SessionLocal
from app.models import (
    Acuerdo,
    Auditoria,
    Caso,
    CasoDocumento,
    Compromiso,
    Demanda,
    Documento,
    Propuesta,
    Seguimiento,
)
from app.models.base import Alcance, Calidad, Origen, Rol
from app.models.caso import TipoOrigen
from app.models.demanda import EstadoDemanda
from app.services.texto_documento import TextoExtraido
from tests.conftest import codigo_caso, login

TIPOS = ("pliego_caso", "acta_caso", "caso_codice")
PUNTOS = [
    {"texto": "Construir represa", "plazo": "2026-12-31"},
    {"texto": "Entregar tuberías", "plazo": None},
]


def _png() -> bytes:
    b = io.BytesIO()
    Image.new("L", (50, 50), 200).save(b, "PNG")
    return b.getvalue() + uuid.uuid4().bytes


def _llm(tipo):
    det = {"tipo": tipo, "confianza": 0.9, "justificacion": "ok", "puntos": PUNTOS}

    async def completar(sistema, texto, esquema, *, contexto=None):
        return llm.Resultado(Deteccion.model_validate(det), 1, 100)

    return completar


@pytest.fixture(autouse=True)
async def limpio(tmp_path, monkeypatch, institucion):
    monkeypatch.setattr(settings, "documentos_dir", str(tmp_path))
    monkeypatch.setattr(settings, "admin_institucion", institucion.nombre)
    llamadas = []
    monkeypatch.setattr(tasks.carga_manual, "delay", lambda *a: llamadas.append(a))

    async def texto(session, doc):
        return TextoExtraido("Texto del documento", "ocr", 1, False)

    monkeypatch.setattr(mod, "texto_de", texto)
    yield llamadas
    async with SessionLocal() as s:
        await s.execute(delete(Propuesta).where(Propuesta.objeto_tipo.in_(TIPOS)))
        await s.execute(delete(Caso).where(Caso.titulo == "Caso documento"))
        await s.commit()


async def _caso(institucion, estado="acuerdo", demandas=3):
    async with SessionLocal() as session:
        caso = Caso(
            id=uuid.uuid4(),
            codigo=codigo_caso(),
            tipo_origen=TipoOrigen.conflicto,
            titulo="Caso documento",
            estado=estado,
            alcance=Alcance.nacional,
            institucion_propietaria_id=institucion.id,
            origen=Origen.simat,
            calidad=Calidad.original,
        )
        session.add(caso)
        await session.flush()
        for n in range(1, demandas + 1):
            session.add(Demanda(caso_id=caso.id, numero=n, texto=f"d{n}", origen=Origen.simat))
        await session.commit()
        return caso


async def _subir(client, caso_id, tipo, contenido=None):
    data = {"tipo": tipo, **({"caso_id": str(caso_id)} if caso_id else {})}
    return await client.post(
        "/api/documentos/carga", files={"archivo": ("a.png", contenido or _png())}, data=data
    )


async def _proponer(client, caso, tipo, limpio, user, contenido=None):
    r = await _subir(client, caso.id, tipo, contenido)
    assert r.status_code == 202, r.text
    doc_id = r.json()["documento_id"]
    assert limpio[-1] == (doc_id, str(user.id), tipo, None, str(caso.id))
    async with SessionLocal() as s:
        p = await carga_manual(
            s, uuid.UUID(doc_id), user.id, tipo, None, completar=_llm(tipo), caso_id=caso.id
        )
    return doc_id, p


async def test_pliego_on_existing_case_adds_demands(client, make_user, institucion, limpio):
    caso = await _caso(institucion)
    user = await make_user(Rol.analista)
    await login(client, user.email)
    doc_id, p = await _proponer(client, caso, "pliego", limpio, user)
    assert p.objeto_tipo == "pliego_caso" and p.objeto_id == caso.id
    assert p.contenido["documento_id"] == doc_id
    assert [x["texto"] for x in p.contenido["puntos"]] == ["Construir represa", "Entregar tuberías"]
    assert "documento_con_caso" not in p.contenido["revision"]
    async with SessionLocal() as s:
        assert await s.scalar(
            select(CasoDocumento.id).where(
                CasoDocumento.caso_id == caso.id, CasoDocumento.documento_id == uuid.UUID(doc_id)
            )
        )
    lista = (await client.get("/api/propuestas", params={"tipo": "pliego_caso"})).json()
    fila = next(i for i in lista["items"] if i["id"] == str(p.id))
    assert fila["caso"]["codigo"] == caso.codigo
    det = (await client.get(f"/api/propuestas/{p.id}")).json()
    assert det["caso"] == {"id": str(caso.id), "codigo": caso.codigo, "titulo": caso.titulo}
    r = await client.post(f"/api/propuestas/{p.id}/aprobar")
    assert r.status_code == 200, r.text
    async with SessionLocal() as s:
        dem = list(
            await s.scalars(
                select(Demanda).where(Demanda.caso_id == caso.id).order_by(Demanda.numero)
            )
        )
        assert [d.numero for d in dem] == [1, 2, 3, 4, 5]
        assert all(d.origen == Origen.ia and d.calidad == Calidad.validado for d in dem[3:])
        assert str(dem[3].plazo) == "2026-12-31"


async def test_processing_twice_keeps_one_proposal(client, make_user, institucion, limpio):
    # Two queued runs for the same document (re-upload while the first was still running).
    caso = await _caso(institucion)
    user = await make_user(Rol.analista)
    await login(client, user.email)
    doc_id, p = await _proponer(client, caso, "pliego", limpio, user)
    async with SessionLocal() as s:
        otra = await carga_manual(
            s, uuid.UUID(doc_id), user.id, "pliego", None, completar=_llm("pliego"), caso_id=caso.id
        )
        assert otra.id == p.id
        n = await s.scalar(
            select(func.count()).where(
                Propuesta.objeto_id == caso.id, Propuesta.objeto_tipo == "pliego_caso"
            )
        )
    assert n == 1


async def test_acta_on_existing_case_adds_agreement(client, make_user, institucion, limpio):
    caso = await _caso(institucion)
    user = await make_user(Rol.analista)
    await login(client, user.email)
    doc_id, p = await _proponer(client, caso, "acuerdo", limpio, user)
    assert p.objeto_tipo == "acta_caso"
    r = await client.post(
        f"/api/propuestas/{p.id}/corregir",
        json={"correccion": {"fecha_firma": "2026-05-02"}, "motivo": "del acta"},
    )
    assert r.status_code == 200, r.text
    async with SessionLocal() as s:
        a = await s.scalar(select(Acuerdo).where(Acuerdo.caso_id == caso.id))
        assert str(a.documento_id) == doc_id
        assert (a.origen, a.calidad) == (Origen.ia, Calidad.validado)
        comps = list(await s.scalars(select(Compromiso).where(Compromiso.acuerdo_id == a.id)))
        assert len(comps) == 2 and all(c.origen == Origen.ia for c in comps)


async def test_acta_on_existing_case_derives_each_commitment(
    client, make_user, institucion, limpio
):
    from tests.test_asignacion_automatica import _direccion, _unidad_codice

    unidad = await _unidad_codice(institucion.id)
    dire = await _direccion(institucion, unidad)
    caso = await _caso(institucion)
    user = await make_user(Rol.analista)
    await login(client, user.email)
    r = await _subir(client, caso.id, "acuerdo")
    assert r.status_code == 202, r.text
    puntos = [{"texto": "Estudio", "cargo_id": str(dire.id)}, {"texto": "Reunión"}]
    det = {"tipo": "acta", "confianza": 0.9, "justificacion": "ok", "puntos": puntos}

    async def completar(sistema, texto, esquema, *, contexto=None):
        return llm.Resultado(Deteccion.model_validate(det), 1, 100)

    async with SessionLocal() as s:
        p = await carga_manual(
            s, uuid.UUID(r.json()["documento_id"]), user.id, "acuerdo", None,
            completar=completar, caso_id=caso.id,
        )  # fmt: skip
    r = await client.post(
        f"/api/propuestas/{p.id}/corregir",
        json={"correccion": {"fecha_firma": "2026-10-29"}, "motivo": "del acta"},
    )
    assert r.status_code == 200, r.text
    async with SessionLocal() as s:
        a = await s.scalar(select(Acuerdo).where(Acuerdo.caso_id == caso.id))
        comps = {
            c.texto: c
            for c in await s.scalars(select(Compromiso).where(Compromiso.acuerdo_id == a.id))
        }
    assert comps["Estudio"].cargo_competente_id == dire.id
    assert comps["Estudio"].entidad_responsable_id == unidad.id
    assert comps["Reunión"].cargo_competente_id is None


async def test_same_file_twice_is_409(client, make_user, institucion, limpio):
    caso = await _caso(institucion)
    await login(client, (await make_user(Rol.analista)).email)
    contenido = _png()
    primero = await _subir(client, caso.id, "otro", contenido)
    assert primero.status_code == 202
    r = await _subir(client, caso.id, "otro", contenido)
    assert r.status_code == 409 and r.json()["detail"] == "Este documento ya está en el caso."
    # The id travels in a header so a retry can reuse the document (detail stays a string).
    assert r.headers["x-documento-id"] == primero.json()["documento_id"]


async def test_reupload_retries_when_processing_left_no_proposal(
    client, make_user, institucion, limpio
):
    caso = await _caso(institucion)
    await login(client, (await make_user(Rol.analista)).email)
    contenido = _png()
    doc_id = (await _subir(client, caso.id, "pliego", contenido)).json()["documento_id"]
    r = await _subir(client, caso.id, "pliego", contenido)  # first processing never made a proposal
    assert r.status_code == 202 and r.json() == {"documento_id": doc_id}
    assert len(limpio) == 2 and limpio[1][0] == doc_id and limpio[1][-1] == str(caso.id)


async def test_reupload_with_pending_proposal_is_409(client, make_user, institucion, limpio):
    caso = await _caso(institucion)
    user = await make_user(Rol.analista)
    await login(client, user.email)
    contenido = _png()
    await _proponer(client, caso, "pliego", limpio, user, contenido)
    assert (await _subir(client, caso.id, "otro", contenido)).status_code == 409


async def test_invisible_case_is_404_and_stores_nothing(client, make_user, institucion, tmp_path):
    await login(client, (await make_user(Rol.analista)).email)
    contenido = _png()
    r = await _subir(client, uuid.uuid4(), "pliego", contenido)
    assert r.status_code == 404
    async with SessionLocal() as s:
        sha = hashlib.sha256(contenido).hexdigest()
        assert await s.scalar(select(Documento.id).where(Documento.sha256 == sha)) is None
    assert not list(tmp_path.rglob("*.png"))


async def test_duplicate_upload_writes_nothing(client, make_user, institucion, tmp_path):
    caso = await _caso(institucion)
    await login(client, (await make_user(Rol.analista)).email)
    contenido = _png()
    assert (await _subir(client, caso.id, "otro", contenido)).status_code == 202
    antes = sorted(tmp_path.rglob("*"))
    assert (await _subir(client, caso.id, "otro", contenido)).status_code == 409
    assert sorted(tmp_path.rglob("*")) == antes


async def test_acta_upload_with_caso_id_queues_acta_caso(client, make_user, institucion, limpio):
    caso = await _caso(institucion)
    user = await make_user(Rol.analista)
    await login(client, user.email)
    _, p = await _proponer(client, caso, "acta", limpio, user)
    assert p.objeto_tipo == "acta_caso"


async def test_acta_needs_fecha_firma_and_accepts_correction(
    client, make_user, institucion, limpio
):
    caso = await _caso(institucion)
    user = await make_user(Rol.analista)
    await login(client, user.email)
    _, p = await _proponer(client, caso, "acuerdo", limpio, user)
    r = await client.post(f"/api/propuestas/{p.id}/aprobar")
    assert r.status_code == 422 and r.json()["detail"] == "Indique la fecha de firma del acta."
    async with SessionLocal() as s:
        assert await s.scalar(select(Acuerdo.id).where(Acuerdo.caso_id == caso.id)) is None
    r = await client.post(
        f"/api/propuestas/{p.id}/corregir",
        json={"correccion": {"fecha_firma": "2026-05-02", "lugar": "La Paz"}, "motivo": "del acta"},
    )
    assert r.status_code == 200, r.text
    async with SessionLocal() as s:
        a = await s.scalar(select(Acuerdo).where(Acuerdo.caso_id == caso.id))
        assert (str(a.fecha_firma), a.lugar) == ("2026-05-02", "La Paz")


async def test_acta_uses_the_date_written_on_it(client, make_user, institucion, limpio):
    # Drill 05/11: the acta said "a 5 de noviembre" (fecha_documento) and approval still asked.
    from datetime import timedelta

    from app.core.dates import hoy_la_paz

    caso = await _caso(institucion)
    user = await make_user(Rol.analista)
    await login(client, user.email)
    _, p = await _proponer(client, caso, "acta", limpio, user)
    escrita = hoy_la_paz() - timedelta(days=2)
    async with SessionLocal() as s:
        fila = await s.get(Propuesta, p.id)
        fila.contenido = {**fila.contenido, "fecha_documento": str(escrita)}
        await s.commit()
    r = await client.post(f"/api/propuestas/{p.id}/aprobar")
    assert r.status_code == 200, r.text
    async with SessionLocal() as s:
        a = await s.scalar(select(Acuerdo).where(Acuerdo.caso_id == caso.id))
        assert a.fecha_firma == escrita


async def test_patch_acuerdo(client, make_user, institucion):
    caso = await _caso(institucion)
    async with SessionLocal() as s:
        a = Acuerdo(caso_id=caso.id, origen=Origen.ia, calidad=Calidad.original)
        s.add(a)
        await s.commit()
    await login(client, (await make_user(Rol.analista)).email)
    r = await client.patch(
        f"/api/acuerdos/{a.id}", json={"fecha_firma": "2026-06-01", "lugar": "Oruro"}
    )
    assert r.status_code == 200, r.text
    async with SessionLocal() as s:
        a2 = await s.get(Acuerdo, a.id)
        assert (str(a2.fecha_firma), a2.lugar, a2.calidad) == (
            "2026-06-01",
            "Oruro",
            Calidad.validado,
        )
        assert await s.scalar(
            select(Auditoria.id).where(
                Auditoria.objeto_tipo == "acuerdo",
                Auditoria.objeto_id == str(a.id),
                Auditoria.accion == "actualizar",
            )
        )
    otra = await make_user(Rol.analista, institucion_id=None)
    await login(client, otra.email)
    assert (await client.patch(f"/api/acuerdos/{a.id}", json={"lugar": "x"})).status_code == 404
    assert (await client.patch(f"/api/acuerdos/{uuid.uuid4()}", json={})).status_code == 404


async def test_other_types_only_link(client, make_user, institucion, limpio):
    caso = await _caso(institucion)
    await login(client, (await make_user(Rol.analista)).email)
    n = len(limpio)
    r = await _subir(client, caso.id, "evidencia")
    assert r.status_code == 202 and len(limpio) == n
    async with SessionLocal() as s:
        doc = await s.get(Documento, uuid.UUID(r.json()["documento_id"]))
        assert doc.tipo == "evidencia"
        assert await s.scalar(select(CasoDocumento.id).where(CasoDocumento.caso_id == caso.id))
    assert (await _subir(client, None, "evidencia")).status_code == 422  # needs a case


async def test_pliego_on_a_case_in_vigilancia_reactivates_it(
    client, make_user, institucion, limpio
):
    caso = await _caso(institucion, estado="vigilancia", demandas=1)
    user = await make_user(Rol.analista)
    await login(client, user.email)
    _, p = await _proponer(client, caso, "pliego", limpio, user)
    r = await client.post(f"/api/propuestas/{p.id}/aprobar")
    assert r.status_code == 200, r.text
    async with SessionLocal() as s:
        assert (await s.get(Caso, caso.id)).estado == "en_atencion"
        n = await s.scalar(select(func.count()).where(Demanda.caso_id == caso.id))
        (seg,) = await s.scalars(select(Seguimiento).where(Seguimiento.caso_id == caso.id))
    assert n == 3 and seg.reactiva and seg.situacion.startswith("Reactivado por pliego nuevo")


async def test_pliego_correction_marks_unfulfilled_items(client, make_user, institucion, limpio):
    caso = await _caso(institucion, estado="vigilancia", demandas=1)
    async with SessionLocal() as s:
        d = await s.scalar(select(Demanda).where(Demanda.caso_id == caso.id))
        d.estado = EstadoDemanda.cumplida
        await s.commit()
    user = await make_user(Rol.analista)
    await login(client, user.email)
    _, p = await _proponer(client, caso, "pliego", limpio, user)
    inc = [{"tipo": "demanda", "id": str(d.id), "motivo": "fuera_de_plazo"}]
    r = await client.post(
        f"/api/propuestas/{p.id}/corregir",
        json={"correccion": {"incumplidos": inc}, "motivo": "No se cumplió"},
    )
    assert r.status_code == 200, r.text
    async with SessionLocal() as s:
        assert (await s.get(Demanda, d.id)).estado == EstadoDemanda.incumplida


async def test_acta_on_a_case_in_vigilancia_reactivates_it(client, make_user, institucion, limpio):
    caso = await _caso(institucion, estado="vigilancia", demandas=1)
    user = await make_user(Rol.analista)
    await login(client, user.email)
    _, p = await _proponer(client, caso, "acta", limpio, user)
    r = await client.post(
        f"/api/propuestas/{p.id}/corregir",
        json={"correccion": {"fecha_firma": "2026-05-02"}, "motivo": "del acta"},
    )
    assert r.status_code == 200, r.text
    async with SessionLocal() as s:
        assert (await s.get(Caso, caso.id)).estado == "en_atencion"
        segs = list(await s.scalars(select(Seguimiento).where(Seguimiento.caso_id == caso.id)))
    (seg,) = [x for x in segs if x.reactiva]  # plus the acta's reading (E12)
    assert seg.situacion.endswith("acta subida al caso")


async def test_incumplidos_on_an_active_case_are_refused(client, make_user, institucion, limpio):
    caso = await _caso(institucion, demandas=1)
    async with SessionLocal() as s:
        d = await s.scalar(select(Demanda).where(Demanda.caso_id == caso.id))
    user = await make_user(Rol.analista)
    await login(client, user.email)
    _, p = await _proponer(client, caso, "acta", limpio, user)
    inc = [{"tipo": "demanda", "id": str(d.id), "motivo": "otro"}]
    r = await client.post(
        f"/api/propuestas/{p.id}/corregir",
        json={
            "correccion": {"fecha_firma": "2026-05-02", "incumplidos": inc},
            "motivo": "del acta",
        },
    )
    assert r.status_code == 409
    assert r.json()["detail"] == "Solo un caso en vigilancia se puede reactivar."
    async with SessionLocal() as s:
        n = await s.scalar(select(func.count()).where(Acuerdo.caso_id == caso.id))
    assert n == 0


async def test_caso_codice_refuses_document_already_in_a_case(
    client, make_user, institucion, limpio
):
    caso = await _caso(institucion)
    user = await make_user(Rol.analista)
    await login(client, user.email)
    doc_id, _ = await _proponer(client, caso, "pliego", limpio, user)
    async with SessionLocal() as s:
        p = await carga_manual(
            s, uuid.UUID(doc_id), user.id, "pliego", None, completar=_llm("pliego")
        )
    assert p.objeto_tipo == "caso_codice"
    r = await client.post(f"/api/propuestas/{p.id}/aprobar")
    assert r.status_code == 409
    assert r.json()["detail"] == f"Este documento ya está en el caso {caso.codigo}."


async def test_acta_on_a_conflicto_case_moves_it_to_acuerdo(client, make_user, institucion, limpio):
    caso = await _caso(institucion, estado="conflicto", demandas=1)
    user = await make_user(Rol.analista)
    await login(client, user.email)
    _, p = await _proponer(client, caso, "acuerdo", limpio, user)
    r = await client.post(
        f"/api/propuestas/{p.id}/corregir",
        json={"correccion": {"fecha_firma": "2026-05-02"}, "motivo": "del acta"},
    )
    assert r.status_code == 200, r.text
    async with SessionLocal() as s:
        assert (await s.get(Caso, caso.id)).estado == "acuerdo"


async def test_pliego_on_a_closed_case_is_refused(client, make_user, institucion, limpio):
    caso = await _caso(institucion, estado="en_atencion", demandas=1)
    user = await make_user(Rol.analista)
    await login(client, user.email)
    _, p = await _proponer(client, caso, "pliego", limpio, user)  # uploaded while open (B2-08)
    async with SessionLocal() as s:
        (await s.get(Caso, caso.id)).estado = "cerrado"
        await s.commit()
    r = await client.post(f"/api/propuestas/{p.id}/aprobar")
    assert r.status_code == 409 and r.json()["detail"] == "El caso está cerrado."


@pytest.fixture
def cola_evaluador(monkeypatch):
    from app.agents.evaluador import tasks as evaluador_tasks

    encolados = []
    monkeypatch.setattr(evaluador_tasks.evaluar_seguimiento, "delay", encolados.append)
    return encolados


async def _seguimientos_de(caso_id):
    async with SessionLocal() as s:
        return list(await s.scalars(select(Seguimiento).where(Seguimiento.caso_id == caso_id)))


async def test_an_acta_on_a_case_with_open_points_is_read_against_them(
    client, make_user, institucion, limpio, cola_evaluador
):
    # E12 (Álvaro, 05/11/2026): the Evaluador links the acta's commitments to the points.
    caso = await _caso(institucion)
    user = await make_user(Rol.analista)
    await login(client, user.email)
    doc_id, p = await _proponer(client, caso, "acta", limpio, user)
    r = await client.post(
        f"/api/propuestas/{p.id}/corregir",
        json={"correccion": {"fecha_firma": "2026-05-02"}, "motivo": "fecha"},
    )
    assert r.status_code == 200, r.text
    (seg,) = [x for x in await _seguimientos_de(caso.id) if x.documento_id is not None]
    assert str(seg.documento_id) == doc_id and seg.situacion.startswith("Acta firmada")
    assert cola_evaluador == [str(seg.id)]


async def test_an_acta_on_a_case_without_open_points_is_not_read(
    client, make_user, institucion, limpio, cola_evaluador
):
    caso = await _caso(institucion, demandas=0)
    user = await make_user(Rol.analista)
    await login(client, user.email)
    _, p = await _proponer(client, caso, "acta", limpio, user)
    r = await client.post(
        f"/api/propuestas/{p.id}/corregir",
        json={"correccion": {"fecha_firma": "2026-05-02"}, "motivo": "fecha"},
    )
    assert r.status_code == 200, r.text
    assert cola_evaluador == []
