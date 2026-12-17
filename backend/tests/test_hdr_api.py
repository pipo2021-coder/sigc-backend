import uuid

import pytest
from sqlalchemy import delete, select

from app.api.hdr import get_existe_nur
from app.core.db import SessionLocal
from app.main import app
from app.models import Caso, CasoHdr
from app.models.base import Rol
from tests.conftest import login
from tests.test_caso_hdr import _caso_simple, limpia_hdr  # noqa: F401


@pytest.fixture
def codice():
    estado = {"existe": True}

    def leer(fuente, nur):
        if isinstance(estado["existe"], Exception):
            raise estado["existe"]
        return estado["existe"]

    app.dependency_overrides[get_existe_nur] = lambda: leer
    yield estado
    app.dependency_overrides.pop(get_existe_nur, None)


def _nur():
    return f"H{uuid.uuid4().hex[:8]}"


async def _hdrs(client, caso_id):
    return (await client.get(f"/api/casos/{caso_id}")).json()


async def test_add_existing_hdr_sets_principal_and_shows_in_file(
    client, make_user, institucion, codice
):
    caso_id = await _caso_simple(institucion)
    await login(client, (await make_user(Rol.analista)).email)
    nur = _nur()
    r = await client.post(f"/api/casos/{caso_id}/hdr", json={"fuente": "codice2", "nur": nur})
    assert r.status_code == 201
    ficha = await _hdrs(client, caso_id)
    assert ficha["codice_expediente"] == f"codice2:{nur}"
    assert [(h["nur"], h["origen"]) for h in ficha["hdrs"]] == [(nur, "manual")]
    segunda = _nur()
    await client.post(f"/api/casos/{caso_id}/hdr", json={"fuente": "codice_emapa", "nur": segunda})
    ficha = await _hdrs(client, caso_id)
    assert ficha["codice_expediente"] == f"codice2:{nur}"  # principal untouched
    assert [h["nur"] for h in ficha["hdrs"]] == [nur, segunda]


async def test_unknown_hdr_422_and_bad_nur_422(client, make_user, institucion, codice):
    caso_id = await _caso_simple(institucion)
    await login(client, (await make_user(Rol.analista)).email)
    codice["existe"] = False
    r = await client.post(f"/api/casos/{caso_id}/hdr", json={"fuente": "codice2", "nur": _nur()})
    assert r.status_code == 422 and r.json()["detail"] == "La hoja de ruta no existe en CÓDICE."
    r = await client.post(f"/api/casos/{caso_id}/hdr", json={"fuente": "codice2", "nur": "a b!"})
    assert r.status_code == 422


async def test_hdr_of_another_case_409_with_code(client, make_user, institucion, codice):
    nur = _nur()
    otro = await _caso_simple(institucion)
    mio = await _caso_simple(institucion)
    await login(client, (await make_user(Rol.analista)).email)
    await client.post(f"/api/casos/{otro}/hdr", json={"fuente": "codice2", "nur": nur})
    r = await client.post(f"/api/casos/{mio}/hdr", json={"fuente": "codice2", "nur": nur})
    async with SessionLocal() as s:
        codigo = await s.scalar(select(Caso.codigo).where(Caso.id == otro))
    assert r.status_code == 409
    assert r.json()["detail"] == f"La hoja de ruta ya está asociada al caso {codigo}."


async def test_codice_down_503(client, make_user, institucion, codice):
    caso_id = await _caso_simple(institucion)
    await login(client, (await make_user(Rol.analista)).email)
    codice["existe"] = ConnectionError("down")
    r = await client.post(f"/api/casos/{caso_id}/hdr", json={"fuente": "codice2", "nur": _nur()})
    assert r.status_code == 503 and r.json()["detail"] == "CÓDICE no responde; intente de nuevo."


async def test_entidad_role_forbidden(client, make_user, institucion, codice):
    caso_id = await _caso_simple(institucion)
    await login(client, (await make_user(Rol.entidad, entidad_id=institucion.id)).email)
    r = await client.post(f"/api/casos/{caso_id}/hdr", json={"fuente": "codice2", "nur": _nur()})
    assert r.status_code == 403
    r = await client.delete(f"/api/casos/{caso_id}/hdr/{uuid.uuid4()}")
    assert r.status_code == 403


async def test_deleting_principal_promotes_next_then_null(client, make_user, institucion, codice):
    caso_id = await _caso_simple(institucion)
    await login(client, (await make_user(Rol.analista)).email)
    a, b = _nur(), _nur()
    for nur in (a, b):
        await client.post(f"/api/casos/{caso_id}/hdr", json={"fuente": "codice2", "nur": nur})
    ids = {h["nur"]: h["id"] for h in (await _hdrs(client, caso_id))["hdrs"]}
    assert (await client.delete(f"/api/casos/{caso_id}/hdr/{ids[a]}")).status_code == 204
    ficha = await _hdrs(client, caso_id)
    assert ficha["codice_expediente"] == f"codice2:{b}" and len(ficha["hdrs"]) == 1
    assert (await client.delete(f"/api/casos/{caso_id}/hdr/{ids[b]}")).status_code == 204
    assert (await _hdrs(client, caso_id))["codice_expediente"] is None
    assert (await client.delete(f"/api/casos/{caso_id}/hdr/{ids[b]}")).status_code == 404
    async with SessionLocal() as s:
        assert not await s.scalar(select(CasoHdr).where(CasoHdr.caso_id == caso_id))
        await s.execute(delete(CasoHdr).where(CasoHdr.caso_id == caso_id))


async def test_suggestion_falls_back_to_a_secondary_hdr(client, make_user, institucion):
    from app.api.casos import get_destinos_reader
    from tests.test_sugerencias import _escenario, _get

    unidad, caso, demanda, _ = await _escenario(institucion)  # principal: codice2:NUR-1
    async with SessionLocal() as s:
        s.add(CasoHdr(caso_id=caso.id, fuente="codice2", nur="NUR-2", origen="manual"))
        await s.commit()
    visto = []

    def leer(fuente, nur):
        visto.append(nur)
        return [unidad.codice_oficina_id] if nur == "NUR-2" else []

    app.dependency_overrides[get_destinos_reader] = lambda: leer
    try:
        await login(client, (await make_user(Rol.analista)).email)
        r = await _get(client, caso, "demanda", demanda)
    finally:
        app.dependency_overrides.pop(get_destinos_reader, None)
    assert visto == ["NUR-1", "NUR-2"] and r.json()["entidad"]["id"] == str(unidad.id)


async def test_same_case_duplicate_409(client, make_user, institucion, codice):
    caso_id = await _caso_simple(institucion)
    await login(client, (await make_user(Rol.analista)).email)
    cuerpo = {"fuente": "codice2", "nur": _nur()}
    await client.post(f"/api/casos/{caso_id}/hdr", json=cuerpo)
    r = await client.post(f"/api/casos/{caso_id}/hdr", json=cuerpo)
    assert (
        r.status_code == 409
        and r.json()["detail"] == "La hoja de ruta ya está asociada a este caso."
    )


async def test_race_on_unique_gives_409_not_500(
    client, make_user, institucion, codice, monkeypatch
):
    import app.services.hdr as api_hdr  # the shared check lives here

    nur = _nur()
    otro, mio = await _caso_simple(institucion), await _caso_simple(institucion)
    async with SessionLocal() as s:
        s.add(CasoHdr(caso_id=otro, fuente="codice2", nur=nur, origen="manual"))
        await s.commit()
        codigo = await s.scalar(select(Caso.codigo).where(Caso.id == otro))
    real, llamadas = api_hdr.hdr_con_caso, []

    async def ciego(session, fuente, nur_):  # the pre-check misses the concurrent insert
        llamadas.append(1)
        return None if len(llamadas) == 1 else await real(session, fuente, nur_)

    monkeypatch.setattr(api_hdr, "hdr_con_caso", ciego)
    await login(client, (await make_user(Rol.analista)).email)
    r = await client.post(f"/api/casos/{mio}/hdr", json={"fuente": "codice2", "nur": nur})
    assert r.status_code == 409 and codigo in r.json()["detail"]


async def test_other_institution_and_foreign_hdr_404(client, make_user, institucion, codice):
    from app.models import Entidad
    from app.models.base import Alcance, Origen

    async with SessionLocal() as s:
        ajena = Entidad(
            nombre=f"Ajena {uuid.uuid4().hex[:6]}", nivel=Alcance.nacional, origen=Origen.manual
        )
        s.add(ajena)
        await s.commit()
    del_otro = await _caso_simple(ajena)
    mio, otro_mio = await _caso_simple(institucion), await _caso_simple(institucion)
    await login(client, (await make_user(Rol.analista)).email)
    cuerpo = {"fuente": "codice2", "nur": _nur()}
    assert (await client.post(f"/api/casos/{del_otro}/hdr", json=cuerpo)).status_code == 404
    assert (await client.delete(f"/api/casos/{del_otro}/hdr/{uuid.uuid4()}")).status_code == 404
    hdr_id = (await client.post(f"/api/casos/{otro_mio}/hdr", json=cuerpo)).json()["id"]
    assert (await client.delete(f"/api/casos/{mio}/hdr/{hdr_id}")).status_code == 404


async def test_add_and_remove_are_audited(client, make_user, institucion, codice):
    from app.models import Auditoria

    caso_id = await _caso_simple(institucion)
    await login(client, (await make_user(Rol.analista)).email)
    hdr_id = (
        await client.post(f"/api/casos/{caso_id}/hdr", json={"fuente": "codice2", "nur": _nur()})
    ).json()["id"]
    await client.delete(f"/api/casos/{caso_id}/hdr/{hdr_id}")
    async with SessionLocal() as s:
        acciones = set(
            await s.scalars(
                select(Auditoria.accion).where(
                    Auditoria.objeto_tipo == "caso_hdr", Auditoria.objeto_id == hdr_id
                )
            )
        )
    assert {"crear", "eliminar"} <= acciones, acciones


async def test_hdr_api_accepts_v2_source(client, make_user, institucion, codice):
    caso_id = await _caso_simple(institucion)
    await login(client, (await make_user(Rol.analista)).email)
    nur = f"E-MDPMAyA/26{uuid.uuid4().int % 10**4:04d}-0001"
    r = await client.post(
        f"/api/casos/{caso_id}/hdr", json={"fuente": "codice_v2", "nur": f" {nur.lower()} "}
    )
    assert r.status_code == 201
    assert (await _hdrs(client, caso_id))["codice_expediente"] == f"codice_v2:{nur}"
