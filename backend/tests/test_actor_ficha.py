"""GET /api/actores/{id}: the actor record, an organization or a person (B2-43)."""

import json
import uuid
from datetime import UTC, datetime

from app.core.db import SessionLocal
from app.models import Caso, CasoActor, Conocimiento, Contacto, Entidad, Persona
from app.models.base import Alcance, Origen, Rol
from app.models.caso import RolActor
from app.services.conocimiento import clave
from tests.conftest import login
from tests.test_actores_ranking import _caso, _org


def _nombre(base: str) -> str:
    return f"{base} " + "".join(chr(97 + int(c, 16)) for c in uuid.uuid4().hex[:8])


async def _ficha(nombre, tipo, datos, resumen="Agrupa regantes.", **ids):
    async with SessionLocal() as s:
        s.add(Conocimiento(
            tipo=tipo, nombre=nombre, clave=clave(nombre), origen=Origen.ia, estado="investigado",
            alias=[], datos=datos, fuentes=[{"titulo": "t", "url": "https://x.bo"}],
            campos_corregidos=[], intentos=1, confianza=0.8, resumen=resumen,
            investigado_at=datetime(2026, 11, 1, tzinfo=UTC), **ids,
        ))  # fmt: skip
        await s.commit()


async def _otra_institucion():
    async with SessionLocal() as s:
        e = Entidad(nombre=f"Otra {uuid.uuid4().hex[:6]}", nivel=Alcance.nacional,
                    origen=Origen.manual)  # fmt: skip
        s.add(e)
        await s.commit()
        return e


async def _org_con_caso(institucion):
    org = await _org(_nombre("Federación de Regantes"))
    viejo = await _caso(institucion.id, [org], estado="conflicto")
    nuevo = await _caso(institucion.id, [org])
    ajeno = await _caso((await _otra_institucion()).id, [org])
    ref = _nombre("María Quispe")
    async with SessionLocal() as s:
        p = Persona(nombre=ref, nombre_normalizado=clave(ref), cargo="Secretaria",
                    organizacion_id=org.id, origen=Origen.ia)  # fmt: skip
        s.add(p)
        await s.flush()
        s.add(Contacto(caso_id=nuevo.id, nombre=ref, cargo="Secretaria", organizacion_id=org.id,
                       persona_id=p.id, telefonos=["70000000"], origen=Origen.ia))  # fmt: skip
        s.add(Contacto(caso_id=ajeno.id, nombre="Ajeno", organizacion_id=org.id,
                       telefonos=["71111111"], origen=Origen.ia))  # fmt: skip
        await s.commit()
    await _ficha(org.nombre_normalizado, "organizacion", {"sigla": "FR"}, organizacion_id=org.id)
    return org, viejo, nuevo, p


async def test_organization_record_for_analyst(client, institucion, make_user):
    org, viejo, nuevo, p = await _org_con_caso(institucion)
    await login(client, (await make_user(Rol.analista)).email)
    r = await client.get(f"/api/actores/{org.id}")
    assert r.status_code == 200, r.text
    d = r.json()
    assert d["tipo"] == "organizacion" and d["id"] == str(org.id) and d["sigla"] == "XY"
    assert {"organizacion_tipo", "alcance"} <= set(d)
    assert [c["codigo"] for c in d["casos"]] == [nuevo.codigo, viejo.codigo]  # newest first
    assert d["casos"][0] == {
        "id": str(nuevo.id), "codigo": nuevo.codigo, "titulo": "C", "estado": "acuerdo",
        "rol": "demandante", "por_confirmar": False,
    }  # fmt: skip
    f = d["ficha"]
    assert f["resumen"] == "Agrupa regantes." and f["datos"] == {"sigla": "FR"}
    assert f["confianza"] == 0.8 and f["estado"] == "investigado" and f["investigado_at"]
    assert f["fuentes"] == [{"titulo": "t", "url": "https://x.bo"}]
    assert d["referentes"] == [{"id": str(p.id), "nombre": p.nombre, "cargo": "Secretaria"}]
    # only contacts of visible cases (rule 8)
    assert d["contactos"] == [
        {"nombre": p.nombre, "cargo": "Secretaria", "telefonos": ["70000000"],
         "caso_codigo": nuevo.codigo}
    ]  # fmt: skip


async def test_authority_gets_no_contacts(client, institucion, make_user):
    org, *_ = await _org_con_caso(institucion)
    await login(client, (await make_user(Rol.autoridad)).email)
    r = await client.get(f"/api/actores/{org.id}")
    assert r.status_code == 200, r.text
    assert r.json()["contactos"] is None


async def test_other_institution_or_unknown_is_404(client, institucion, make_user):
    org, *_ = await _org_con_caso(institucion)
    sola = await _org(_nombre("Solo Ajena"))
    await _caso((await _otra_institucion()).id, [sola])
    await login(client, (await make_user(Rol.analista)).email)
    for actor_id in (sola.id, uuid.uuid4()):
        r = await client.get(f"/api/actores/{actor_id}")
        assert r.status_code == 404 and r.json()["detail"] == "Actor no encontrado."
    otro = await _otra_institucion()
    await login(client, (await make_user(Rol.analista, institucion_id=otro.id)).email)
    assert (await client.get(f"/api/actores/{org.id}")).status_code == 404


async def test_consulta_has_no_access(client, institucion, make_user):
    org, *_ = await _org_con_caso(institucion)
    await login(client, (await make_user(Rol.consulta)).email)
    assert (await client.get(f"/api/actores/{org.id}")).status_code == 403


async def test_person_record_keeps_only_role_and_whom_it_represents(client, institucion, make_user):
    org = await _org(_nombre("Central Obrera"))
    caso = await _caso(institucion.id, [])
    nombre = _nombre("Juan Mamani")
    async with SessionLocal() as s:
        p = Persona(nombre=nombre, nombre_normalizado=clave(nombre), cargo="Ejecutivo",
                    organizacion_id=org.id, origen=Origen.ia)  # fmt: skip
        s.add(p)
        await s.flush()
        s.add(CasoActor(caso_id=caso.id, persona_id=p.id, rol=RolActor.demandante,
                        por_confirmar=True))  # fmt: skip
        s.add(Contacto(caso_id=caso.id, nombre=nombre, persona_id=p.id, telefonos=["72222222"],
                       origen=Origen.ia))  # fmt: skip
        await s.commit()
    datos = {"cargo": "Ejecutivo", "representa": "COB", "rol": "dirigente", "domicilio": "x",
             "familia": ["y"]}  # fmt: skip
    await _ficha(nombre, "persona", datos, persona_id=p.id)
    await login(client, (await make_user(Rol.analista)).email)
    r = await client.get(f"/api/actores/{p.id}")
    assert r.status_code == 200, r.text
    d = r.json()
    assert d["tipo"] == "persona" and d["nombre"] == nombre and d["cargo"] == "Ejecutivo"
    # the organization is in no visible case: named, but not linkable
    assert d["representa"] == {"id": str(org.id), "nombre": org.nombre_normalizado,
                               "visible": False}  # fmt: skip
    assert d["ficha"]["datos"] == {"cargo": "Ejecutivo", "representa": "COB", "rol": "dirigente"}
    assert d["casos"][0]["por_confirmar"] is True and d["referentes"] == []
    assert d["contactos"][0]["telefonos"] == ["72222222"]


async def test_person_seen_only_by_another_institution_stays_hidden(client, institucion, make_user):
    """Rule 8 for persons: visible only as actor or contact of a case the user can see."""
    org, _, nuevo, _ = await _org_con_caso(institucion)
    ajeno = await _caso((await _otra_institucion()).id, [])
    nombre = _nombre("Oculta Ajena")
    async with SessionLocal() as s:
        p = Persona(nombre=nombre, nombre_normalizado=clave(nombre), cargo="Vocal",
                    organizacion_id=org.id, origen=Origen.ia)  # fmt: skip
        s.add(p)
        await s.flush()
        s.add(CasoActor(caso_id=ajeno.id, persona_id=p.id, rol=RolActor.demandante))
        await s.commit()
    await login(client, (await make_user(Rol.analista)).email)
    d = (await client.get(f"/api/actores/{org.id}")).json()
    assert str(p.id) not in {r["id"] for r in d["referentes"]} and nombre not in str(d)
    r = await client.get(f"/api/actores/{p.id}")
    assert r.status_code == 404 and r.json()["detail"] == "Actor no encontrado."
    r = await client.post(
        f"/api/casos/{nuevo.id}/actores", json={"rol": "demandante", "persona_id": str(p.id)}
    )
    assert r.status_code == 404 and r.json()["detail"] == "Persona no encontrada."


async def test_stored_cards_are_scrubbed_on_read(client, institucion, make_user):
    """Cards saved before the investigator's scrub still reach nobody with a phone or ID number."""
    org = await _org(_nombre("Federación Vieja"))
    caso = await _caso(institucion.id, [org])
    nombre = _nombre("Pedro Viejo")
    async with SessionLocal() as s:
        p = Persona(nombre=nombre, nombre_normalizado=clave(nombre), origen=Origen.ia)
        s.add(p)
        await s.flush()
        s.add(CasoActor(caso_id=caso.id, persona_id=p.id, rol=RolActor.demandado))
        await s.commit()
    await _ficha(org.nombre_normalizado, "organizacion", {"sede": {"tel": ["2 2412345"]}},
                 organizacion_id=org.id, resumen="Llame al 71234567.")  # fmt: skip
    await _ficha(nombre, "persona", {"cargo": ["Dirigente, CI 8901234"], "rol": "CI 9.123.456"},
                 persona_id=p.id, resumen="Ejecutivo, CI 7.654.321 LP.")  # fmt: skip
    await login(client, (await make_user(Rol.autoridad)).email)
    texto = json.dumps((await client.get(f"/api/actores/{org.id}")).json())
    assert "71234567" not in texto and "2412345" not in texto
    texto = json.dumps((await client.get(f"/api/actores/{p.id}")).json())
    for numero in ("8901234", "9.123.456", "7.654.321"):
        assert numero not in texto


async def test_contact_only_person_hidden_from_who_cannot_see_contacts(
    client, institucion, make_user
):
    """Rule 3: being a contact counts only for whoever may see contacts."""
    org, _, _, p = await _org_con_caso(institucion)  # p is only a contact of a visible case
    await login(client, (await make_user(Rol.autoridad)).email)
    assert (await client.get(f"/api/actores/{org.id}")).json()["referentes"] == []
    r = await client.get(f"/api/actores/{p.id}")
    assert r.status_code == 404 and r.json()["detail"] == "Actor no encontrado."
    await login(client, (await make_user(Rol.analista)).email)
    assert [x["id"] for x in (await client.get(f"/api/actores/{org.id}")).json()["referentes"]] == [
        str(p.id)
    ]
    assert (await client.get(f"/api/actores/{p.id}")).status_code == 200


async def test_represented_organization_visible_when_in_a_visible_case(
    client, institucion, make_user
):
    org, _, nuevo, p = await _org_con_caso(institucion)
    async with SessionLocal() as s:
        s.add(CasoActor(caso_id=nuevo.id, persona_id=p.id, rol=RolActor.demandante))
        await s.commit()
    await login(client, (await make_user(Rol.autoridad)).email)
    d = (await client.get(f"/api/actores/{p.id}")).json()
    assert d["representa"] == {"id": str(org.id), "nombre": org.nombre_normalizado,
                               "visible": True}  # fmt: skip


async def test_free_texts_blanked_for_who_cannot_see_contacts(client, institucion, make_user):
    """B2-01 on the actor record: a phone or a labelled CI written in a case title reaches the
    authority blanked; the analyst still reads it whole."""
    org, viejo, *_ = await _org_con_caso(institucion)
    async with SessionLocal() as s:
        caso = await s.get(Caso, viejo.id)
        caso.titulo = "Bloqueo; llamar al 71234567, CI 4567890 LP"
        await s.commit()
    await login(client, (await make_user(Rol.autoridad)).email)
    r = await client.get(f"/api/actores/{org.id}")
    assert r.status_code == 200, r.text
    assert "71234567" not in r.text and "4567890" not in r.text
    await login(client, (await make_user(Rol.analista)).email)
    titulos = [c["titulo"] for c in (await client.get(f"/api/actores/{org.id}")).json()["casos"]]
    assert "Bloqueo; llamar al 71234567, CI 4567890 LP" in titulos
