"""Actors (organizations or persons) registered by the system from the Detector's research."""

import uuid

import pytest
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError

from app.core.db import SessionLocal
from app.models import (
    CasoActor,
    Conocimiento,
    Contacto,
    Documento,
    Organizacion,
    Persona,
    Propuesta,
)
from app.models.base import Alcance, Calidad, Origen, Rol
from app.models.caso import RolActor
from app.services import carga_simat, resumen_diario
from app.services.actores import aplicar_actores
from app.services.conocimiento import clave
from tests.conftest import login
from tests.test_carga_codice import _caso, _propuesta, duena, limpio  # noqa: F401


def _sufijo() -> str:
    return uuid.uuid4().hex[:6].upper()


async def _ficha(tipo, nombre, confianza=0.9, **extra) -> str:
    async with SessionLocal() as s:
        f = Conocimiento(
            tipo=tipo, nombre=nombre, clave=clave(nombre), origen=Origen.ia, estado="investigado",
            alias=extra.pop("alias", []), datos=extra.pop("datos", {}), fuentes=[],
            campos_corregidos=[], intentos=1, confianza=confianza, **extra,
        )  # fmt: skip
        s.add(f)
        await s.commit()
        return str(f.id)


def _item(nombre, tipo, rol, conocimiento_id=None, representa=None, cargo=None) -> dict:
    return {
        "nombre": nombre, "tipo": tipo, "contexto": "", "rol": rol, "representa": representa,
        "cargo": cargo, "conocimiento_id": conocimiento_id,
    }  # fmt: skip


async def _aprobar(client, make_user, investigacion, telefonos=(), **det) -> object:
    pid, nur = await _propuesta(**det)
    async with SessionLocal() as s:
        p = await s.get(Propuesta, pid)
        p.contenido = {**p.contenido, "investigacion": investigacion, "telefonos": list(telefonos)}
        await s.commit()
    await login(client, (await make_user(Rol.analista)).email)
    r = await client.post(f"/api/propuestas/{pid}/aprobar")
    assert r.status_code == 200, r.text
    return await _caso(nur)


async def _actores(caso_id) -> list[CasoActor]:
    async with SessionLocal() as s:
        return list(await s.scalars(select(CasoActor).where(CasoActor.caso_id == caso_id)))


async def test_new_organization_registered_with_research(client, make_user, duena):  # noqa: F811
    nombre = f"Central Agraria de Tiraque {_sufijo()}"
    fid = await _ficha(
        "organizacion", nombre, alias=["CAT"], departamento="Cochabamba",
        datos={"tipo": "federacion", "alcance": "municipal", "municipio": "Tiraque"},
    )  # fmt: skip
    inv = {"actor": _item(nombre, "organizacion", "actor", fid), "referentes": [], "citas": []}
    caso = await _aprobar(client, make_user, inv, organizacion=nombre)
    (actor,) = await _actores(caso.id)
    assert actor.rol == RolActor.demandante and actor.persona_id is None
    assert actor.por_confirmar is False
    async with SessionLocal() as s:
        org = await s.get(Organizacion, actor.organizacion_id)
        assert org.nombre_normalizado == nombre and org.origen == Origen.ia
        assert org.tipo == "federacion" and org.alcance == Alcance.municipal
        assert org.municipio_ine == "031601" and "CAT" in org.alias  # Tiraque (INE)
        assert (await s.get(Conocimiento, uuid.UUID(fid))).organizacion_id == org.id


async def test_organization_type_outside_the_catalog_is_left_empty(client, make_user, duena):  # noqa: F811
    nombre = f"Asociación Inventada {_sufijo()}"
    fid = await _ficha(
        "organizacion", nombre, departamento="Narnia",
        datos={"tipo": "club_secreto", "alcance": "galactico", "municipio": "Ciudad X"},
    )  # fmt: skip
    inv = {"actor": _item(nombre, "organizacion", "actor", fid), "referentes": [], "citas": []}
    caso = await _aprobar(client, make_user, inv, organizacion=nombre)
    (actor,) = await _actores(caso.id)
    async with SessionLocal() as s:
        org = await s.get(Organizacion, actor.organizacion_id)
        assert org.tipo is None and org.alcance is None and org.municipio_ine is None


async def test_same_organization_spelled_differently_is_reused(client, make_user, duena):  # noqa: F811
    sufijo = _sufijo()
    largo = f"Federación Sindical Única de Trabajadores Campesinos {sufijo}"
    async with SessionLocal() as s:
        org = Organizacion(id=uuid.uuid4(), nombre_normalizado=largo, origen=Origen.manual)
        s.add(org)
        await s.commit()
        antes = await s.scalar(select(func.count()).select_from(Organizacion))
    corto = f"FSUTC {sufijo}"
    fid = await _ficha("organizacion", corto, alias=[largo.upper().replace("Ú", "U")])
    inv = {"actor": _item(corto, "organizacion", "actor", fid), "referentes": [], "citas": []}
    caso = await _aprobar(client, make_user, inv, organizacion=corto)
    (actor,) = await _actores(caso.id)
    assert actor.organizacion_id == org.id and actor.por_confirmar is False
    async with SessionLocal() as s:
        assert await s.scalar(select(func.count()).select_from(Organizacion)) == antes
        assert (await s.get(Conocimiento, uuid.UUID(fid))).organizacion_id == org.id


async def test_person_without_organization_is_the_actor(client, make_user, duena):  # noqa: F811
    nombre = f"Juan Pérez Mamani {_sufijo()}"
    fid = await _ficha("persona", nombre, confianza=0.8)
    async with SessionLocal() as s:
        antes = await s.scalar(select(func.count()).select_from(Organizacion))
    inv = {"actor": _item(nombre, "persona", "actor", fid), "referentes": [], "citas": []}
    caso = await _aprobar(client, make_user, inv, organizacion=None)
    (actor,) = await _actores(caso.id)
    assert actor.organizacion_id is None and actor.rol == RolActor.demandante
    async with SessionLocal() as s:
        persona = await s.get(Persona, actor.persona_id)
        assert persona.nombre == nombre and persona.origen == Origen.ia
        assert persona.nombre_normalizado == clave(nombre)
        assert not hasattr(persona, "ci") and not hasattr(persona, "telefonos")
        assert (await s.get(Conocimiento, uuid.UUID(fid))).persona_id == persona.id
        assert await s.scalar(select(func.count()).select_from(Organizacion)) == antes
    # The case detail lists a person actor without crashing.
    r = await client.get(f"/api/casos/{caso.id}")
    assert r.status_code == 200, r.text


async def test_signer_is_referent_not_actor(client, make_user, duena):  # noqa: F811
    sufijo = _sufijo()
    org_nombre = f"Central de Regantes {sufijo}"
    async with SessionLocal() as s:
        org = Organizacion(id=uuid.uuid4(), nombre_normalizado=org_nombre, origen=Origen.manual)
        s.add(org)
        await s.commit()
    firmante = f"María Quispe {sufijo}"
    fid = await _ficha("organizacion", org_nombre)
    inv = {
        "actor": _item(org_nombre, "organizacion", "actor", fid),
        "referentes": [
            _item(firmante, "persona", "referente", representa=org_nombre, cargo="Secretaria")
        ],
        "citas": [],
    }
    caso = await _aprobar(
        client, make_user, inv, telefonos=["70000000"], organizacion=org_nombre,
        representante={"nombre": firmante, "cargo": "Secretaria"},
    )  # fmt: skip
    (actor,) = await _actores(caso.id)
    assert actor.organizacion_id == org.id
    async with SessionLocal() as s:
        persona = await s.scalar(select(Persona).where(Persona.nombre == firmante))
        assert persona.organizacion_id == org.id and persona.cargo == "Secretaria"
        (contacto,) = await s.scalars(select(Contacto).where(Contacto.caso_id == caso.id))
        assert contacto.persona_id == persona.id and contacto.organizacion_id == org.id
        assert contacto.telefonos == ["70000000"]
        # rule 7: nobody reviewed it yet (B2-45)
        assert contacto.origen == Origen.ia and contacto.calidad == Calidad.original


async def test_low_confidence_actor_is_flagged_por_confirmar(client, make_user, duena):  # noqa: F811
    nombre = f"Comité Cívico Dudoso {_sufijo()}"
    fid = await _ficha("organizacion", nombre, confianza=0.4)
    inv = {"actor": _item(nombre, "organizacion", "actor", fid), "referentes": [], "citas": []}
    caso = await _aprobar(client, make_user, inv, organizacion=nombre)
    (actor,) = await _actores(caso.id)
    assert actor.por_confirmar is True
    analista = await make_user(Rol.analista)
    async with SessionLocal() as s:
        resumen = await resumen_diario.armar(s, analista)
    assert any(a["caso"] == caso.codigo for a in resumen["actores_por_confirmar"])
    assert "Actores por confirmar" in resumen_diario.texto(resumen)


async def test_simat_person_actor_registered_as_persona(duena):  # noqa: F811
    from tests.test_asignacion import _caso as _caso_existente

    caso, _, _ = await _caso_existente(duena)
    nombre = f"PEDRO CONDORI {_sufijo()}"
    actores = [{"nombre": nombre, "rol": "demandante", "posible_persona": True}]
    async with SessionLocal() as s:
        await carga_simat.vincular_organizaciones(s, caso, actores)
        await s.commit()
    (actor,) = await _actores(caso.id)
    assert actor.organizacion_id is None and actor.rol == RolActor.demandante
    async with SessionLocal() as s:
        assert (await s.get(Persona, actor.persona_id)).nombre == nombre


@pytest.mark.parametrize("ambos", [True, False])
async def test_actor_check_exactly_one(duena, ambos):  # noqa: F811
    from tests.test_asignacion import _caso as _caso_existente

    caso, _, _ = await _caso_existente(duena)
    async with SessionLocal() as s:
        org = Organizacion(nombre_normalizado=f"Org {_sufijo()}", origen=Origen.manual)
        persona = Persona(nombre="X", nombre_normalizado="x", origen=Origen.manual)
        s.add_all([org, persona])
        await s.flush()
        ids = {"organizacion_id": org.id, "persona_id": persona.id} if ambos else {}
        s.add(CasoActor(caso_id=caso.id, rol=RolActor.demandante, **ids))
        with pytest.raises(IntegrityError):
            await s.flush()
        await s.rollback()


@pytest.mark.parametrize("existente_por_sigla", [True, False])
async def test_organization_matched_by_sigla_is_reused(
    client,
    make_user,
    duena,  # noqa: F811
    existente_por_sigla,  # noqa: F811
):
    sigla = f"AP{_sufijo()}"
    largo = f"Asociación de Productores Integrales {sigla}"
    async with SessionLocal() as s:
        org = Organizacion(
            nombre_normalizado=largo if existente_por_sigla else sigla,
            sigla=sigla if existente_por_sigla else None, alias=[], origen=Origen.manual,
        )  # fmt: skip
        s.add(org)
        await s.commit()
        antes = await s.scalar(select(func.count()).select_from(Organizacion))
    # card "APxxx" with no aliases, or the full name whose sigla is the existing one's name
    nombre = sigla.lower() if existente_por_sigla else largo
    datos = {} if existente_por_sigla else {"sigla": sigla}
    fid = await _ficha("organizacion", nombre, datos=datos)
    inv = {"actor": _item(nombre, "organizacion", "actor", fid), "referentes": [], "citas": []}
    caso = await _aprobar(client, make_user, inv, organizacion=nombre)
    (actor,) = await _actores(caso.id)
    assert actor.organizacion_id == org.id
    async with SessionLocal() as s:
        assert await s.scalar(select(func.count()).select_from(Organizacion)) == antes


async def test_malformed_card_id_links_the_actor_without_the_card(client, make_user, duena):  # noqa: F811
    nombre = f"Comunidad Sin Ficha {_sufijo()}"
    inv = {
        "actor": _item(nombre, "organizacion", "actor", "no-es-un-uuid"),
        "referentes": [],
        "citas": [],
    }
    caso = await _aprobar(client, make_user, inv, organizacion=nombre)
    (actor,) = await _actores(caso.id)
    assert actor.organizacion_id is not None and actor.por_confirmar is True


async def test_person_actor_reaches_list_search_and_simat_copy(  # noqa: F811
    client, make_user, institucion
):
    from app.models.caso import TipoOrigen
    from tests.test_sync_simat import _foto_de
    from tests.test_tablero import _nuevo_caso

    nombre = f"Rosa Mamani {_sufijo()}"
    async with SessionLocal() as s:
        caso = _nuevo_caso(institucion.id, TipoOrigen.pliego, "recibido")
        persona = Persona(nombre=nombre, nombre_normalizado=clave(nombre), origen=Origen.ia)
        s.add_all([caso, persona])
        await s.flush()
        s.add(CasoActor(caso_id=caso.id, persona_id=persona.id, rol=RolActor.demandante))
        await s.commit()
    await login(client, (await make_user(Rol.analista)).email)
    r = (await client.get("/api/casos", params={"q": nombre})).json()
    (item,) = r["items"]
    assert item["id"] == str(caso.id) and item["organizacion"] == nombre
    assert (await _foto_de(caso.id))["actores"]["demandantes"] == [nombre]


async def _documento() -> uuid.UUID:
    async with SessionLocal() as s:
        doc = Documento(
            tipo="otro", archivo_path="x", sha256=uuid.uuid4().hex * 2, texto_extraido="t",
            extraccion={"metodo": "pdf_texto", "paginas": 1},
        )  # fmt: skip
        s.add(doc)
        await s.commit()
        return doc.id


async def test_same_signer_on_a_later_document_completes_the_contact(client, make_user, duena):  # noqa: F811
    """The pliego's signer signs the acta too: one contact per person and case, not per document."""
    sufijo = _sufijo()
    org_nombre = f"Asociación de Regantes {sufijo}"
    fid = await _ficha("organizacion", org_nombre)
    inv = {"actor": _item(org_nombre, "organizacion", "actor", fid), "referentes": [], "citas": []}
    caso = await _aprobar(client, make_user, inv, organizacion=org_nombre)
    firmante = f"Juan Mamani {sufijo}"
    pliego, acta = await _documento(), await _documento()
    async with SessionLocal() as s:
        rep = {"representante": {"nombre": firmante, "cargo": "Presidente"}}
        await aplicar_actores(s, caso.id, rep, ["70000000"], pliego)
        otra_vez = {"representante": {"nombre": firmante}}
        await aplicar_actores(s, caso.id, otra_vez, ["71111111"], acta)
        await s.commit()
    async with SessionLocal() as s:
        (contacto,) = await s.scalars(select(Contacto).where(Contacto.caso_id == caso.id))
    assert contacto.cargo == "Presidente"
    assert contacto.telefonos == ["70000000", "71111111"]
    assert contacto.origen == Origen.ia and contacto.calidad == Calidad.original
