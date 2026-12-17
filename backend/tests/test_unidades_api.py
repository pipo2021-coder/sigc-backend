import uuid

from sqlalchemy import func, select

from app.api.unidades import get_codice_reader
from app.core.config import settings
from app.core.db import SessionLocal
from app.main import app
from app.models import Auditoria, Entidad, Invitacion, Usuario
from app.models.base import Alcance, Origen, Rol
from app.services.invitaciones import crear_invitacion
from tests.conftest import SmtpFalso, login


async def _unidad(institucion, **extra) -> Entidad:
    async with SessionLocal() as session:
        e = Entidad(
            nombre=f"Unidad {uuid.uuid4().hex[:6]}",
            nivel=Alcance.nacional,
            origen=Origen.manual,
            padre_id=institucion.id,
            **extra,
        )
        session.add(e)
        await session.commit()
        return e


async def _admin(client, make_user):
    admin = await make_user(Rol.admin)
    await login(client, admin.email)
    return admin


async def _contar(email: str) -> int:
    async with SessionLocal() as session:
        return await session.scalar(
            select(func.count()).select_from(Usuario).where(func.lower(Usuario.email) == email)
        )


async def test_only_admin(client, make_user):
    analista = await make_user(Rol.analista)
    await login(client, analista.email)
    assert (await client.get("/api/unidades")).status_code == 403


async def test_list_units_with_liaisons(client, make_user, institucion):
    await _admin(client, make_user)
    u = await _unidad(institucion, competencias="Agua")
    await make_user(Rol.entidad, entidad_id=u.id)
    items = (await client.get("/api/unidades")).json()
    item = next(i for i in items if i["id"] == str(u.id))
    assert item["competencias"] == "Agua" and len(item["enlaces"]) == 1
    assert str(institucion.id) in {i["id"] for i in items}


async def test_create_liaison_sends_invitation(client, make_user, institucion, monkeypatch):
    monkeypatch.setattr(settings, "smtp_host", "smtp.sigc.test")
    monkeypatch.setattr("app.services.enlaces.smtplib.SMTP", SmtpFalso)
    SmtpFalso.enviados = []
    admin = await _admin(client, make_user)
    u = await _unidad(institucion)
    r = await client.post(
        "/api/enlaces", json={"entidad_id": str(u.id), "email": "Nuevo@Mre.Local", "nombre": "N"}
    )
    assert r.status_code == 201
    assert len(SmtpFalso.enviados) == 1
    async with SessionLocal() as session:
        nuevo = await session.get(Usuario, uuid.UUID(r.json()["id"]))
    assert nuevo.rol == Rol.entidad and nuevo.entidad_id == u.id
    assert nuevo.email == "nuevo@mre.local" and nuevo.institucion_id == admin.institucion_id
    assert nuevo.password_hash is None


async def test_duplicate_email_conflict(client, make_user, institucion):
    await _admin(client, make_user)
    u = await _unidad(institucion)
    body = {"entidad_id": str(u.id), "email": "dup@mre.local", "nombre": "A"}
    assert (await client.post("/api/enlaces", json=body)).status_code == 201
    r = await client.post("/api/enlaces", json={**body, "email": "DUP@mre.local"})
    assert r.status_code == 409 and r.json()["detail"] == "Ese correo no está disponible."
    assert await _contar("dup@mre.local") == 1


async def test_unit_from_other_institution_404(client, make_user):
    await _admin(client, make_user)
    async with SessionLocal() as session:
        otra = Entidad(nombre="Otra", nivel=Alcance.nacional, origen=Origen.manual)
        session.add(otra)
        await session.commit()
    r = await client.post(
        "/api/enlaces", json={"entidad_id": str(otra.id), "email": "x@mre.local", "nombre": "X"}
    )
    assert r.status_code == 404
    assert str(otra.id) not in {i["id"] for i in (await client.get("/api/unidades")).json()}


async def test_officials_lookup_uses_reader(client, make_user, institucion):
    await _admin(client, make_user)
    u = await _unidad(institucion, codice_fuente="codice2", codice_oficina_id=77)
    sin = await _unidad(institucion)
    llamadas = []

    def lector(fuente, oficina_id):
        llamadas.append((fuente, oficina_id))
        return [
            {"id": 1, "id_oficina": 77, "nombre": "A", "cargo": "Jefe", "email": "a@x"},
            {"id": 2, "id_oficina": 77, "nombre": "B", "cargo": None, "email": "b@x"},
        ]

    app.dependency_overrides[get_codice_reader] = lambda: lector
    try:
        r = await client.get(f"/api/unidades/{u.id}/funcionarios")
        assert r.status_code == 200 and llamadas == [("codice2", 77)]
        assert r.json()[0] == {"nombre": "A", "cargo": "Jefe", "email": "a@x"}
        assert (await client.get(f"/api/unidades/{sin.id}/funcionarios")).status_code == 404
    finally:
        app.dependency_overrides.pop(get_codice_reader, None)


async def test_edit_competencias_is_audited(client, make_user, institucion):
    await _admin(client, make_user)
    u = await _unidad(institucion, competencias="viejo")
    r = await client.patch(f"/api/unidades/{u.id}", json={"competencias": "nuevo"})
    assert r.status_code == 200
    async with SessionLocal() as session:
        a = await session.scalar(
            select(Auditoria).where(
                Auditoria.objeto_id == str(u.id), Auditoria.accion == "actualizar"
            )
        )
    assert a.antes["competencias"] == "viejo" and a.despues["competencias"] == "nuevo"


async def test_resend_and_deactivate(client, make_user, institucion, monkeypatch):
    monkeypatch.setattr(settings, "smtp_host", "smtp.sigc.test")
    monkeypatch.setattr("app.services.enlaces.smtplib.SMTP", SmtpFalso)
    await _admin(client, make_user)
    u = await _unidad(institucion)
    enlace = await make_user(Rol.entidad, entidad_id=u.id)
    async with SessionLocal() as session:  # resend only makes sense before activation
        (await session.get(Usuario, enlace.id)).password_hash = None
        await session.commit()
    SmtpFalso.enviados = []
    assert (await client.post(f"/api/enlaces/{enlace.id}/invitacion")).status_code == 204
    assert len(SmtpFalso.enviados) == 1
    r = await client.patch(f"/api/enlaces/{enlace.id}", json={"activo": False})
    assert r.status_code == 200
    async with SessionLocal() as session:
        assert (await session.get(Usuario, enlace.id)).activo is False


async def test_cannot_deactivate_self(client, make_user, institucion):
    admin = await _admin(client, make_user)
    r = await client.patch(f"/api/enlaces/{admin.id}", json={"activo": False})
    assert r.status_code == 400


async def test_smtp_failure_keeps_user_and_returns_502(client, make_user, institucion, monkeypatch):
    class SmtpRoto(SmtpFalso):
        def send_message(self, msg):
            raise OSError("caído")

    monkeypatch.setattr(settings, "smtp_host", "smtp.sigc.test")
    monkeypatch.setattr("app.services.enlaces.smtplib.SMTP", SmtpRoto)
    await _admin(client, make_user)
    u = await _unidad(institucion)
    r = await client.post(
        "/api/enlaces", json={"entidad_id": str(u.id), "email": "roto@mre.local", "nombre": "R"}
    )
    assert r.status_code == 502
    assert r.json()["detail"] == "No se pudo enviar el correo de invitación; intente reenviarla."
    assert await _contar("roto@mre.local") == 1


async def test_invitation_hash_never_audited_and_only_non_admins(make_user, institucion):
    entidad = await make_user(Rol.entidad, entidad_id=institucion.id)
    analista = await make_user(Rol.admin)
    async with SessionLocal() as session:
        await crear_invitacion(session, await session.get(Usuario, entidad.id), smtp=SmtpFalso)
        inv = await session.scalar(select(Invitacion).where(Invitacion.usuario_id == entidad.id))
        filas = (
            await session.scalars(select(Auditoria).where(Auditoria.objeto_id == str(inv.id)))
        ).all()
        assert filas and all("token_hash" not in (a.despues or {}) for a in filas)
        import pytest

        with pytest.raises(ValueError):
            await crear_invitacion(session, await session.get(Usuario, analista.id), smtp=SmtpFalso)


RAIZ = "Elija una unidad: el enlace no puede asignarse a toda la institución."


async def test_create_liaison_at_institution_root_rejected(client, make_user, institucion):
    await _admin(client, make_user)
    r = await client.post(
        "/api/enlaces",
        json={"entidad_id": str(institucion.id), "email": "raiz@mre.local", "nombre": "R"},
    )
    assert r.status_code == 400 and r.json()["detail"] == RAIZ
    assert await _contar("raiz@mre.local") == 0


async def test_parked_liaison_needs_unit_before_activation(client, make_user, institucion):
    await _admin(client, make_user)
    u = await _unidad(institucion)
    parked = await make_user(Rol.entidad, entidad_id=institucion.id, activo=False)
    r = await client.patch(f"/api/enlaces/{parked.id}", json={"activo": True})
    assert r.status_code == 400
    assert r.json()["detail"] == "Asigne una unidad antes de activar el enlace."
    r = await client.patch(f"/api/enlaces/{parked.id}", json={"entidad_id": str(institucion.id)})
    assert r.status_code == 400 and r.json()["detail"] == RAIZ
    r = await client.patch(
        f"/api/enlaces/{parked.id}", json={"entidad_id": str(u.id), "activo": True}
    )
    assert r.status_code == 200
    async with SessionLocal() as session:
        fresh = await session.get(Usuario, parked.id)
    assert fresh.entidad_id == u.id and fresh.activo is True


async def test_patch_liaison_unit_outside_subtree_404_and_empty_body_422(
    client, make_user, institucion
):
    await _admin(client, make_user)
    u = await _unidad(institucion)
    enlace = await make_user(Rol.entidad, entidad_id=u.id)
    async with SessionLocal() as session:
        otra = Entidad(nombre="Otra2", nivel=Alcance.nacional, origen=Origen.manual)
        session.add(otra)
        await session.commit()
    r = await client.patch(f"/api/enlaces/{enlace.id}", json={"entidad_id": str(otra.id)})
    assert r.status_code == 404
    assert (await client.patch(f"/api/enlaces/{enlace.id}", json={})).status_code == 422


async def test_void_previous_invitation_is_audited(make_user, institucion):
    entidad = await make_user(Rol.entidad, entidad_id=(await _unidad(institucion)).id)
    async with SessionLocal() as session:
        usuario = await session.get(Usuario, entidad.id)
        await crear_invitacion(session, usuario, smtp=SmtpFalso)
        await crear_invitacion(session, usuario, smtp=SmtpFalso)
        primera = await session.scalar(
            select(Invitacion).where(
                Invitacion.usuario_id == entidad.id, Invitacion.usada_at.is_not(None)
            )
        )
        filas = (
            await session.scalars(
                select(Auditoria).where(
                    Auditoria.objeto_id == str(primera.id), Auditoria.accion == "actualizar"
                )
            )
        ).all()
    assert filas and not any("token_hash" in str(a.antes) + str(a.despues) for a in filas)


async def test_admin_of_other_institution_gets_404(client, make_user, institucion):
    u = await _unidad(institucion)
    enlace = await make_user(Rol.entidad, entidad_id=u.id)
    async with SessionLocal() as session:
        b = Entidad(nombre="Institucion B", nivel=Alcance.nacional, origen=Origen.manual)
        session.add(b)
        await session.commit()
    admin_b = await make_user(Rol.admin, institucion_id=b.id)
    await login(client, admin_b.email)
    assert (
        await client.patch(f"/api/enlaces/{enlace.id}", json={"activo": False})
    ).status_code == 404
    assert (await client.post(f"/api/enlaces/{enlace.id}/invitacion")).status_code == 404
    assert (
        await client.patch(f"/api/unidades/{u.id}", json={"competencias": "x"})
    ).status_code == 404


async def test_officials_lookup_prefers_the_v2_pair(client, make_user, institucion):
    await _admin(client, make_user)
    u = await _unidad(institucion, codice_v2_oficina_id=88)
    llamadas = []

    def lector(fuente, oficina_id):
        llamadas.append((fuente, oficina_id))
        return [{"id": 1, "id_oficina": 88, "nombre": "A", "cargo": "Jefe", "email": "a@x"}]

    app.dependency_overrides[get_codice_reader] = lambda: lector
    try:
        r = await client.get(f"/api/unidades/{u.id}/funcionarios")
        assert r.status_code == 200 and llamadas == [("codice_v2", 88)]
    finally:
        app.dependency_overrides.pop(get_codice_reader, None)
