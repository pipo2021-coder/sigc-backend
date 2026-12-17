import uuid

import pytest
from sqlalchemy import delete, select

from app.agents.detector import manual as mod
from app.agents.detector.agent import run as detect
from app.agents.detector.manual import carga_manual
from app.core.config import settings
from app.core.db import SessionLocal
from app.models import (
    Acuerdo,
    Caso,
    CasoDocumento,
    CasoHdr,
    Demanda,
    Propuesta,
    Seguimiento,
    StagingCodiceDocumento,
)
from app.models.base import Rol
from app.services.texto_documento import TextoExtraido
from tests.conftest import login
from tests.test_asignacion import _caso
from tests.test_carga_manual import _llm as _llm_manual
from tests.test_carga_manual import _png
from tests.test_detector import PLIEGO, _doc, _hdr, _llm
from tests.test_parecidos import _org

TIPOS = ("caso_codice", "reactivacion_caso")


@pytest.fixture(autouse=True)
async def limpio(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "documentos_dir", str(tmp_path))

    async def texto(session, doc):
        return TextoExtraido("Pliego de regantes", "ocr", 1, False)

    monkeypatch.setattr(mod, "texto_de", texto)

    async def borrar():
        async with SessionLocal() as s:
            await s.execute(delete(Propuesta).where(Propuesta.objeto_tipo.in_(TIPOS)))
            await s.execute(delete(StagingCodiceDocumento))
            await s.execute(delete(Caso).where(Caso.codice_expediente.like("codice2:R%")))
            await s.commit()

    await borrar()
    yield
    await borrar()


@pytest.fixture
def duena(institucion, monkeypatch):
    monkeypatch.setattr(settings, "admin_institucion", institucion.nombre)
    return institucion


def _nur():
    return f"R{uuid.uuid4().hex[:8]}"


async def _propuestas(tipo=None):
    async with SessionLocal() as s:
        q = select(Propuesta).where(Propuesta.objeto_tipo.in_((tipo,) if tipo else TIPOS))
        return list(await s.scalars(q.order_by(Propuesta.created_at)))


async def _detectar(*docs, det=None):
    async with SessionLocal() as s:
        s.add_all(docs)
        await s.commit()
        return await detect(s, _llm(det or PLIEGO), _hdr())


async def _en_vigilancia(duena, nur=None):
    """A standby case of the ministry, with its demanding organization (and HDR)."""
    caso, _, _ = await _caso(duena, estado="vigilancia")
    nombre, _ = await _org(caso.id)
    if nur:
        async with SessionLocal() as s:
            s.add(CasoHdr(caso_id=caso.id, fuente="codice2", nur=nur, origen="manual"))
            await s.commit()
    return caso, nombre


async def test_petition_of_an_organization_in_standby_proposes_reactivation(duena):
    caso, nombre = await _en_vigilancia(duena)
    nur = _nur()
    await _detectar(_doc(1, nur, "Pliego petitorio"), det=PLIEGO | {"organizacion": nombre})
    (p,) = await _propuestas()
    c = p.contenido
    assert p.objeto_tipo == "reactivacion_caso" and p.objeto_id == caso.id
    assert c["caso_destino"] == str(caso.id) and c["motivo"] == "organizacion"
    assert c["candidatos"] == [
        {"id": str(caso.id), "codigo": caso.codigo, "titulo": caso.titulo, "estado": "vigilancia"}
    ]
    assert c["disparador"] == "pliego" and c["referencia"] == "Pliego petitorio"
    assert c["deteccion_original"]["nur"] == nur and c["codice_documento_id"]
    assert c["deteccion_original"]["deteccion"]["puntos"][0]["texto"] == "Construir la represa"


async def test_two_similar_cases_make_one_proposal_with_candidates(duena):
    viejo, nombre = await _en_vigilancia(duena)
    nuevo, _, _ = await _caso(duena, estado="vigilancia", municipio_ine="031601")  # Tiraque
    await _detectar(_doc(1, _nur(), "Pliego petitorio"), det=PLIEGO | {"organizacion": nombre})
    (p,) = await _propuestas()
    # The organization is the stronger signal: its case goes first, though it is older.
    assert [x["id"] for x in p.contenido["candidatos"]] == [str(viejo.id), str(nuevo.id)]
    assert p.contenido["caso_destino"] == str(viejo.id) and p.objeto_id == viejo.id
    assert p.contenido["motivo"] == "organizacion"


async def test_municipality_only_match(duena):
    caso, _, _ = await _caso(duena, estado="vigilancia", municipio_ine="031601")  # Tiraque
    await _detectar(_doc(1, _nur(), "Pliego petitorio"))
    (p,) = await _propuestas()
    assert p.contenido["caso_destino"] == str(caso.id) and p.contenido["motivo"] == "municipio"


async def test_case_created_from_codice_reactivates_on_a_new_document(client, make_user, duena):
    nur = _nur()
    await _detectar(_doc(1, nur, "Pliego petitorio"))
    (p,) = await _propuestas()
    async with SessionLocal() as s:  # the scan is read before anyone can approve
        (await s.get(Propuesta, p.id)).contenido = {**p.contenido, "escaneo": {}}
        await s.commit()
    assert (await _aprobar(client, make_user, p.id)).status_code == 200
    async with SessionLocal() as s:
        caso = await s.scalar(select(Caso).where(Caso.codice_expediente == f"codice2:{nur}"))
        caso.estado = "vigilancia"
        await s.commit()
    await _detectar(_doc(2, nur, "Pliego petitorio, nuevos puntos"))
    nueva = (await _propuestas("reactivacion_caso"))[0]
    assert nueva.contenido["motivo"] == "hdr" and nueva.objeto_id == caso.id
    await _detectar()
    assert len(await _propuestas("reactivacion_caso")) == 1


async def test_hdr_motive_cannot_become_a_new_case(client, make_user, duena):
    nur = _nur()
    caso, _ = await _en_vigilancia(duena, nur)
    await _detectar(_doc(1, nur, "Pliego petitorio"))
    (p,) = await _propuestas()
    r = await _aprobar(client, make_user, p.id, {"crear_nuevo": True})
    assert r.status_code == 422
    assert r.json()["detail"] == (
        "Esta hoja de ruta ya tiene un caso: únala a ese caso o rechace la propuesta."
    )
    async with SessionLocal() as s:
        (await s.get(Caso, caso.id)).estado = "cerrado"
        await s.commit()
    r = await client.post(f"/api/propuestas/{p.id}/aprobar")
    assert r.json()["detail"] == "El caso está cerrado; rechace la propuesta."


async def test_new_case_correction_and_scoped_destination(client, make_user, duena):
    _, nombre = await _en_vigilancia(duena)
    nur = _nur()
    await _detectar(_doc(1, nur, "Pliego petitorio"), det=PLIEGO | {"organizacion": nombre})
    (p,) = await _propuestas()
    r = await _aprobar(client, make_user, p.id, {"caso": {"titulo": "Otro título"}})
    assert r.status_code == 422  # a case correction only goes with crear_nuevo
    ajeno, _, _ = await _caso(await _otra(), estado="vigilancia")
    r = await client.post(
        f"/api/propuestas/{p.id}/corregir",
        json={"correccion": {"caso_destino": str(ajeno.id)}, "motivo": "Es otro"},
    )
    assert r.status_code == 404
    r = await client.post(
        f"/api/propuestas/{p.id}/corregir",
        json={"correccion": {"crear_nuevo": True, "caso": {"titulo": "Otro título"}},
              "motivo": "Es otro"},
    )  # fmt: skip
    assert r.status_code == 200, r.text
    async with SessionLocal() as s:
        nuevo = await s.scalar(select(Caso).where(Caso.codice_expediente == f"codice2:{nur}"))
        assert nuevo.titulo == "Otro título"


async def _otra():
    from app.models import Entidad
    from app.models.base import Alcance, Origen

    async with SessionLocal() as s:
        e = Entidad(
            nombre=f"Otra {uuid.uuid4().hex[:6]}", nivel=Alcance.nacional, origen=Origen.manual
        )
        s.add(e)
        await s.commit()
        return e


async def test_running_twice_and_a_second_document_keep_one_proposal(duena):
    _, nombre = await _en_vigilancia(duena)
    nur, det = _nur(), PLIEGO | {"organizacion": nombre}
    await _detectar(_doc(1, nur, "Pliego petitorio"), _doc(2, nur, "Pliego, anexo"), det=det)
    async with SessionLocal() as s:  # an edit: the documents are evaluated again
        for f in await s.scalars(select(StagingCodiceDocumento)):
            f.evaluacion = None
        await s.commit()
    await _detectar(det=det)
    assert len(await _propuestas()) == 1


async def test_new_document_on_the_hdr_of_a_case_in_standby(duena):
    nur = _nur()
    caso, _ = await _en_vigilancia(duena, nur)
    await _detectar(_doc(1, nur, "Pliego petitorio"), _doc(2, nur, "Pliego petitorio, anexo"))
    await _detectar()
    ps = await _propuestas()
    assert [p.objeto_tipo for p in ps] == ["reactivacion_caso", "reactivacion_caso"]
    assert {p.contenido["motivo"] for p in ps} == {"hdr"}
    assert {p.contenido["disparador"] for p in ps} == {"documento"}
    assert all(p.objeto_id == caso.id for p in ps)


async def test_hdr_of_an_active_case_is_still_a_duplicate(duena):
    nur = _nur()
    caso, _ = await _en_vigilancia(duena, nur)
    async with SessionLocal() as s:
        (await s.get(Caso, caso.id)).estado = "en_atencion"
        await s.commit()
    await _detectar(_doc(1, nur, "Pliego petitorio"))
    assert await _propuestas() == []


async def _aprobar(client, make_user, pid, correccion=None):
    await login(client, (await make_user(Rol.analista)).email)
    if correccion is None:
        return await client.post(f"/api/propuestas/{pid}/aprobar")
    return await client.post(
        f"/api/propuestas/{pid}/corregir", json={"correccion": correccion, "motivo": "Es otro"}
    )


async def test_approving_joins_the_petition_and_reactivates(client, make_user, duena):
    caso, nombre = await _en_vigilancia(duena)
    nur = _nur()
    await _detectar(_doc(1, nur, "Pliego petitorio"), det=PLIEGO | {"organizacion": nombre})
    (p,) = await _propuestas()
    r = await _aprobar(client, make_user, p.id)
    assert r.status_code == 200, r.text
    async with SessionLocal() as s:
        assert (await s.get(Caso, caso.id)).estado == "en_atencion"
        textos = await s.scalars(select(Demanda.texto).where(Demanda.caso_id == caso.id))
        assert "Construir la represa" in list(textos)
        seg = await s.scalar(select(Seguimiento).where(Seguimiento.caso_id == caso.id))
        assert seg.reactiva and "Pliego petitorio" in seg.situacion
        hdr = await s.scalar(select(CasoHdr).where(CasoHdr.nur == nur))
        assert hdr.caso_id == caso.id
    assert await _propuestas("caso_codice") == []


async def test_approving_as_a_new_case(client, make_user, duena):
    caso, nombre = await _en_vigilancia(duena)
    nur = _nur()
    await _detectar(_doc(1, nur, "Pliego petitorio"), det=PLIEGO | {"organizacion": nombre})
    (p,) = await _propuestas()
    r = await _aprobar(client, make_user, p.id, {"crear_nuevo": True})
    assert r.status_code == 200, r.text
    async with SessionLocal() as s:
        nuevo = await s.scalar(select(Caso).where(Caso.codice_expediente == f"codice2:{nur}"))
        assert nuevo.id != caso.id and nuevo.estado == "recibido"
        assert nuevo.institucion_propietaria_id == duena.id
        assert (await s.get(Caso, caso.id)).estado == "vigilancia"


async def test_closed_destination_is_409(client, make_user, duena):
    caso, nombre = await _en_vigilancia(duena)
    await _detectar(_doc(1, _nur(), "Pliego petitorio"), det=PLIEGO | {"organizacion": nombre})
    async with SessionLocal() as s:
        (await s.get(Caso, caso.id)).estado = "cerrado"
        await s.commit()
    (p,) = await _propuestas()
    r = await _aprobar(client, make_user, p.id)
    assert r.status_code == 409
    assert r.json()["detail"] == (
        "El caso está cerrado; apruebe la propuesta como caso nuevo o rechácela."
    )


async def test_active_destination_joins_without_reactivating(client, make_user, duena):
    caso, nombre = await _en_vigilancia(duena)
    nur = _nur()
    await _detectar(_doc(1, nur, "Pliego petitorio"), det=PLIEGO | {"organizacion": nombre})
    async with SessionLocal() as s:
        (await s.get(Caso, caso.id)).estado = "en_atencion"
        demanda = await s.scalar(select(Demanda.id).where(Demanda.caso_id == caso.id))
        await s.commit()
    (p,) = await _propuestas()
    inc = [{"tipo": "demanda", "id": str(demanda), "motivo": "no_ejecutado"}]
    r = await _aprobar(client, make_user, p.id, {"incumplidos": inc})
    assert r.status_code == 422
    assert r.json()["detail"] == "El caso ya no está en vigilancia: no marque ítems incumplidos."
    r = await client.post(f"/api/propuestas/{p.id}/aprobar")
    assert r.status_code == 200, r.text
    async with SessionLocal() as s:
        assert (await s.get(Caso, caso.id)).estado == "en_atencion"
        textos = await s.scalars(select(Demanda.texto).where(Demanda.caso_id == caso.id))
        assert "Construir la represa" in list(textos)
        assert await s.scalar(select(Seguimiento).where(Seguimiento.caso_id == caso.id)) is None
        assert (await s.scalar(select(CasoHdr).where(CasoHdr.nur == nur))).caso_id == caso.id


async def test_other_institution_cannot_see_it(client, make_user, duena):
    _, nombre = await _en_vigilancia(duena)
    await _detectar(_doc(1, _nur(), "Pliego petitorio"), det=PLIEGO | {"organizacion": nombre})
    (p,) = await _propuestas()
    ajeno = await make_user(Rol.analista, institucion_id=None)
    await login(client, ajeno.email)
    assert (await client.get(f"/api/propuestas/{p.id}")).status_code == 404


async def test_manual_upload_follows_the_same_path(client, make_user, duena):
    from app.services.almacen import guardar_documento

    caso, nombre = await _en_vigilancia(duena)
    user = await make_user(Rol.analista)
    async with SessionLocal() as s:
        doc = (await guardar_documento(s, _png(), "pliego")).id
        await s.commit()
        det = PLIEGO | {"organizacion": nombre}
        p = await carga_manual(s, doc, user.id, "pliego", None, completar=_llm_manual(det))
        again = await carga_manual(s, doc, user.id, "pliego", None, completar=_llm_manual(det))
    assert p.objeto_tipo == "reactivacion_caso" and again.id == p.id
    assert p.contenido["documento_id"] == str(doc) and p.objeto_id == caso.id
    await login(client, user.email)
    r = await client.post(f"/api/propuestas/{p.id}/aprobar")
    assert r.status_code == 200, r.text
    async with SessionLocal() as s:
        link = await s.scalar(select(CasoDocumento).where(CasoDocumento.documento_id == doc))
        assert link.caso_id == caso.id
        assert (await s.get(Caso, caso.id)).estado == "en_atencion"


async def test_document_of_another_case_is_refused(client, make_user, duena):
    from app.services.almacen import guardar_documento

    caso, nombre = await _en_vigilancia(duena)
    otro, _, _ = await _caso(duena)
    user = await make_user(Rol.analista)
    async with SessionLocal() as s:
        doc = (await guardar_documento(s, _png(), "pliego")).id
        await s.commit()
        det = PLIEGO | {"organizacion": nombre}
        p = await carga_manual(s, doc, user.id, "pliego", None, completar=_llm_manual(det))
        s.add(CasoDocumento(caso_id=otro.id, documento_id=doc, origen="manual"))
        await s.commit()
    await login(client, user.email)
    r = await client.post(f"/api/propuestas/{p.id}/aprobar")
    assert r.status_code == 409
    assert r.json()["detail"] == f"Este documento ya está en el caso {otro.codigo}."
    async with SessionLocal() as s:
        assert (await s.get(Caso, caso.id)).estado == "vigilancia"


async def test_joining_an_acta_without_date_asks_for_it(client, make_user, duena):
    nur = _nur()
    caso, _ = await _en_vigilancia(duena, nur)  # an acta joins through its HDR only
    await _detectar(
        _doc(1, nur, "Acta de entendimiento", fecha=None), det=PLIEGO | {"tipo": "acta"}
    )
    (p,) = await _propuestas()
    r = await _aprobar(client, make_user, p.id)
    assert r.status_code == 422
    assert r.json()["detail"] == "Indique la fecha de firma del acta."
    r = await client.post(
        f"/api/propuestas/{p.id}/corregir",
        json={"correccion": {"fecha_firma": "2026-10-01"}, "motivo": "Fecha del acta"},
    )
    assert r.status_code == 200, r.text
    async with SessionLocal() as s:
        acuerdo = await s.scalar(
            select(Acuerdo).where(Acuerdo.caso_id == caso.id, Acuerdo.fecha_firma.is_not(None))
        )
        assert str(acuerdo.fecha_firma) == "2026-10-01"


async def _con_org(caso, nombre):
    from app.models import CasoActor, Organizacion
    from app.models.caso import RolActor

    async with SessionLocal() as s:
        org = await s.scalar(select(Organizacion).where(Organizacion.nombre_normalizado == nombre))
        s.add(CasoActor(caso_id=caso.id, organizacion_id=org.id, rol=RolActor.demandante))
        await s.commit()


async def test_active_case_of_the_organization_is_joined_without_reactivating(
    client, make_user, duena
):
    caso, _, _ = await _caso(duena, estado="en_atencion")
    nombre, _ = await _org(caso.id)
    await _detectar(_doc(1, _nur(), "Pliego petitorio"), det=PLIEGO | {"organizacion": nombre})
    (p,) = await _propuestas()
    assert p.objeto_tipo == "reactivacion_caso" and p.objeto_id == caso.id
    assert p.contenido["candidatos"][0]["estado"] == "en_atencion"
    r = await _aprobar(client, make_user, p.id)
    assert r.status_code == 200, r.text
    async with SessionLocal() as s:
        assert (await s.get(Caso, caso.id)).estado == "en_atencion"
        textos = await s.scalars(select(Demanda.texto).where(Demanda.caso_id == caso.id))
        assert "Construir la represa" in list(textos)
        assert await s.scalar(select(Seguimiento).where(Seguimiento.caso_id == caso.id)) is None


async def test_simat_case_is_a_candidate(duena):
    from app.models.base import Origen

    caso, _, _ = await _caso(duena, estado="respondido")
    nombre, _ = await _org(caso.id)
    async with SessionLocal() as s:
        (await s.get(Caso, caso.id)).origen = Origen.simat
        await s.commit()
    await _detectar(_doc(1, _nur(), "Pliego petitorio"), det=PLIEGO | {"organizacion": nombre})
    (p,) = await _propuestas()
    assert p.objeto_tipo == "reactivacion_caso" and p.objeto_id == caso.id


async def test_standby_case_goes_before_an_active_one(duena):
    activo, _, _ = await _caso(duena, estado="en_atencion")
    nombre, _ = await _org(activo.id)
    vigilancia, _, _ = await _caso(duena, estado="vigilancia")
    await _con_org(vigilancia, nombre)
    await _detectar(_doc(1, _nur(), "Pliego petitorio"), det=PLIEGO | {"organizacion": nombre})
    (p,) = await _propuestas()
    ids = [x["id"] for x in p.contenido["candidatos"]]
    assert ids == [str(vigilancia.id), str(activo.id)] and p.objeto_id == vigilancia.id


async def test_closed_case_is_not_a_candidate(duena):
    caso, _, _ = await _caso(duena, estado="cerrado", municipio_ine="031601")  # Tiraque
    nombre, _ = await _org(caso.id)
    await _detectar(_doc(1, _nur(), "Pliego petitorio"), det=PLIEGO | {"organizacion": nombre})
    (p,) = await _propuestas()
    assert p.objeto_tipo == "caso_codice"


async def test_active_case_of_the_same_municipality_only_is_not_joined(duena):
    caso, _, _ = await _caso(duena, estado="en_atencion", municipio_ine="031601")  # Tiraque
    await _org(caso.id)  # another organization
    await _detectar(_doc(1, _nur(), "Pliego petitorio"))
    (p,) = await _propuestas()
    assert p.objeto_tipo == "caso_codice"


async def test_candidates_are_capped_at_five(duena):
    casos = [(await _caso(duena, estado="vigilancia", municipio_ine="031601"))[0] for _ in range(7)]
    await _detectar(_doc(1, _nur(), "Pliego petitorio"))
    (p,) = await _propuestas()
    ids = [x["id"] for x in p.contenido["candidatos"]]
    assert len(ids) == 5 and set(ids) <= {str(c.id) for c in casos}
    assert p.contenido["caso_destino"] == ids[0]


async def test_a_codice_response_without_a_case_proposes_nothing(duena):
    respuesta = PLIEGO | {
        "tipo": "respuesta", "fase": None, "puntos": [],
        "organizacion": f"Nadie {uuid.uuid4().hex[:6]}",
    }  # fmt: skip
    await _detectar(_doc(1, _nur(), "Respuesta al pliego petitorio"), det=respuesta)
    assert await _propuestas() == []
    async with SessionLocal() as s:
        fila = await s.scalar(select(StagingCodiceDocumento))
    assert fila.evaluacion["tipo"] == "respuesta"


async def test_a_codice_response_of_an_organization_proposes_nothing(duena):
    # CÓDICE replies reach the case by their HDR (registrar_respuestas / avances_hdr): the
    # response type is for manual uploads only (final review I4).
    caso, nombre = await _en_vigilancia(duena, nur=(nur := _nur()))
    respuesta = PLIEGO | {"tipo": "respuesta", "fase": None, "puntos": [], "organizacion": nombre}
    await _detectar(_doc(1, _nur(), "Respuesta al pliego petitorio"), det=respuesta)
    await _detectar(_doc(2, nur, "Respuesta al pliego petitorio"), det=respuesta)
    assert await _propuestas() == []


async def test_a_manual_response_finds_the_active_case_of_its_municipality(make_user, duena):
    # Simulacro Caranavi (05/11/2026): a technical report names no organization, only the place;
    # a response answers an active case, so standby-only matching left it with nowhere to go.
    from app.services.almacen import guardar_documento

    caso, _, _ = await _caso(duena, estado="conflicto", municipio_ine="031601")  # Tiraque
    user = await make_user(Rol.analista)
    respuesta = PLIEGO | {"tipo": "respuesta", "fase": None, "puntos": [], "organizacion": None}
    async with SessionLocal() as s:
        doc = (await guardar_documento(s, _png(), "pliego")).id
        await s.commit()
        p = await carga_manual(s, doc, user.id, "pliego", None, completar=_llm_manual(respuesta))
    assert p.objeto_tipo == "reactivacion_caso" and p.objeto_id == caso.id
    assert p.contenido["motivo"] == "municipio"


async def _subir(make_user, det):
    from app.services.almacen import guardar_documento

    user = await make_user(Rol.analista)
    async with SessionLocal() as s:
        doc = (await guardar_documento(s, _png(), "pliego")).id
        await s.commit()
        return await carga_manual(s, doc, user.id, "pliego", None, completar=_llm_manual(det))


@pytest.mark.usefixtures("sin_aplicacion_automatica")
async def test_an_uploaded_agreement_finds_the_open_case_of_its_organization(
    client, make_user, duena
):
    # Simulacro Montero (06/11/2026, E21): a note lifting the blockade was read as an agreement
    # and proposed a NEW case; only pliegos and responses looked for the organization's case.
    from app.core.dates import hoy_la_paz

    caso, _, _ = await _caso(duena, estado="conflicto")
    nombre, _ = await _org(caso.id)
    acuerdo = PLIEGO | {
        "tipo": "acuerdo", "organizacion": nombre, "fecha_documento": str(hoy_la_paz()),
    }  # fmt: skip
    p = await _subir(make_user, acuerdo)
    assert p.objeto_tipo == "reactivacion_caso" and p.objeto_id == caso.id
    assert p.contenido["motivo"] == "organizacion"
    r = await _aprobar(client, make_user, p.id)
    assert r.status_code == 200, r.text
    async with SessionLocal() as s:
        assert await s.scalar(select(Acuerdo).where(Acuerdo.caso_id == caso.id)) is not None
        assert (await s.get(Caso, caso.id)).estado == "acuerdo"  # as when added from the case


async def test_an_uploaded_acta_of_the_same_municipality_only_is_a_new_case(make_user, duena):
    caso, _, _ = await _caso(duena, estado="vigilancia", municipio_ine="031601")  # Tiraque
    await _org(caso.id)  # another organization
    p = await _subir(make_user, PLIEGO | {"tipo": "acta"})
    assert p.objeto_tipo == "caso_codice"


async def test_reactivation_applies_as_system(duena):
    from app.models.propuesta import EstadoPropuesta

    caso, nombre = await _en_vigilancia(duena)
    acta = PLIEGO | {"tipo": "acta", "organizacion": nombre}  # a pliego waits for E20's marks
    await _detectar(_doc(1, _nur(), "Pliego petitorio"), det=acta)
    (p,) = await _propuestas("reactivacion_caso")
    assert p.estado == EstadoPropuesta.aprobada and p.aprobada_por_sistema
    async with SessionLocal() as s:
        assert (await s.get(Caso, caso.id)).estado != "vigilancia"
