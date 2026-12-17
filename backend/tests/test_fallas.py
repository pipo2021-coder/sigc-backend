import asyncio

from sqlalchemy import delete, func, select

from app.core.db import SessionLocal
from app.models import Alerta, Auditoria
from app.models.alerta import TipoAlerta
from app.models.base import Rol
from app.services.fallas import registrar_exito, registrar_falla


async def _alertas(integracion: str) -> list[Alerta]:
    async with SessionLocal() as s:
        return list(
            await s.scalars(
                select(Alerta).where(
                    Alerta.tipo == TipoAlerta.integracion_caida,
                    Alerta.destinatarios.contains([{"integracion": integracion}]),
                )
            )
        )


async def _limpiar():
    async with SessionLocal() as s:
        await s.execute(delete(Alerta).where(Alerta.tipo == TipoAlerta.integracion_caida))
        await s.commit()


async def test_falla_crea_una_sola_alerta(make_user):
    await _limpiar()
    admin = await make_user(Rol.admin)
    for _ in range(2):
        async with SessionLocal() as s:
            await registrar_falla(s, "escaneos", "sin acceso")
            await s.commit()
    (a,) = await _alertas("escaneos")
    assert a.nivel == "critica" and a.objeto_tipo == "integracion"
    assert str(admin.id) in {d["usuario_id"] for d in a.destinatarios}


async def test_exito_borra_la_alerta_sin_leer(make_user):
    await _limpiar()
    await make_user(Rol.analista)
    async with SessionLocal() as s:
        await registrar_falla(s, "prisma", "caída")
        await s.commit()
    assert await _alertas("prisma")
    async with SessionLocal() as s:
        await registrar_exito(s, "prisma")
        await s.commit()
    assert not await _alertas("prisma")


async def test_detalle_sin_credenciales(make_user):
    await _limpiar()
    await make_user(Rol.admin)
    async with SessionLocal() as s:
        await registrar_falla(s, "prisma", "no conecta a postgres://usr:clave@host:5432/db")
        await s.commit()
    (a,) = await _alertas("prisma")
    detalle = a.destinatarios[0]["detalle"]
    assert "usr:clave" not in detalle and "postgres://host:5432/db" in detalle


async def test_tarea_codice_que_falla_avisa(monkeypatch, make_user):
    import pytest

    from app.integrations.codice import __main__ as m
    from app.integrations.codice.tasks import sincronizar_unidades_codice

    def roto():
        raise OSError("sin red")

    monkeypatch.setattr(m, "entidades_configuradas", roto)
    await _limpiar()
    await make_user(Rol.admin)
    # The task runs its own event loop, so it goes to a thread.
    with pytest.raises(OSError):
        await asyncio.to_thread(sincronizar_unidades_codice)
    assert len(await _alertas("codice")) == 1


async def test_falla_parcial_de_codice_no_parpadea(make_user):
    await _limpiar()
    await make_user(Rol.admin)

    async def paso(exito: bool, tarea: str):
        async with SessionLocal() as s:
            if exito:
                await registrar_exito(s, "codice", tarea)
            else:
                await registrar_falla(s, "codice", "OSError: sin red", tarea)
            await s.commit()

    await paso(False, "unidades")
    (primera,) = await _alertas("codice")
    await paso(True, "documentos")
    await paso(False, "unidades")
    (ahora,) = await _alertas("codice")
    assert ahora.id == primera.id
    await paso(True, "unidades")
    assert not await _alertas("codice")


async def _paso(exito: bool, tarea: str):
    async with SessionLocal() as s:
        if exito:
            await registrar_exito(s, "codice", tarea)
        else:
            await registrar_falla(s, "codice", "OSError: sin red", tarea)
        await s.commit()


async def _marcar_leida():
    async with SessionLocal() as s:
        consulta = select(Alerta).where(Alerta.tipo == TipoAlerta.integracion_caida)
        a = (await s.scalars(consulta)).one()
        a.leida_por = [a.destinatarios[0]["usuario_id"]]
        await s.commit()


async def test_alerta_leida_no_se_recrea_mientras_falla(make_user):
    await _limpiar()
    await make_user(Rol.admin)
    await _paso(False, "unidades")
    (primera,) = await _alertas("codice")
    await _marcar_leida()
    await _paso(False, "unidades")
    await _paso(False, "documentos")
    (ahora,) = await _alertas("codice")
    assert ahora.id == primera.id and ahora.leida_por
    assert ahora.destinatarios[0]["tareas"] == ["documentos", "unidades"]


async def test_exito_poda_tarea_de_alerta_leida(make_user):
    await _limpiar()
    await make_user(Rol.admin)
    await _paso(False, "unidades")
    await _paso(False, "documentos")
    await _marcar_leida()
    await _paso(True, "unidades")
    (a,) = await _alertas("codice")
    assert a.destinatarios[0]["tareas"] == ["documentos"]
    await _paso(True, "documentos")
    assert not await _alertas("codice")


async def test_falla_nueva_deja_fila_de_auditoria(make_user):
    await _limpiar()
    await make_user(Rol.analista)
    async with SessionLocal() as s:
        await registrar_falla(s, "prisma", "sin acceso")
        await s.commit()
    async with SessionLocal() as s:
        n = await s.scalar(
            select(func.count()).where(
                Auditoria.objeto_tipo == "alerta",
                Auditoria.despues["agente"].astext == "fallas",
                Auditoria.despues["integracion"].astext == "prisma",
            )
        )
    assert n >= 1
