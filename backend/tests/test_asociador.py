import hashlib
import json
import uuid
from datetime import date, timedelta

import pytest
from sqlalchemy import delete, select

from app.agents import llm
from app.agents.asociador.agent import (
    CLAVE_JUZGADOS,
    candidatos,
    coincide,
    doc_entry,
    numero_citado,
    senas_casos,
)
from app.agents.asociador.agent import run as asociar
from app.agents.asociador.schema import Juicio
from app.core.config import settings
from app.core.dates import hoy_la_paz
from app.core.db import SessionLocal
from app.models import (
    Auditoria,
    Caso,
    CasoHdr,
    Organizacion,
    Propuesta,
    StagingCodiceDocumento,
    StagingSimatCaso,
)
from app.models.aprendizaje import AprobacionAutomatica, Configuracion
from app.models.base import Alcance, Origen, Rol
from app.models.caso import CasoActor, RolActor, TipoOrigen
from app.models.propuesta import EstadoPropuesta
from app.services import aprobacion_automatica
from tests.conftest import codigo_caso, login

pytestmark = pytest.mark.usefixtures("sin_aplicacion_automatica")  # the analyst's review
INTENTAR = aprobacion_automatica.intentar  # the real one, before the marker switches it off

TITULO = "Pliego de regantes de Sucre"
REF = "PLIEGO PETITORIO REGANTES SUCRE"
ORG = "Asociación de Regantes Yotala"
REM = "ASOCIACION DE REGANTES YOTALA"


@pytest.fixture(autouse=True)
async def limpio():
    async def borrar():
        async with SessionLocal() as s:
            await s.execute(delete(Propuesta).where(Propuesta.objeto_tipo == "asociacion_hdr"))
            await s.execute(delete(StagingCodiceDocumento))
            await s.execute(delete(Configuracion).where(Configuracion.clave == CLAVE_JUZGADOS))
            await s.execute(delete(AprobacionAutomatica))
            await s.execute(delete(StagingSimatCaso).where(StagingSimatCaso.archivo == "test"))
            await s.execute(delete(Caso).where(Caso.descripcion == "test asociador"))
            de_prueba = Organizacion.nombre_normalizado.like("%(test asociador)")
            await s.execute(delete(Organizacion).where(de_prueba))
            await s.commit()

    await borrar()
    yield
    await borrar()


def juicio(relacion="misma_nota", confianza=0.9, texto="Es la nota del caso."):
    return llm.Resultado(
        Juicio(relacion=relacion, justificacion=texto, confianza=confianza), 1, 100
    )


@pytest.fixture(autouse=True)
def ia(monkeypatch):
    """Every candidate is judged `misma_nota` unless a test replaces the model."""
    llamadas = []

    async def falso(sistema, usuario, esquema, **k):
        llamadas.append(usuario)
        return juicio()

    monkeypatch.setattr("app.agents.llm.completar_json", falso)
    return llamadas


@pytest.fixture
def duena(institucion, monkeypatch):
    monkeypatch.setattr(settings, "admin_institucion", institucion.nombre)
    return institucion


async def _caso(
    institucion,
    dias=10,
    titulo=TITULO,
    origen=Origen.manual,
    hdr=None,
    estado="recibido",
    org=ORG,
    demandado=None,
    simat_id=None,
) -> uuid.UUID:
    async with SessionLocal() as s:
        caso = Caso(
            id=uuid.uuid4(), codigo=codigo_caso(),
            tipo_origen=TipoOrigen.pliego, titulo=titulo, descripcion="test asociador",
            estado=estado, alcance=Alcance.nacional, institucion_propietaria_id=institucion.id,
            origen=origen, fecha_inicio=hoy_la_paz() - timedelta(days=dias), simat_id=simat_id,
        )  # fmt: skip
        s.add(caso)
        for nombre, rol in ((org, RolActor.demandante), (demandado, RolActor.demandado)):
            if nombre:
                o = Organizacion(nombre_normalizado=f"{nombre} (test asociador)", alias=[],
                                 origen=Origen.manual)  # fmt: skip
                s.add(o)
                await s.flush()
                s.add(CasoActor(caso_id=caso.id, organizacion_id=o.id, rol=rol))
        await s.flush()
        if hdr:
            s.add(CasoHdr(caso_id=caso.id, fuente="codice2", nur=hdr, origen="manual"))
        await s.commit()
        return caso.id


async def _doc(dias, referencia=REF, nur=None, fuente="codice2", remitente=REM):
    nur = nur or f"A{uuid.uuid4().hex[:8]}"
    fecha = (hoy_la_paz() - timedelta(days=dias)).isoformat() + " 10:00:00"
    payload = {
        "id": nur, "nur": nur, "codigo": f"CITE-{nur}", "referencia": referencia,
        "institucion_remitente": remitente, "fecha_creacion": fecha,
    }  # fmt: skip
    async with SessionLocal() as s:
        s.add(StagingCodiceDocumento(
            archivo=fuente, id_fuente=nur, payload=payload,
            hash_registro=hashlib.sha256(nur.encode()).hexdigest(),
        ))  # fmt: skip
        await s.commit()
    return nur


async def _props(caso_id):
    async with SessionLocal() as s:
        return list(
            await s.scalars(
                select(Propuesta).where(
                    Propuesta.objeto_tipo == "asociacion_hdr", Propuesta.objeto_id == caso_id
                )
            )
        )


async def _correr():
    async with SessionLocal() as s:
        return await asociar(s)


async def test_close_in_text_and_date_proposes(duena):
    caso = await _caso(duena, dias=10)
    nur = await _doc(5)
    await _correr()
    (p,) = await _props(caso)
    assert (p.agente, p.version_prompt, p.estado.value) == ("asociador", "prompt_v1", "pendiente")
    c = p.contenido
    assert (c["fuente"], c["nur"], c["cite"]) == ("codice2", nur, f"CITE-{nur}")
    assert c["puntaje"] >= 60 and p.confianza == pytest.approx(0.9)
    assert c["institucion_remitente"] == REM and c["staging_id"]
    assert c["coincide_con"] == f"{ORG} (test asociador)"
    assert p.justificacion == (
        f"Es la nota del caso. (nombra a {ORG} (test asociador); "
        f"asunto parecido {c['puntaje']:.0f}; a 5 días)"
    )
    assert c["relacion"] == "misma_nota" and c["confianza"] == 0.9


async def test_far_date_or_unrelated_text_or_old_proposes_nothing(duena):
    caso = await _caso(duena, dias=10)
    await _doc(40)  # 30 days from the case
    await _doc(5, referencia="Solicitud de vacaciones del personal")
    await _doc(70, nur="VIEJO")  # out of the 60-day window
    await _correr()
    assert await _props(caso) == []


async def test_generic_words_without_the_organization_propose_nothing(duena):
    caso = await _caso(
        duena,
        titulo="Central agraria solicita socialización de proyectos",
        org="Asociación de Usuarios Proyecto Yotala",
    )
    await _doc(5, referencia="SOLICITA", remitente="EMPRESA ALIMENTOS SRL")
    await _doc(5, referencia="SOLICITUD DE SOCIALIZACION DE PROYECTOS", remitente="")
    await _doc(5, referencia=REF, remitente="FEDERACION DE REGANTES BATALLAS")
    await _doc(5, referencia="Saneamiento básico y riego", remitente="EMBAJADA DE ESPAÑA")
    await _doc(5, referencia=f"{REF} proyecto agropecuario", remitente="GAM - SAN LUCAS")
    await _correr()
    assert await _props(caso) == []


async def test_org_in_subject_or_municipality_counts_but_not_the_ministry(duena):
    from app.models import Municipio

    async with SessionLocal() as s:
        mun = await s.scalar(select(Municipio).where(Municipio.nombre == "Pucarani"))
    caso = await _caso(duena, org=None, demandado="Viceministerio de Desarrollo Rural")
    async with SessionLocal() as s:
        (await s.get(Caso, caso)).municipio_ine = mun.codigo_ine
        await s.commit()
    await _doc(5, remitente="VICEMINISTERIO DE DESARROLLO RURAL")  # the demanded party itself
    nur = await _doc(5, referencia=f"{REF} PUCARANI", remitente="")
    await _correr()
    (p,) = await _props(caso)
    assert p.contenido["nur"] == nur and p.contenido["coincide_con"] == "Pucarani"


async def test_case_with_hdr_or_not_manual_is_skipped(duena):
    con_hdr = await _caso(duena, hdr=f"X{uuid.uuid4().hex[:8]}")
    de_codice = await _caso(duena, origen=Origen.codice)
    await _doc(5)
    await _correr()
    assert await _props(con_hdr) == [] and await _props(de_codice) == []


async def test_simat_case_without_hdr_gets_a_proposal(duena):
    caso = await _caso(duena, origen=Origen.simat)
    nur = await _doc(5)
    await _correr()
    (p,) = await _props(caso)
    assert p.contenido["nur"] == nur


async def test_only_open_recent_cases_of_the_ministry_are_loaded(duena):
    from app.models import Entidad

    async with SessionLocal() as s:
        otra = Entidad(nombre=f"Otra {uuid.uuid4().hex[:6]}", nivel=Alcance.nacional,
                       origen=Origen.manual)  # fmt: skip
        s.add(otra)
        await s.commit()
    await _caso(duena, origen=Origen.simat)
    await _caso(duena, dias=200, origen=Origen.simat)  # older than DIAS_VENTANA
    await _caso(duena, estado="cerrado")
    await _caso(otra)
    assert (await _correr())["casos"] == 1


async def test_hdr_already_in_another_case_is_not_proposed(duena):
    nur = await _doc(5)
    await _caso(duena, hdr=nur)
    caso = await _caso(duena)
    await _correr()
    assert await _props(caso) == []


async def test_second_run_does_not_repeat_even_after_review(duena):
    caso = await _caso(duena)
    await _doc(5)
    await _correr()
    async with SessionLocal() as s:
        for p in await _props(caso):
            (await s.get(Propuesta, p.id)).estado = EstadoPropuesta.rechazada
        await s.commit()
    await _correr()
    assert len(await _props(caso)) == 1


async def test_only_the_three_best(duena):
    caso = await _caso(duena)
    exactos = [await _doc(5, referencia=TITULO) for _ in range(3)]
    await _doc(5, referencia="Pliego regantes Sucre y otros asuntos varios")
    await _correr()
    await _correr()  # the 4th never comes up later either
    assert {p.contenido["nur"] for p in await _props(caso)} == set(exactos)


async def test_run_is_audited(duena):
    caso = await _caso(duena)
    await _doc(5)
    await _correr()
    (p,) = await _props(caso)
    async with SessionLocal() as s:
        assert await s.scalar(
            select(Auditoria.id).where(
                Auditoria.objeto_tipo == "propuesta",
                Auditoria.objeto_id == str(p.id),
                Auditoria.accion == "crear",
            )
        )


async def _aprobar(client, make_user, duena, caso_id=None):
    await login(client, (await make_user(Rol.analista)).email)
    (p,) = await _props(caso_id)
    return p, await client.post(f"/api/propuestas/{p.id}/aprobar")


async def test_approving_links_the_hdr_and_sets_principal(client, make_user, duena):
    caso = await _caso(duena)
    nur = await _doc(5)
    await _correr()
    p, r = await _aprobar(client, make_user, duena, caso)
    assert r.status_code == 200, r.text
    async with SessionLocal() as s:
        hdr = await s.scalar(select(CasoHdr).where(CasoHdr.caso_id == caso))
        assert (hdr.fuente, hdr.nur, hdr.origen) == ("codice2", nur, "propuesta")
        assert (await s.get(Caso, caso)).codice_expediente == f"codice2:{nur}"


async def test_approving_when_hdr_belongs_to_another_case_is_409(client, make_user, duena):
    caso = await _caso(duena)
    nur = await _doc(5)
    await _correr()
    otro = await _caso(duena, titulo="Otro caso sin relacion", hdr=nur)
    async with SessionLocal() as s:
        codigo = (await s.get(Caso, otro)).codigo
    _, r = await _aprobar(client, make_user, duena, caso)
    assert r.status_code == 409
    assert r.json()["detail"] == f"La hoja de ruta ya está asociada al caso {codigo}."
    async with SessionLocal() as s:
        assert (await s.get(Propuesta, (await _props(caso))[0].id)).estado.value == "pendiente"


async def test_rejecting_links_nothing(client, make_user, duena):
    caso = await _caso(duena)
    await _doc(5)
    await _correr()
    await login(client, (await make_user(Rol.analista)).email)
    (p,) = await _props(caso)
    assert (await client.post(f"/api/propuestas/{p.id}/rechazar", json={})).status_code == 200
    async with SessionLocal() as s:
        assert await s.scalar(select(CasoHdr).where(CasoHdr.caso_id == caso)) is None


async def test_visible_in_inbox_with_content_and_hidden_from_other_institution(
    client, make_user, duena
):
    from app.models import Entidad

    caso = await _caso(duena)
    await _doc(5)
    await _correr()
    (p,) = await _props(caso)
    await login(client, (await make_user(Rol.analista)).email)
    items = (await client.get("/api/propuestas?tipo=asociacion_hdr")).json()["items"]
    mia = next(i for i in items if i["id"] == str(p.id))
    assert mia["asociacion"]["nur"] == p.contenido["nur"]
    assert mia["caso"]["id"] == str(caso) and mia["caso"]["titulo"] == TITULO
    assert mia["caso"]["codigo"].startswith("SIGC-")
    det = (await client.get(f"/api/propuestas/{p.id}")).json()
    assert det["contenido"]["puntaje"] >= 60 and det["caso"] == mia["caso"]
    async with SessionLocal() as s:
        otra = Entidad(nombre=f"Otra {uuid.uuid4().hex[:6]}", nivel=Alcance.nacional,
                       origen=Origen.manual)  # fmt: skip
        s.add(otra)
        await s.commit()
    ajeno = await make_user(Rol.analista, institucion_id=otra.id)
    await login(client, ajeno.email)
    items = (await client.get("/api/propuestas?tipo=asociacion_hdr")).json()["items"]
    assert all(i["id"] != str(p.id) for i in items)
    assert (await client.get(f"/api/propuestas/{p.id}")).status_code == 404
    assert (await client.post(f"/api/propuestas/{p.id}/aprobar")).status_code == 404


def _doc_fila(referencia=REF, remitente=REM, dias=5):
    fecha = (hoy_la_paz() - timedelta(days=dias)).isoformat() + " 10:00:00"
    return StagingCodiceDocumento(
        id=uuid.uuid4(), archivo="codice2", id_fuente="N1", hash_registro="h",
        payload={"nur": "N1", "referencia": referencia, "institucion_remitente": remitente,
                 "fecha_creacion": fecha},
    )  # fmt: skip


def _caso_mem(descripcion=None):
    return Caso(id=uuid.uuid4(), titulo=TITULO, descripcion=descripcion, fecha_inicio=hoy_la_paz())


def test_misspelled_name_still_matches():
    entry = doc_entry(_doc_fila(remitente="GAM - CONQUENCHA"))
    assert coincide([("Colquencha", {"colquencha"})], entry[3]) == "Colquencha"


async def test_presentado_por_used_when_no_actor():
    caso = _caso_mem("Presentado por: Federación de Regantes Tiquipaya\notra línea")
    async with SessionLocal() as s:
        senas = (await senas_casos(s, [caso]))[caso.id]
    docs = [doc_entry(_doc_fila(remitente="FEDERACION DE REGANTES TIQUIPAYA"))]
    assert len(candidatos(caso, caso.fecha_inicio, senas, docs, set())) == 1


async def test_no_senas_no_candidates():
    caso = _caso_mem("test asociador")
    async with SessionLocal() as s:
        senas = (await senas_casos(s, [caso]))[caso.id]
    assert senas == []
    docs = [doc_entry(_doc_fila())]
    assert candidatos(caso, caso.fecha_inicio, senas, docs, set()) == []


@pytest.mark.parametrize(
    ("cite", "recepcion", "esperado"),
    [
        ("HR 14856, de 24 junio 2026", None, ("codice2", 2026, 14856)),
        ("E-MDPMAYA/2026-18337", None, ("codice2", 2026, 18337)),
        ("H.R. 25887", date(2026, 10, 2), ("codice2", 2026, 25887)),
        ("HR 15848/03 DE JULIIO DE 2026", None, ("codice2", 2026, 15848)),
        ("E-EMP/2026-1234", None, ("codice_emapa", 2026, 1234)),
        ("EMPRESA HR 1234 de 2026", None, ("codice2", 2026, 1234)),
        ("TEMPORAL 4321/2026", None, ("codice2", 2026, 4321)),
        ("S/CITE", None, None),
        ("Acta de Reunion", None, None),
        (None, None, None),
    ],
)
def test_numero_citado_parses(cite, recepcion, esperado):
    assert numero_citado(cite, recepcion) == esperado


async def _simat(simat_id, cite, dias_recepcion):
    recepcion = (
        (hoy_la_paz() - timedelta(days=dias_recepcion)).isoformat() if dias_recepcion else ""
    )
    payload = {"id": str(simat_id), "citehrfechadoc": cite, "fecharecepcion": recepcion}
    async with SessionLocal() as s:
        s.add(StagingSimatCaso(
            archivo="test", id_fuente=str(simat_id), payload=payload,
            hash_registro=hashlib.sha256(str(simat_id).encode()).hexdigest(),
        ))  # fmt: skip
        await s.commit()


async def test_cited_hdr_is_proposed_without_ai(duena, monkeypatch):
    llamadas = []

    async def falso(*a, **k):
        llamadas.append(1)

    monkeypatch.setattr("app.agents.llm.completar_json", falso)
    sid = 9_100_001
    caso = await _caso(duena, dias=10, origen=Origen.simat, simat_id=sid)
    await _simat(sid, "HR 18337", 100)
    nur = await _doc(100, nur="E-MPSMAyA/2026-018337", remitente="Otra entidad cualquiera")
    await _correr()
    (p,) = await _props(caso)
    assert p.contenido["relacion"] == "citada_en_simat" and p.contenido["nur"] == nur
    assert p.confianza == 1
    assert p.justificacion == "El SIMAT registra la hoja de ruta «HR 18337»."
    assert llamadas == []


async def test_cited_hdr_in_other_case_proposes_nothing(duena):
    sid = 9_100_002
    caso = await _caso(duena, dias=10, origen=Origen.simat, simat_id=sid)
    await _simat(sid, "HR 18337", 100)
    nur = await _doc(100, nur="E-MPSMAyA/2026-018337")
    await _caso(duena, hdr=nur)
    resultado = await _correr()
    assert await _props(caso) == [] and resultado["en_otro_caso"] == 1


async def test_window_uses_reception_date(duena):
    sid = 9_100_003
    caso = await _caso(duena, dias=50, origen=Origen.simat, simat_id=sid)
    await _simat(sid, "S/CITE", 100)
    nur = await _doc(100)  # reception day, 50 days before fecha_inicio
    await _correr()
    (p,) = await _props(caso)
    assert p.contenido["nur"] == nur


def _modelo(monkeypatch, por_nur):
    """Replace the model: `por_nur` maps a NUR to a Resultado or an exception."""
    llamadas = []

    async def falso(sistema, usuario, esquema, **k):
        nur = next(n for n in por_nur if n in usuario)
        llamadas.append(nur)
        if isinstance(por_nur[nur], Exception):
            raise por_nur[nur]
        return por_nur[nur]

    monkeypatch.setattr("app.agents.llm.completar_json", falso)
    return llamadas


async def test_continuacion_proposes(duena, monkeypatch):
    caso = await _caso(duena)
    nur = await _doc(5)
    _modelo(monkeypatch, {nur: juicio("continuacion")})
    await _correr()
    (p,) = await _props(caso)
    assert p.contenido["relacion"] == "continuacion" and p.estado.value == "pendiente"


async def test_otro_pedido_and_no_relacionado_propose_nothing_and_are_not_reasked(
    duena, monkeypatch
):
    caso = await _caso(duena)
    a, b = await _doc(5), await _doc(6)
    llamadas = _modelo(monkeypatch, {a: juicio("otro_pedido"), b: juicio("no_relacionado")})
    await _correr()
    await _correr()
    assert await _props(caso) == [] and sorted(llamadas) == sorted([a, b])
    async with SessionLocal() as s:
        guardado = json.loads((await s.get(Configuracion, CLAVE_JUZGADOS)).valor)
    assert guardado == {f"{caso}|codice2|{a}": "prompt_v1", f"{caso}|codice2|{b}": "prompt_v1"}


async def test_low_confidence_goes_to_requiere_revision(duena, monkeypatch):
    caso = await _caso(duena)
    nur = await _doc(5)
    _modelo(monkeypatch, {nur: juicio(confianza=0.5)})
    await _correr()
    (p,) = await _props(caso)
    assert p.estado == EstadoPropuesta.requiere_revision


async def test_provider_error_creates_nothing_and_is_retried_invalid_output_needs_review(
    duena, monkeypatch
):
    caso = await _caso(duena)
    a = await _doc(5, referencia=REF + " A")
    b = await _doc(5, referencia=REF + " B")
    c = await _doc(5, referencia=REF + " C")
    _modelo(
        monkeypatch,
        {a: RuntimeError("caído"), b: juicio(), c: llm.Resultado(None, 2, 50, "no validó")},
    )
    await _correr()
    props = {p.contenido["nur"]: p for p in await _props(caso)}
    assert set(props) == {b, c}  # the provider error left nothing behind
    assert props[b].estado == EstadoPropuesta.pendiente
    assert props[c].estado == EstadoPropuesta.requiere_revision
    llamadas = _modelo(monkeypatch, {a: juicio(), b: juicio(), c: juicio()})
    await _correr()
    assert llamadas == [a]  # only the errored pair is judged again
    assert {p.contenido["nur"] for p in await _props(caso)} == {a, b, c}


async def test_three_provider_errors_in_a_row_stop_the_run(duena, monkeypatch):
    caso = await _caso(duena)
    nurs = [await _doc(5, referencia=f"{REF} {x}") for x in "ABCD"]
    llamadas = _modelo(monkeypatch, {n: RuntimeError("caído") for n in nurs})
    resultado = await _correr()
    assert len(llamadas) == 3 and resultado["interrumpido"] == 1
    assert await _props(caso) == []


async def test_rejected_cited_proposal_falls_through_to_ai_candidates(duena):
    sid = 9_100_004
    caso = await _caso(duena, dias=10, origen=Origen.simat, simat_id=sid)
    await _simat(sid, "HR 18337", 100)
    cit = await _doc(100, nur="E-MPSMAyA/2026-018337", remitente="Otra entidad cualquiera")
    otra = await _doc(100)  # near the reception date
    await _correr()
    (p,) = await _props(caso)
    assert p.contenido["nur"] == cit
    async with SessionLocal() as s:
        (p,) = [x for x in await s.scalars(select(Propuesta).where(Propuesta.objeto_id == caso))]
        p.estado = EstadoPropuesta.rechazada
        await s.commit()
    await _correr()
    assert {p.contenido["nur"] for p in await _props(caso)} == {cit, otra}


async def test_pending_cited_proposal_still_skips_ai_candidates(duena):
    sid = 9_100_005
    caso = await _caso(duena, dias=10, origen=Origen.simat, simat_id=sid)
    await _simat(sid, "HR 18337", 100)
    await _doc(100, nur="E-MPSMAyA/2026-018337", remitente="Otra entidad cualquiera")
    await _doc(5)
    await _correr()
    await _correr()
    assert len(await _props(caso)) == 1


async def test_pending_rule_based_proposals_are_retired_by_a_run(duena):
    caso = await _caso(duena)
    nur = await _doc(5)
    async with SessionLocal() as s:
        for v in ("reglas_v1", "reglas_v2"):
            s.add(Propuesta(
                agente="asociador", objeto_tipo="asociacion_hdr", objeto_id=caso, contenido={},
                version_prompt=v, estado=EstadoPropuesta.pendiente,
            ))  # fmt: skip
        await s.commit()
    await _correr()
    props = await _props(caso)
    viejas = [p for p in props if p.version_prompt.startswith("reglas")]
    assert [p.estado for p in viejas] == [EstadoPropuesta.rechazada] * 2
    assert [p.contenido["nur"] for p in props if p.version_prompt == "prompt_v1"] == [nur]


def _encender(monkeypatch):
    monkeypatch.setattr(aprobacion_automatica, "intentar", INTENTAR)  # on by default


async def test_switched_on_type_is_auto_approved(duena, monkeypatch):
    monkeypatch.setattr(aprobacion_automatica._RNG, "random", lambda: 0.99)  # never sampled
    _encender(monkeypatch)
    caso = await _caso(duena)
    nur = await _doc(5)
    await _correr()
    (p,) = await _props(caso)
    assert p.estado == EstadoPropuesta.aprobada and p.aprobada_por_sistema
    async with SessionLocal() as s:
        assert await s.scalar(select(CasoHdr.id).where(CasoHdr.caso_id == caso, CasoHdr.nur == nur))


async def test_same_nur_two_cases_second_auto_approval_fails_to_revision(duena, monkeypatch):
    monkeypatch.setattr(aprobacion_automatica._RNG, "random", lambda: 0.99)
    _encender(monkeypatch)
    c1, c2 = await _caso(duena), await _caso(duena)
    await _doc(5)
    await _correr()
    props = sorted(await _props(c1) + await _props(c2), key=lambda p: p.estado.value)
    assert [p.estado.value for p in props] == ["aprobada", "requiere_revision"]
    assert "fallo_aplicar" in props[1].contenido["revision"]


class _Corte(BaseException):
    """Not an Exception: `juzgar` does not swallow it, like a killed worker."""


async def test_earlier_work_is_committed_when_a_later_call_dies(duena, monkeypatch):
    caso = await _caso(duena)
    for sufijo in "ABC":
        await _doc(5, referencia=f"{REF} {sufijo}")
    llamadas = []

    async def falso(sistema, usuario, esquema, **k):
        llamadas.append(usuario)
        if len(llamadas) == 3:
            raise _Corte
        return juicio("otro_pedido") if len(llamadas) == 2 else juicio()

    monkeypatch.setattr("app.agents.llm.completar_json", falso)
    with pytest.raises(_Corte):
        await _correr()
    assert len(llamadas) == 3
    props = await _props(caso)
    async with SessionLocal() as s:
        guardado = json.loads((await s.get(Configuracion, CLAVE_JUZGADOS)).valor)
    assert len(props) == 1 and len(guardado) == 1


async def test_juzgados_of_cases_outside_the_run_are_pruned_and_old_versions_rejudged(duena, ia):
    caso = await _caso(duena)
    nur = await _doc(5)
    ajeno = f"{uuid.uuid4()}|codice2|X"
    async with SessionLocal() as s:
        s.add(Configuracion(clave=CLAVE_JUZGADOS, valor=json.dumps(
            {ajeno: "prompt_v1", f"{caso}|codice2|{nur}": "prompt_v0"}
        )))  # fmt: skip
        await s.commit()
    await _correr()
    assert len(ia) == 1 and len(await _props(caso)) == 1
    async with SessionLocal() as s:
        guardado = json.loads((await s.get(Configuracion, CLAVE_JUZGADOS)).valor)
    assert ajeno not in guardado


async def test_cited_proposal_is_auto_approved_even_if_a_later_call_dies(duena, monkeypatch):
    monkeypatch.setattr(aprobacion_automatica._RNG, "random", lambda: 0.99)
    _encender(monkeypatch)
    sid = 9_100_010
    citado = await _caso(duena, dias=10, origen=Origen.simat, simat_id=sid)
    await _simat(sid, "HR 18337", 100)
    await _doc(100, nur="E-MPSMAyA/2026-018337", remitente="Otra entidad cualquiera")
    await _caso(duena, titulo="Otro asunto de riego Yotala")
    await _doc(5, referencia="OTRO ASUNTO DE RIEGO YOTALA")

    async def muere(*a, **k):
        raise _Corte

    monkeypatch.setattr("app.agents.llm.completar_json", muere)
    with pytest.raises(_Corte):
        await _correr()
    (p,) = await _props(citado)
    assert p.estado == EstadoPropuesta.aprobada and p.aprobada_por_sistema


def test_numero_citado_v2():
    assert numero_citado("HR E-MDPMAyA/261109-0007", None) == ("codice_v2", "E-MDPMAyA/261109-0007")
    assert numero_citado("e-mdpmaya/261109-0007", None) == ("codice_v2", "E-MDPMAyA/261109-0007")
    # an internal sheet (no E-) is a different code than the external one of the same day/number
    assert numero_citado("MDPMAyA/261109-0007", None) == ("codice_v2", "MDPMAyA/261109-0007")


async def test_hoja_citada_v2_matches_codigo_hr():
    from app.agents.asociador.agent import hoja_citada

    codigos = ["E-MDPMAyA/261109-0007", "E-MDPMAyA/261109-0070", "E-MDPMAyA/261110-0007"]
    async with SessionLocal() as s:
        for i, c in enumerate(codigos):
            s.add(StagingCodiceDocumento(
                archivo="codice_v2", id_fuente=f"v2x{i}", hash_registro="h", payload={"nur": c},
            ))  # fmt: skip
        await s.commit()
        try:
            fila = await hoja_citada(s, "codice_v2", "E-MDPMAyA/261109-0007")
            assert fila is not None and fila.payload["nur"] == "E-MDPMAyA/261109-0007"
            assert await hoja_citada(s, "codice_v2", "MDPMAyA/261109-0007") is None
        finally:
            await s.execute(delete(StagingCodiceDocumento).where(
                StagingCodiceDocumento.id_fuente.like("v2x%")))  # fmt: skip
            await s.commit()


async def test_invalid_output_waits_for_a_person(duena, monkeypatch):
    from tests.test_aprobacion_automatica import espera_salida_invalida

    caso = await _caso(duena)
    nur = await _doc(5)
    _modelo(monkeypatch, {nur: llm.Resultado(None, 2, 50, "no validó")})
    await _correr()
    (p,) = await _props(caso)
    await espera_salida_invalida(p.id)
