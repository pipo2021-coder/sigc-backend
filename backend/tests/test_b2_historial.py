"""B2-44: the case history includes its events and contacts (contacts: `ver_contactos` only)."""

from app.core.context import user_id_var
from app.core.db import SessionLocal
from app.core.permissions import PERMISOS
from app.models import Contacto, Evento
from app.models.base import Origen, Rol
from tests.conftest import login
from tests.test_historial import _caso


async def test_historial_includes_event_and_contact_rows(client, institucion, make_user):
    analista = await make_user(Rol.analista)
    async with SessionLocal() as session:
        caso = _caso(institucion)
        session.add(caso)
        await session.commit()
        token = user_id_var.set(analista.id)
        try:
            ev = Evento(
                caso_id=caso.id, tipo_evento_id="bloqueo", estado="activo", ruta="Ruta 4",
                institucion_id=institucion.id, origen=Origen.manual,
            )  # fmt: skip
            contacto = Contacto(
                caso_id=caso.id, nombre="Dirigente", telefonos=["70000000"], origen=Origen.manual
            )
            session.add_all([ev, contacto])
            await session.commit()
            ev.ruta = "Ruta 7"
            contacto.cargo = "Secretario general"
            await session.commit()
        finally:
            user_id_var.reset(token)
    await login(client, analista.email)
    body = (await client.get(f"/api/casos/{caso.id}/historial?limit=200")).json()
    filas = {(i["objeto_tipo"], i["accion"]) for i in body["items"]}
    assert {("evento", "crear"), ("evento", "actualizar")} <= filas
    assert {("contacto", "crear"), ("contacto", "actualizar")} <= filas
    edit = next(
        i for i in body["items"] if i["objeto_tipo"] == "evento" and i["accion"] == "actualizar"
    )
    assert edit["cambios"] == [{"campo": "ruta", "antes": "Ruta 4", "despues": "Ruta 7"}]
    assert edit["usuario"] == analista.nombre


def test_only_contact_viewers_read_the_history():
    # Rule 3: event free texts and contact rows go unsanitized because every `validar` role
    # (the history's gate) also has `ver_contactos`. If this breaks, sanitize them first.
    assert PERMISOS["validar"] <= PERMISOS["ver_contactos"]


async def test_b2_38_ficha_and_hoy_follow_two_rules_for_the_holders_phone(
    client, institucion, make_user
):
    """B2-38, decision pending (Álvaro): one cargo, two rules. The ficha shows cell and extension
    only to `registrar` (admin, analista); Hoy (and the 07:00 report built from it) also to the
    autoridad. Pinned as is, so a change of either rule is deliberate."""
    from app.models import Cargo
    from tests.test_escalamiento import _escenario
    from tests.test_urgencias import _ids, _lista

    caso, d, dire, *_ = await _escenario(institucion)
    async with SessionLocal() as s:
        x = await s.get(Cargo, dire.id)
        x.titular_nombre, x.celular, x.interno = "Ing. Ana Quispe", "71234567", "123"
        await s.commit()
    autoridad = await make_user(Rol.autoridad)
    await login(client, autoridad.email)
    (punto,) = (await client.get(f"/api/casos/{caso.id}")).json()["demandas"]
    assert punto["encargados"][0] == {"nombre": "Ing. Ana Quispe", "cargo": "Dir"}
    (item,) = [i for i in (await _lista(autoridad, _ids(caso)))["items"] if i["quien_lo_tiene"]]
    assert (item["quien_lo_tiene"]["celular"], item["quien_lo_tiene"]["interno"]) == (
        "71234567",
        "123",
    )
