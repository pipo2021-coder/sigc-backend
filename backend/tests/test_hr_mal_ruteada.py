import uuid
from datetime import date

from sqlalchemy import select

from app.core.config import settings
from app.core.db import SessionLocal
from app.models import Alerta, Cargo, Caso, Demanda
from app.models.alerta import NivelAlerta, TipoAlerta
from app.models.base import Rol
from app.models.cargo import NivelCargo
from app.services import avances_hdr, notificaciones
from app.services.etiquetas_codice import cargar_entidades
from tests.test_avances_hdr import FUENTE, _ent, _escenario, _id, _of, _paso, _segs


async def _sync(caso, nur, pasos):
    async with SessionLocal() as s:
        await avances_hdr.registrar(
            s, FUENTE, nur, [caso.id], [], list(pasos), await cargar_entidades(s), siglas={}
        )
        await avances_hdr.avisar_mal_ruteadas(s)
        await s.commit()


async def _alertas(caso):
    ids = [x.id for x in await _segs(caso.id)]
    async with SessionLocal() as s:
        q = select(Alerta).where(
            Alerta.objeto_id.in_(ids), Alerta.tipo == TipoAlerta.hr_mal_ruteada
        )
        return list(await s.scalars(q))


async def _ent_de(oficina):
    async with SessionLocal() as s:
        todas = (await cargar_entidades(s)).values()
        return next(e for e in todas if e.codice_oficina_id == oficina)


async def test_wrong_unit_notifies_both_units_and_analysts(institucion, make_user):
    caso, nur, of = await _escenario(institucion)
    wrong = await _ent_de(of["avicultura"])
    assigned = await _ent_de(of["senasag"])
    enlace_mal = await make_user(Rol.entidad, entidad_id=wrong.id)
    enlace_ok = await make_user(Rol.entidad, entidad_id=assigned.id)
    analista = await make_user(Rol.analista)
    ajeno = await make_user(Rol.entidad, entidad_id=(await _ent_de(of["vice"])).id)
    pasos = [_paso(_id(), of["despacho"], of["avicultura"])]
    await _sync(caso, nur, pasos)
    [a] = await _alertas(caso)
    assert a.nivel == NivelAlerta.advertencia and a.objeto_tipo == "seguimiento"
    ids = {d["usuario_id"] for d in a.destinatarios}
    assert {str(enlace_mal.id), str(enlace_ok.id), str(analista.id)} <= ids
    assert str(ajeno.id) not in ids
    await _sync(caso, nur, pasos)  # same sync again: still one
    assert len(await _alertas(caso)) == 1


async def test_cargo_email_is_the_fallback_for_a_unit_without_liaison(institucion, make_user):
    caso, nur, of = await _escenario(institucion)
    await make_user(Rol.entidad, entidad_id=(await _ent_de(of["avicultura"])).id)
    async with SessionLocal() as s:
        s.add(
            Cargo(
                nombre="Director Avicultura", nivel=NivelCargo.direccion,
                institucion_id=institucion.id, email="dir@avic.test",
                codice_oficina_id=of["avicultura"], activo=True,
            )
        )  # fmt: skip
        s.add(
            Cargo(
                nombre="Director SENASAG", nivel=NivelCargo.direccion,
                institucion_id=institucion.id,
                email="dir@senasag.test", codice_oficina_id=of["senasag"], activo=True,
            )
        )  # fmt: skip
        await s.commit()
    await _sync(caso, nur, [_paso(_id(), of["despacho"], of["avicultura"])])
    [a] = await _alertas(caso)
    emails = [d["email"] for d in a.destinatarios]
    assert "dir@senasag.test" in emails and "dir@avic.test" not in emails
    assert len(emails) == len(set(emails))


async def test_no_alert_when_it_arrives_at_the_assigned_unit_or_around_it(institucion):
    caso, nur, of = await _escenario(institucion)
    # assigned to Avicultura: Avicultura itself, its parent (Pecuaria) and a unit below are fine
    avic = await _ent_de(of["avicultura"])
    async with SessionLocal() as s:
        d = (await s.scalars(select(Demanda).where(Demanda.caso_id == caso.id))).one()
        d.entidad_responsable_id = avic.id
        await s.commit()
    sub = _of()
    await _ent(avic.id, "Sección bajo Avicultura", sub)
    pasos = [
        _paso(_id(), of["despacho"], of["avicultura"]),
        _paso(_id(), of["despacho"], of["pecuaria"]),
        _paso(_id(), of["despacho"], sub),
    ]
    await _sync(caso, nur, pasos)
    assert await _alertas(caso) == []


async def test_no_alert_before_the_start_date_or_without_it(institucion, monkeypatch):
    caso, nur, of = await _escenario(institucion)
    paso = [_paso(_id(), of["despacho"], of["avicultura"])]
    monkeypatch.setattr(settings, "escalamiento_desde", date(2026, 9, 1))  # step is 10/08
    await _sync(caso, nur, paso)
    assert await _alertas(caso) == []
    caso2, nur2, of2 = await _escenario(institucion)
    monkeypatch.setattr(settings, "escalamiento_desde", None)
    await _sync(caso2, nur2, [_paso(_id(), of2["despacho"], of2["avicultura"])])
    assert await _alertas(caso2) == []


async def test_no_alert_for_closed_case_or_unmapped_destination(institucion):
    caso, nur, of = await _escenario(institucion)
    async with SessionLocal() as s:
        (await s.get(Caso, caso.id)).estado = "cerrado"
        await s.commit()
    await _sync(caso, nur, [_paso(_id(), of["despacho"], of["avicultura"])])
    assert await _alertas(caso) == []
    caso2, nur2, of2 = await _escenario(institucion)
    await _sync(caso2, nur2, [_paso(_id(), of2["despacho"], _id())])
    assert await _alertas(caso2) == []


async def test_email_names_both_units_and_has_no_contacts(institucion, make_user):
    caso, nur, of = await _escenario(institucion)
    wrong = await _ent_de(of["avicultura"])
    await make_user(Rol.entidad, entidad_id=wrong.id)
    await _sync(caso, nur, [_paso(_id(), of["despacho"], of["avicultura"])])
    [a] = await _alertas(caso)
    async with SessionLocal() as s:
        ctx = await notificaciones._contexto(s, a)
        msg = notificaciones._mensaje(a, ctx, a.destinatarios[0])
    cuerpo = msg.get_content()
    assert "Hoja de ruta en otra unidad" in msg["Subject"]
    assert "Unidad de Ganado Menor y Avicultura" in cuerpo and "SENASAG" in cuerpo
    assert nur in cuerpo and "10/08/2026" in cuerpo and "@" not in cuerpo
    assert f"/casos/{caso.id}" in cuerpo


async def test_stale_entry_without_seguimiento_is_skipped(institucion):
    async with SessionLocal() as s:
        s.info["hr_mal_ruteada"] = [
            {
                "caso_id": uuid.uuid4(), "seguimiento_id": uuid.uuid4(),
                "fecha": date(2026, 8, 10), "malas": [], "asignadas": [],
            }
        ]  # fmt: skip
        assert await avances_hdr.avisar_mal_ruteadas(s) == 0


async def test_rollback_clears_pending_entries():
    async with SessionLocal() as s:
        s.info["hr_mal_ruteada"] = [{"x": 1}]
        async with s.begin_nested() as sp:
            await sp.rollback()
        assert "hr_mal_ruteada" not in s.info


async def test_alert_is_not_sent_to_the_group(institucion, make_user, monkeypatch):
    from app.services import reporte_grupo

    caso, nur, of = await _escenario(institucion)
    await make_user(Rol.entidad, entidad_id=(await _ent_de(of["avicultura"])).id)
    await _sync(caso, nur, [_paso(_id(), of["despacho"], of["avicultura"])])
    [a] = await _alertas(caso)
    assert reporte_grupo.texto(a, {}) is None
