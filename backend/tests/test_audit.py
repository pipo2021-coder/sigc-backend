from sqlalchemy import select

from app.core.context import user_id_var
from app.core.db import SessionLocal
from app.models import Auditoria, Entidad
from app.models.base import Alcance, Origen
from tests.conftest import login


async def _rows(objeto_id):
    async with SessionLocal() as session:
        return (
            await session.scalars(
                select(Auditoria)
                .where(Auditoria.objeto_id == str(objeto_id))
                .order_by(Auditoria.fecha, Auditoria.accion)
            )
        ).all()


async def test_create_update_delete_are_audited(make_user):
    actor = await make_user()
    token = user_id_var.set(actor.id)
    try:
        async with SessionLocal() as session:
            entidad = Entidad(
                nombre="Viceministerio A", nivel=Alcance.nacional, origen=Origen.manual
            )
            session.add(entidad)
            await session.commit()
            entidad.nombre = "Viceministerio B"
            await session.commit()
            await session.delete(entidad)
            await session.commit()
    finally:
        user_id_var.reset(token)

    crear, actualizar, eliminar = sorted(
        await _rows(entidad.id), key=lambda r: ["crear", "actualizar", "eliminar"].index(r.accion)
    )
    assert all(
        r.usuario_id == actor.id and r.objeto_tipo == "entidad"
        for r in (crear, actualizar, eliminar)
    )
    assert crear.antes is None and crear.despues["nombre"] == "Viceministerio A"
    assert actualizar.antes["nombre"] == "Viceministerio A"
    assert actualizar.despues["nombre"] == "Viceministerio B"
    assert eliminar.antes["nombre"] == "Viceministerio B" and eliminar.despues is None


async def test_failed_login_is_audited_without_password_hash(client, make_user):
    user = await make_user()
    await login(client, user.email, "incorrecta")
    rows = await _rows(user.id)
    # B6-09: a failure is a `login_fallido` row aimed at the account, not an `actualizar` of it
    fallos = [r for r in rows if r.accion == "login_fallido"]
    assert len(fallos) == 1 and fallos[0].usuario_id is None
    assert not [r for r in rows if r.accion == "actualizar"]
    assert "password" not in str(fallos[0].despues)
