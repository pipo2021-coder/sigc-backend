"""Conflict mark (case list + file) and the detail the new alert types need for their texts."""

from sqlalchemy import select

from app.core.db import SessionLocal
from app.models import Alerta, Aviso
from app.models.alerta import NivelAlerta, TipoAlerta
from app.models.base import Rol
from tests.conftest import login
from tests.test_escalamiento import T0, H, _escenario, _run


async def _en_vice(institucion):
    caso, _, dire, vice, _ = await _escenario(institucion)
    await _run(T0)
    return caso, dire, vice


async def test_lista_y_ficha_marcan_el_conflicto_con_el_cargo(client, institucion, make_user):
    caso, _, vice = await _en_vice(institucion)
    analista = await make_user(Rol.analista)
    await login(client, analista.email)
    ficha = (await client.get(f"/api/casos/{caso.id}")).json()
    assert ficha["conflicto"] is None  # the dirección was told: no conflict yet
    await _run(T0 + 24 * H)  # climbs to the viceministerio
    ficha = (await client.get(f"/api/casos/{caso.id}")).json()
    assert ficha["conflicto"] == {"cargo": "Vice"}
    lista = (await client.get("/api/casos?limit=200")).json()["items"]
    fila = next(c for c in lista if c["id"] == str(caso.id))
    assert fila["conflicto"] == {"cargo": "Vice"}


async def test_alertas_traen_cargo_y_caso_de_cada_tipo(client, institucion, make_user, monkeypatch):
    from app.core.config import settings

    monkeypatch.setattr(settings, "smtp_host", "smtp.test")  # the system raises no sin_whatsapp
    caso, dire, vice = await _en_vice(institucion)
    analista = await make_user(Rol.analista)
    await _run(T0 + 24 * H)
    async with SessionLocal() as s:
        aviso = await s.scalar(select(Aviso).where(Aviso.cargo_id == vice.id))
        mio = [{"usuario_id": str(analista.id), "email": analista.email, "nombre": "A"}]
        for a in await s.scalars(select(Alerta).where(Alerta.objeto_id == caso.id)):
            a.destinatarios = mio  # the conflict alert is addressed to the analyst
        s.add_all(
            [
                Alerta(tipo=TipoAlerta.escalamiento, nivel=NivelAlerta.info, objeto_tipo="aviso",
                       objeto_id=aviso.id, destinatarios=mio),
                Alerta(tipo=TipoAlerta.sin_whatsapp, nivel=NivelAlerta.info, objeto_tipo="cargo",
                       objeto_id=dire.id, destinatarios=mio),
            ]
        )  # fmt: skip
        await s.commit()
    await login(client, analista.email)
    items = (await client.get("/api/alertas")).json()["items"]
    por_tipo = {a["tipo"]: a for a in items}
    assert por_tipo["alerta_conflicto"]["caso"]["codigo"] == caso.codigo
    assert por_tipo["alerta_conflicto"]["cargo"] == "Vice"
    assert por_tipo["escalamiento"]["caso"]["codigo"] == caso.codigo
    assert por_tipo["escalamiento"]["cargo"] == "Vice"
    assert por_tipo["sin_whatsapp"]["cargo"] == "Dir" and por_tipo["sin_whatsapp"]["caso"] is None
