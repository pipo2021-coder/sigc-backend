import uuid

from sqlalchemy import select

from app.core.context import user_id_var
from app.core.db import SessionLocal
from app.models import Auditoria, Caso, CasoHdr, Entidad
from app.models.base import Alcance, Origen, Rol
from app.models.caso import TipoOrigen
from tests.conftest import codigo_caso, login


def _caso(institucion, titulo="Original"):
    return Caso(
        id=uuid.uuid4(),
        codigo=codigo_caso(),
        tipo_origen=TipoOrigen.conflicto,
        titulo=titulo,
        estado="acuerdo",
        alcance=Alcance.nacional,
        institucion_propietaria_id=institucion.id,
        origen=Origen.manual,
    )


async def _armar(institucion, analista):
    """Case with a create, a title edit by `analista` and an HDR; plus another case's noise."""
    async with SessionLocal() as session:
        caso, otro = _caso(institucion), _caso(institucion, "Otro")
        session.add_all([caso, otro])
        await session.commit()
        token = user_id_var.set(analista.id)
        try:
            caso.titulo = "Nuevo título"
            session.add(
                CasoHdr(caso_id=caso.id, fuente="ccm", nur=uuid.uuid4().hex, origen="manual")
            )
            await session.commit()
        finally:
            user_id_var.reset(token)
        otro.titulo = "Otro editado"
        await session.commit()
    return caso, otro


async def test_historial_lists_case_rows_only(client, institucion, make_user):
    analista = await make_user(Rol.analista)
    caso, otro = await _armar(institucion, analista)
    await login(client, analista.email)

    r = await client.get(f"/api/casos/{caso.id}/historial")
    assert r.status_code == 200
    body = r.json()
    assert body["total"] == 3  # create, title edit, HDR create
    edit = next(i for i in body["items"] if i["accion"] == "actualizar")
    assert edit["cambios"] == [{"campo": "titulo", "antes": "Original", "despues": "Nuevo título"}]
    assert edit["usuario"] == analista.nombre
    assert (
        next(i for i in body["items"] if i["accion"] == "crear" and i["objeto_id"] == str(caso.id))[
            "usuario"
        ]
        == "Sistema"
    )
    assert str(otro.id) not in {i["objeto_id"] for i in body["items"]}


async def test_historial_includes_sync_rows_and_paginates(client, institucion, make_user):
    analista = await make_user(Rol.analista)
    caso, otro = await _armar(institucion, analista)
    item = str(uuid.uuid4())
    async with SessionLocal() as session:
        for iid in (item, str(uuid.uuid4())):
            session.add(
                Auditoria(
                    accion="sincronizar",
                    objeto_tipo="respuesta",
                    despues={
                        "nuevas": [
                            {
                                "tipo": "demanda",
                                "item_id": iid,
                                "respuesta_id": str(uuid.uuid4()),
                                "codice_documento_id": 999999,
                                "cite": "X",
                            }
                        ]
                    },
                )
            )
        # item_id belongs to the case only if one of its demandas/compromisos has it
        from app.models import Demanda

        session.add(
            Demanda(id=uuid.UUID(item), caso_id=caso.id, numero=1, texto="d", origen=Origen.manual)
        )
        await session.commit()
    await login(client, analista.email)

    body = (await client.get(f"/api/casos/{caso.id}/historial")).json()
    # 3 earlier + demanda create + the sync row naming the case's demanda
    assert body["total"] == 5
    assert sum(i["accion"] == "sincronizar" for i in body["items"]) == 1
    fechas = [i["fecha"] for i in body["items"]]
    assert fechas == sorted(fechas, reverse=True)
    page = (await client.get(f"/api/casos/{caso.id}/historial?limit=2&offset=4")).json()
    assert page["total"] == 5 and len(page["items"]) == 1


async def test_historial_permissions(client, institucion, make_user):
    analista = await make_user(Rol.analista)
    caso, _ = await _armar(institucion, analista)
    for rol in (Rol.autoridad, Rol.consulta):
        await login(client, (await make_user(rol)).email)
        assert (await client.get(f"/api/casos/{caso.id}/historial")).status_code == 403
    async with SessionLocal() as session:
        nombre = f"Ajena {uuid.uuid4().hex[:6]}"
        ajena = Entidad(nombre=nombre, nivel=Alcance.nacional, origen=Origen.manual)
        session.add(ajena)
        await session.commit()
    ajeno = await make_user(Rol.analista, institucion_id=ajena.id)
    await login(client, ajeno.email)
    assert (await client.get(f"/api/casos/{caso.id}/historial")).status_code == 404


async def test_contact_changes_shown_to_admin(client, institucion, make_user):
    analista = await make_user(Rol.analista)
    admin = await make_user(Rol.admin)
    caso, _ = await _armar(institucion, analista)
    seg = str(uuid.uuid4())
    async with SessionLocal() as session:
        from app.models import Seguimiento

        session.add(Seguimiento(id=uuid.UUID(seg), caso_id=caso.id, origen=Origen.manual))
        await session.commit()
        session.add(
            Auditoria(
                accion="actualizar",
                objeto_tipo="seguimiento",
                objeto_id=seg,
                antes={"contacto_fuente": "Juan 7000000"},
                despues={"contacto_fuente": "Ana 7111111"},
            )
        )
        await session.commit()

    def cambios(body):
        return next(
            i
            for i in body["items"]
            if i["accion"] == "actualizar" and i["objeto_tipo"] == "seguimiento"
        )["cambios"]

    await login(client, analista.email)
    visto = cambios((await client.get(f"/api/casos/{caso.id}/historial")).json())
    assert visto == [
        {"campo": "contacto_fuente", "antes": "Juan 7000000", "despues": "Ana 7111111"}
    ]
    await login(client, admin.email)
    assert cambios((await client.get(f"/api/casos/{caso.id}/historial")).json()) == visto


async def test_deleted_children_and_no_user_rows(client, institucion, make_user):
    from app.models import Demanda

    analista = await make_user(Rol.analista)
    caso, _ = await _armar(institucion, analista)
    async with SessionLocal() as session:
        d = Demanda(caso_id=caso.id, numero=1, texto="d", origen=Origen.manual)
        session.add(d)
        await session.commit()
        hdr = await session.scalar(select(CasoHdr).where(CasoHdr.caso_id == caso.id))
        await session.delete(hdr)
        await session.delete(d)
        await session.commit()
    await login(client, analista.email)
    body = (await client.get(f"/api/casos/{caso.id}/historial?limit=200")).json()
    borrados = {i["objeto_tipo"] for i in body["items"] if i["accion"] == "eliminar"}
    assert borrados == {"caso_hdr", "demanda"}
    assert not any(i["objeto_tipo"] == "usuario" for i in body["items"])
    assert "password_hash" not in str(body)
