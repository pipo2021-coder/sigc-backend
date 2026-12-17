import hashlib
import uuid
from unittest.mock import patch

import pytest
from sqlalchemy import delete, select

from app.agents import llm
from app.agents.classifier.casos import run_casos
from app.core.config import settings
from app.core.db import SessionLocal
from app.models import (
    Acuerdo,
    Caso,
    CasoActor,
    CasoDocumento,
    Compromiso,
    Demanda,
    Documento,
    Entidad,
    Organizacion,
    Propuesta,
)
from app.models.base import Alcance, Origen, Rol
from app.models.caso import TipoOrigen
from app.services import aprobacion_automatica as aa
from tests.conftest import codigo_caso, login

MARCA = "test clasificador casos"
TIPO = "clasificacion_caso_existente"
VALIDA = {
    "sector": "riego",
    "tipo_origen": "conflicto",
    "fase": "manifiesta",
    "alcance": "municipal",
    "organizaciones": ["CENTRAL DE REGANTES CLASIFICADOR"],
    "demandas": ["Construcción de la represa", "Riego tecnificado"],
    "lugar_mencionado": {"departamento": "COCHABAMBA", "municipio": "TIRAQUE"},
    "confianza": 0.9,
    "justificacion": "Regantes piden la represa.",
}


@pytest.fixture(autouse=True)
async def limpio():
    async def borrar():
        async with SessionLocal() as s:
            ids = list(await s.scalars(select(Caso.id).where(Caso.detalle == MARCA)))
            await s.execute(delete(Propuesta).where(Propuesta.objeto_id.in_(ids)))
            await s.execute(delete(Caso).where(Caso.id.in_(ids)))
            await s.execute(delete(Documento).where(Documento.archivo_path == MARCA))
            await s.execute(
                delete(Organizacion).where(Organizacion.nombre_normalizado.like("%CLASIFICADOR"))
            )
            await s.commit()

    await borrar()
    yield
    await borrar()


@pytest.fixture
def duena(institucion, monkeypatch):
    monkeypatch.setattr(settings, "admin_institucion", institucion.nombre)
    return institucion


def fake(datos=VALIDA, textos=None):
    async def completar(sistema, texto, esquema, *, contexto):
        if textos is not None:
            textos.append(texto)
        if datos is None:
            return llm.Resultado(None, 2, 200, "no validó")
        return llm.Resultado(esquema.model_validate(datos, context=contexto), 1, 100)

    return completar


async def _caso(institucion, origen=Origen.codice, **extra) -> uuid.UUID:
    async with SessionLocal() as s:
        caso = Caso(
            id=uuid.uuid4(), codigo=codigo_caso(),
            tipo_origen=TipoOrigen.pliego, titulo="Pliego de regantes", descripcion="Piden riego",
            detalle=MARCA, estado="recibido", alcance=Alcance.nacional, origen=origen,
            institucion_propietaria_id=institucion.id, **extra,
        )  # fmt: skip
        s.add(caso)
        await s.commit()
        return caso.id


async def _correr(completar=None, *, sistema=False) -> dict:
    """The system applies these proposals by itself. Unless `sistema`, keep them pending so the
    test can exercise the analyst's own approve/correct flow on a pending one."""

    async def nunca(session, p, *a, **k):
        return False

    with patch.object(aa, "intentar", aa.intentar if sistema else nunca):
        async with SessionLocal() as s:
            return await run_casos(s, completar or fake())


async def _props(caso_id):
    async with SessionLocal() as s:
        return list(
            await s.scalars(
                select(Propuesta).where(
                    Propuesta.objeto_tipo == TIPO, Propuesta.objeto_id == caso_id
                )
            )
        )


async def test_proposes_once_with_prompt_version_and_ine_from_geo(duena):
    caso = await _caso(duena)
    await _correr(sistema=True)
    await _correr(sistema=True)
    (p,) = await _props(caso)
    assert (p.agente, p.version_prompt, p.estado.value) == ("classifier", "prompt_v3", "aprobada")
    assert p.aprobada_por_sistema  # applied at creation, the analyst may revert
    assert p.confianza == 0.9 and p.contenido["clasificacion"]["sector"] == "riego"
    assert p.contenido["municipio_ine"]  # resolved by GeoResolver, not the LLM
    async with SessionLocal() as s:
        c = await s.get(Caso, caso)
    assert c.sector_id == "riego" and c.fase == "manifiesta" and c.municipio_ine


async def test_clasificacion_existente_se_aplica_sola_y_requiere_revision_no(duena):
    aplicada, dudosa = await _caso(duena), await _caso(duena)
    async with SessionLocal() as s:
        (await s.get(Caso, dudosa)).descripcion = "DUDOSA"
        await s.commit()
    valida = fake()
    invalida = fake(datos=None)

    async def completar(sistema, texto, esquema, *, contexto):
        return await (invalida if "DUDOSA" in texto else valida)(
            sistema, texto, esquema, contexto=contexto
        )

    await _correr(completar, sistema=True)
    (p,) = await _props(aplicada)
    assert p.estado.value == "aprobada" and p.aprobada_por_sistema
    (d,) = await _props(dudosa)
    assert d.estado.value == "requiere_revision" and not d.aprobada_por_sistema
    async with SessionLocal() as s:
        assert (await s.get(Caso, aplicada)).sector_id == "riego"
        assert (await s.get(Caso, dudosa)).sector_id is None


async def test_includes_document_text_trimmed(duena):
    caso = await _caso(duena)
    async with SessionLocal() as s:
        doc = Documento(
            tipo="otro", archivo_path=MARCA, sha256=hashlib.sha256(MARCA.encode()).hexdigest(),
            texto_extraido="TEXTO-DEL-DOC " + "x" * 20_000,
        )  # fmt: skip
        s.add(doc)
        await s.flush()
        s.add(CasoDocumento(caso_id=caso, documento_id=doc.id, origen=Origen.codice))
        await s.commit()
    textos = []
    await _correr(fake(textos=textos))
    texto = next(t for t in textos if "TEXTO-DEL-DOC" in t)
    assert "Pliego de regantes" in texto and len(texto) <= 8_100


async def test_case_with_sector_and_fase_is_not_chosen(duena):
    lleno = await _caso(duena, sector_id="riego", fase="manifiesta")
    await _correr()
    assert await _props(lleno) == []


async def test_simat_case_is_not_chosen(duena):
    caso = await _caso(duena, origen=Origen.simat)
    await _correr()
    assert await _props(caso) == []


async def test_invalid_output_goes_to_requiere_revision(duena):
    caso = await _caso(duena)
    await _correr(fake(datos=None))
    (p,) = await _props(caso)
    assert p.estado.value == "requiere_revision" and p.contenido["revision"] == ["salida_invalida"]
    assert p.version_prompt == "prompt_v3"


async def _aprobar(client, make_user, caso, body=None, ruta="aprobar"):
    await login(client, (await make_user(Rol.analista)).email)
    (p,) = await _props(caso)
    return await client.post(f"/api/propuestas/{p.id}/{ruta}", json=body)


async def test_approve_fills_only_empty_fields(client, make_user, duena):
    caso = await _caso(duena, fase="latente")
    await _correr()
    assert (await _aprobar(client, make_user, caso)).status_code == 200
    async with SessionLocal() as s:
        c = await s.get(Caso, caso)
    assert c.fase == "latente" and c.sector_id == "riego" and c.municipio_ine
    assert c.alcance == Alcance.nacional and c.tipo_origen == TipoOrigen.pliego


async def test_correction_overwrites_filled_field(client, make_user, duena):
    caso = await _caso(duena, fase="latente")
    await _correr()
    r = await _aprobar(
        client, make_user, caso, {"correccion": {"fase": "manifiesta"}, "motivo": "Ya escaló"},
        "corregir",
    )  # fmt: skip
    assert r.status_code == 200
    async with SessionLocal() as s:
        c = await s.get(Caso, caso)
        assert c.fase == "manifiesta" and c.riesgo_calculado == 0.4  # risk follows the phase


async def test_unknown_organization_creates_no_actor_nor_organization(client, make_user, duena):
    caso = await _caso(duena)
    await _correr()
    await _aprobar(client, make_user, caso)
    async with SessionLocal() as s:
        assert not (await s.scalars(select(CasoActor).where(CasoActor.caso_id == caso))).all()
        assert (
            await s.scalar(
                select(Organizacion.id).where(Organizacion.nombre_normalizado.like("%CLASIFICADOR"))
            )
            is None
        )


async def test_known_organization_is_linked(client, make_user, duena):
    caso = await _caso(duena)
    async with SessionLocal() as s:
        s.add(Organizacion(nombre_normalizado=VALIDA["organizaciones"][0], origen=Origen.manual))
        await s.commit()
    await _correr()
    await _aprobar(client, make_user, caso)
    async with SessionLocal() as s:
        assert len((await s.scalars(select(CasoActor).where(CasoActor.caso_id == caso))).all()) == 1


async def test_demands_created_only_when_case_has_none(client, make_user, duena):
    sin, con = await _caso(duena), await _caso(duena)
    async with SessionLocal() as s:
        s.add(Demanda(caso_id=con, numero=1, texto="Existente", origen=Origen.manual))
        await s.commit()
    await _correr()
    await _aprobar(client, make_user, sin)
    await _aprobar(client, make_user, con)
    async with SessionLocal() as s:
        nuevas = await s.scalars(
            select(Demanda).where(Demanda.caso_id == sin).order_by(Demanda.numero)
        )
        nuevas = list(nuevas)
        assert [d.numero for d in nuevas] == [1, 2] and nuevas[0].origen == Origen.ia
        assert nuevas[0].calidad.value == "validado"
        viejas = (await s.scalars(select(Demanda).where(Demanda.caso_id == con))).all()
        assert [d.texto for d in viejas] == ["Existente"]


async def test_other_institution_does_not_see_it(client, make_user, duena):
    caso = await _caso(duena)
    await _correr()
    (p,) = await _props(caso)
    await login(client, (await make_user(Rol.analista)).email)
    items = (await client.get(f"/api/propuestas?tipo={TIPO}")).json()["items"]
    mia = next(i for i in items if i["id"] == str(p.id))
    assert mia["caso"]["id"] == str(caso) and mia["caso"]["codigo"].startswith("SIGC-")
    async with SessionLocal() as s:
        otra = Entidad(nombre=f"Otra {uuid.uuid4().hex[:6]}", nivel=Alcance.nacional,
                       origen=Origen.manual)  # fmt: skip
        s.add(otra)
        await s.commit()
    await login(client, (await make_user(Rol.analista, institucion_id=otra.id)).email)
    items = (await client.get(f"/api/propuestas?tipo={TIPO}")).json()["items"]
    assert all(i["id"] != str(p.id) for i in items)
    assert (await client.get(f"/api/propuestas/{p.id}")).status_code == 404
    assert (await client.post(f"/api/propuestas/{p.id}/aprobar")).status_code == 404


async def test_invalid_output_cannot_be_approved_as_is(client, make_user, duena):
    caso = await _caso(duena)
    await _correr(fake(datos=None))
    r = await _aprobar(client, make_user, caso)
    assert r.status_code == 409 and "clasificación válida" in r.json()["detail"]
    assert (await _props(caso))[0].estado.value == "requiere_revision"


@pytest.mark.parametrize("campo", ["tipo_origen", "alcance"])
async def test_correcting_required_field_to_null_is_422(client, make_user, duena, campo):
    caso = await _caso(duena)
    await _correr()
    r = await _aprobar(
        client, make_user, caso, {"correccion": {campo: None}, "motivo": "Probando"}, "corregir"
    )
    assert r.status_code == 422


async def test_approval_is_audited(client, make_user, duena):
    from app.models import Auditoria

    caso = await _caso(duena)
    await _correr()
    await _aprobar(client, make_user, caso)
    async with SessionLocal() as s:
        assert await s.scalar(
            select(Auditoria.id).where(
                Auditoria.objeto_tipo == "caso",
                Auditoria.objeto_id == str(caso),
                Auditoria.accion == "actualizar",
            )
        )


async def test_field_filled_by_human_after_proposal_is_kept(client, make_user, duena):
    caso = await _caso(duena)
    await _correr()
    async with SessionLocal() as s:
        (await s.get(Caso, caso)).fase = "latente"
        await s.commit()
    await _aprobar(client, make_user, caso)
    async with SessionLocal() as s:
        c = await s.get(Caso, caso)
    assert c.fase == "latente" and c.sector_id == "riego"


async def test_llm_exception_on_one_case_does_not_stop_the_others(duena):
    malo, bueno = await _caso(duena), await _caso(duena)

    async def completar(sistema, texto, esquema, *, contexto):
        if "MALO" in texto:
            raise RuntimeError("proveedor caído")
        return llm.Resultado(esquema.model_validate(VALIDA, context=contexto), 1, 100)

    async with SessionLocal() as s:
        (await s.get(Caso, malo)).descripcion = "MALO"
        await s.commit()
    await _correr(completar)
    assert await _props(malo) == [] and len(await _props(bueno)) == 1


async def test_approval_marks_case_validado(client, make_user, duena):
    caso = await _caso(duena)
    await _correr()
    await _aprobar(client, make_user, caso)
    async with SessionLocal() as s:
        assert (await s.get(Caso, caso)).calidad.value == "validado"


async def test_acta_case_gets_fields_but_no_demands(client, make_user, duena):
    # An acta case already holds its points as commitments: the same text must not come back as
    # demands (simulacro El Alto, 05/11/2026).
    caso = await _caso(duena)
    async with SessionLocal() as s:
        acuerdo = Acuerdo(caso_id=caso, origen=Origen.manual)
        s.add(acuerdo)
        await s.flush()
        s.add(Compromiso(acuerdo_id=acuerdo.id, texto="Piletas", origen=Origen.manual))
        await s.commit()
    await _correr()
    assert (await _aprobar(client, make_user, caso)).status_code == 200
    async with SessionLocal() as s:
        assert (await s.get(Caso, caso)).sector_id == "riego"
        assert not (await s.scalars(select(Demanda).where(Demanda.caso_id == caso))).all()


async def test_vigilancia_case_gets_fields_but_no_demands(client, make_user, duena):
    caso = await _caso(duena)
    await _correr()
    async with SessionLocal() as s:
        (await s.get(Caso, caso)).estado = "vigilancia"
        await s.commit()
    assert (await _aprobar(client, make_user, caso)).status_code == 200
    async with SessionLocal() as s:
        assert (await s.get(Caso, caso)).sector_id == "riego"
        assert not (await s.scalars(select(Demanda).where(Demanda.caso_id == caso))).all()


async def test_correction_cannot_leave_municipal_case_without_municipio(client, make_user, duena):
    caso = await _caso(duena)
    await _correr()
    body = {"correccion": {"alcance": "municipal", "municipio_ine": None}, "motivo": "Probando"}
    r = await _aprobar(client, make_user, caso, body, "corregir")
    assert r.status_code == 409 and "municipio" in r.json()["detail"]
    async with SessionLocal() as s:
        assert (await s.get(Caso, caso)).alcance == Alcance.nacional


async def test_a_case_born_from_the_press_is_classified(duena):
    # Ensayo 06/11/2026: cases created from a media proposal (origen ia) stayed with no phase.
    caso = await _caso(duena, origen=Origen.ia)
    await _correr()
    assert len(await _props(caso)) == 1
