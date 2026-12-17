import asyncio
import uuid
from datetime import date, datetime, timedelta

import pytest
from fastapi import HTTPException
from sqlalchemy import func, select

from app.core.dates import LA_PAZ
from app.core.db import SessionLocal
from app.models import (
    Acuerdo,
    Alerta,
    Auditoria,
    Aviso,
    Cargo,
    Caso,
    Compromiso,
    Demanda,
    Entidad,
    Escalamiento,
    Evento,
    Propuesta,
    Respuesta,
    Seguimiento,
    Usuario,
)
from app.models.alerta import TipoAlerta
from app.models.base import Alcance, Origen, Rol
from app.models.caso import TipoOrigen
from app.models.demanda import EstadoCompromiso, EstadoDemanda
from app.models.escalamiento import MotivoEscalamiento
from app.models.propuesta import EstadoPropuesta
from app.services import escalamiento as svc
from app.services.propuestas import RevisionError, revisar, validar_correccion
from tests.conftest import codigo_caso

T0 = datetime(2026, 10, 28, 9, 5, tzinfo=LA_PAZ)
H = timedelta(hours=1)


async def _escenario(inst, plazo=date(2026, 10, 20), competente=True):
    """ministro <- vice (default) <- dirección, one case with one overdue demand."""
    async with SessionLocal() as s:
        mini = Cargo(
            nombre="Ministro",
            nivel="ministro",
            institucion_id=inst.id,
            activo=True,
            whatsapp="+59170000001",
            email="mini@x.bo",
        )
        s.add(mini)
        await s.flush()
        vice = Cargo(
            nombre="Vice",
            nivel="viceministerio",
            institucion_id=inst.id,
            activo=True,
            superior_id=mini.id,
            por_defecto=True,
            whatsapp="+59170000002",
            email="vice@x.bo",
        )
        s.add(vice)
        await s.flush()
        dire = Cargo(
            nombre="Dir",
            nivel="direccion",
            institucion_id=inst.id,
            activo=True,
            superior_id=vice.id,
            whatsapp="+59170000003",
            email="dir@x.bo",
        )
        caso = Caso(
            id=uuid.uuid4(),
            codigo=codigo_caso(),
            tipo_origen=TipoOrigen.acuerdo,
            titulo="Caso escalamiento",
            estado="acuerdo",
            alcance=Alcance.nacional,
            institucion_propietaria_id=inst.id,
            origen=Origen.manual,
        )
        s.add_all([dire, caso])
        await s.flush()
        d = Demanda(
            caso_id=caso.id,
            numero=1,
            texto="Asfaltado",
            plazo=plazo,
            cargo_competente_id=dire.id if competente else None,
            origen=Origen.manual,
        )
        s.add(d)
        await s.commit()
        return caso, d, dire, vice, mini


async def _run(ahora):
    async with SessionLocal() as s:
        return await svc.run(s, ahora)


async def _esc(objeto_id, motivo=None) -> list[Escalamiento]:
    async with SessionLocal() as s:
        q = select(Escalamiento).where(Escalamiento.objeto_id == objeto_id)
        if motivo:
            q = q.where(Escalamiento.motivo == motivo)
        return list(await s.scalars(q))


async def _avisos(cargo_id, prefijo="SIGC - Escalamiento") -> int:
    """E-mail avisos of one kind for a cargo (one per aviso sent, whatsapp mirrors it)."""
    async with SessionLocal() as s:
        return await s.scalar(
            select(func.count()).where(
                Aviso.cargo_id == cargo_id, Aviso.canal == "email", Aviso.asunto.startswith(prefijo)
            )
        )


async def _set(model, id_, **valores):
    async with SessionLocal() as s:
        obj = await s.get(model, id_)
        for k, v in valores.items():
            setattr(obj, k, v)
        await s.commit()


async def test_abre_plazo_vencido_y_avisa_escalon_0(institucion):
    _, d, dire, vice, _ = await _escenario(institucion)
    conteo = await _run(T0)
    (esc,) = await _esc(d.id)
    assert esc.motivo == MotivoEscalamiento.plazo_vencido and esc.objeto_tipo == "demanda"
    assert esc.escalon == 0 and esc.cargo_id == dire.id
    assert esc.ultimo_aviso_at == T0 and esc.avisados == [str(dire.id)]
    assert await _avisos(dire.id) == 1 and await _avisos(vice.id) == 0
    assert conteo["abiertos"] >= 1


async def test_no_abre_si_no_vencio(institucion):
    _, d, *_ = await _escenario(institucion, plazo=date(2026, 10, 28))
    await _run(T0)
    assert await _esc(d.id) == []


async def test_sube_tras_24h(institucion):
    _, d, dire, vice, _ = await _escenario(institucion)
    await _run(T0)
    await _run(T0 + 23 * H)
    (esc,) = await _esc(d.id)
    assert esc.escalon == 0 and esc.cargo_id == dire.id
    await _run(T0 + 24 * H)
    (esc,) = await _esc(d.id)
    assert esc.escalon == 1 and esc.cargo_id == vice.id
    assert esc.avisados == [str(dire.id), str(vice.id)]
    assert esc.ultimo_aviso_at == T0 + 24 * H
    assert await _avisos(vice.id) == 1 and await _avisos(dire.id) == 1


async def test_atendido_no_frena_la_subida(institucion):
    _, d, _, vice, _ = await _escenario(institucion)
    await _run(T0)
    (esc,) = await _esc(d.id)
    await _set(Escalamiento, esc.id, atendido_at=T0)
    await _run(T0 + 24 * H)
    (esc,) = await _esc(d.id)
    assert esc.escalon == 1 and esc.cargo_id == vice.id


async def test_llega_al_tope_y_se_queda_con_el_responsable(institucion):
    _, d, _, vice, mini = await _escenario(institucion)
    for horas in (0, 24, 48):
        await _run(T0 + horas * H)
    (esc,) = await _esc(d.id)
    assert esc.escalon == 1 and esc.cargo_id == vice.id  # not mini
    assert esc.tope_desde == T0 + 48 * H and str(mini.id) in esc.avisados
    assert await _avisos(mini.id) == 1  # the arrival aviso
    await _run(T0 + 72 * H)
    await _run(T0 + 96 * H)
    (esc,) = await _esc(d.id)
    assert esc.escalon == 1 and esc.cargo_id == vice.id and esc.tope_desde == T0 + 48 * H
    assert await _avisos(mini.id) == 1 and esc.ultimo_aviso_at == T0 + 48 * H  # no repeat here


async def test_resuelve_al_responder_y_avisa_cierre(institucion):
    _, d, dire, vice, mini = await _escenario(institucion)
    await _run(T0)
    await _run(T0 + 24 * H)
    async with SessionLocal() as s:
        s.add(
            Respuesta(
                demanda_id=d.id,
                fecha=date(2026, 10, 29),
                origen=Origen.manual,
                evaluacion={"resultado": "satisface"},
            )  # fmt: skip
        )
        await s.commit()
    conteo = await _run(T0 + 25 * H)
    (esc,) = await _esc(d.id)
    assert esc.resuelto_at == T0 + 25 * H
    assert conteo["resueltos"] >= 1
    assert await _avisos(dire.id, "SIGC - Cierre") == 1
    assert await _avisos(vice.id, "SIGC - Cierre") == 1
    assert await _avisos(mini.id, "SIGC - Cierre") == 0
    await _run(T0 + 50 * H)  # responded: never reopens
    assert len(await _esc(d.id)) == 1


async def test_demanda_rechazada_resuelve_sin_aviso(institucion):
    _, d, dire, *_ = await _escenario(institucion)
    await _run(T0)
    await _set(Demanda, d.id, estado=EstadoDemanda.rechazada)
    await _run(T0 + H)
    (esc,) = await _esc(d.id)
    assert esc.resuelto_at == T0 + H
    assert await _avisos(dire.id, "SIGC - Cierre") == 0


async def test_respuesta_incompleta_se_resuelve_con_satisface(institucion):
    caso, d, dire, *_ = await _escenario(institucion, plazo=date(2026, 11, 30))
    async with SessionLocal() as s:
        r = Respuesta(
            demanda_id=d.id,
            fecha=date(2026, 10, 27),
            origen=Origen.manual,
            evaluacion={"resultado": "parcial"},
        )
        s.add(r)
        await s.flush()
        esc = await svc.abrir(
            s,
            caso_id=caso.id,
            objeto_tipo="respuesta",
            objeto_id=r.id,
            motivo=MotivoEscalamiento.respuesta_incompleta,
            ahora=T0,
        )
        await s.commit()
    assert esc.cargo_id == dire.id
    await _run(T0 + H)
    assert (await _esc(r.id))[0].resuelto_at is None
    async with SessionLocal() as s:
        s.add(
            Respuesta(
                demanda_id=d.id,
                fecha=date(2026, 10, 28),
                origen=Origen.manual,
                evaluacion={"resultado": "satisface"},
            )
        )
        await s.commit()
    await _run(T0 + 2 * H)
    assert (await _esc(r.id))[0].resuelto_at == T0 + 2 * H


async def test_compromiso_sin_confirmar_tras_24h(institucion):
    caso, _, _, vice, _ = await _escenario(institucion, plazo=date(2026, 11, 30))
    async with SessionLocal() as s:
        a = Acuerdo(caso_id=caso.id, origen=Origen.manual)
        s.add(a)
        await s.flush()
        vencido = Compromiso(
            acuerdo_id=a.id,
            texto="Perforar pozo",
            fecha_limite=date(2026, 10, 26),
            origen=Origen.manual,
        )
        hoy = Compromiso(
            acuerdo_id=a.id,
            texto="Entregar tubos",
            fecha_limite=date(2026, 10, 27),
            origen=Origen.manual,
        )
        s.add_all([vencido, hoy])
        await s.commit()
    await _run(T0)
    (esc,) = await _esc(vencido.id)
    assert esc.motivo == MotivoEscalamiento.compromiso_sin_confirmar
    assert esc.objeto_tipo == "compromiso" and esc.cargo_id == vice.id
    assert await _esc(hoy.id) == []
    async with SessionLocal() as s:
        assert (await s.get(Compromiso, vencido.id)).estado == EstadoCompromiso.pendiente
    await _set(Compromiso, vencido.id, estado=EstadoCompromiso.cumplido)
    await _run(T0 + H)
    assert (await _esc(vencido.id))[0].resuelto_at == T0 + H


async def _evento(caso_id) -> Evento:
    async with SessionLocal() as s:
        ev = Evento(
            caso_id=caso_id,
            tipo_evento_id="bloqueo",
            estado="activo",
            fuentes=["Periódico Local"],
            origen=Origen.manual,
        )
        s.add(ev)
        await s.commit()
        return ev


async def test_evento_sube_un_escalon(institucion, jids_de_grupos):
    caso, d, _, vice, _ = await _escenario(institucion)
    await _run(T0)
    ev = await _evento(caso.id)
    async with SessionLocal() as s:
        await svc.subir_evento(s, caso.id, ev.id, T0 + H)
        await s.commit()
    (esc,) = await _esc(d.id)
    assert esc.escalon == 1 and esc.cargo_id == vice.id and esc.ultimo_aviso_at == T0 + H
    async with SessionLocal() as s:
        texto = await s.scalar(
            select(Aviso.texto).where(Aviso.cargo_id == vice.id, Aviso.canal == "whatsapp")
        )
    assert texto.split("\n")[1] == "Fuente: Periódico Local"
    assert await _esc(ev.id) == []


async def test_evento_sin_escalamiento_abre(institucion):
    caso, _, _, vice, _ = await _escenario(institucion, plazo=date(2026, 11, 30))
    ev = await _evento(caso.id)
    async with SessionLocal() as s:
        await svc.subir_evento(s, caso.id, ev.id, T0)
        await s.commit()
    (esc,) = await _esc(ev.id)
    assert esc.motivo == MotivoEscalamiento.evento_medios and esc.objeto_tipo == "evento"
    assert esc.escalon == 0 and esc.cargo_id == vice.id  # the institution's default cargo
    assert await _avisos(vice.id) == 1


async def test_atender_avisa_a_los_demas_avisados(institucion, make_user):
    _, d, dire, vice, mini = await _escenario(institucion)
    await _run(T0)
    await _run(T0 + 24 * H)
    (esc,) = await _esc(d.id)
    analista = await make_user()
    async with SessionLocal() as s:
        await svc.atender(s, esc.id, analista, "Se convocó a mesa de diálogo")
        await s.commit()
    (esc,) = await _esc(d.id)
    assert esc.atendido_at is not None and esc.atendido_por == analista.id
    assert esc.resuelto_at is None
    async with SessionLocal() as s:
        seg = await s.scalar(select(Seguimiento).where(Seguimiento.caso_id == esc.caso_id))
        texto = await s.scalar(
            select(Aviso.texto).where(
                Aviso.cargo_id == dire.id, Aviso.asunto.startswith("SIGC - Atendido")
            )
        )
    assert seg.situacion == "Se convocó a mesa de diálogo" and seg.fuente_tipo == "unidad"
    assert texto.startswith("Se registró una acción sobre el caso: Pliego")
    assert await _avisos(dire.id, "SIGC - Atendido") == 1
    assert await _avisos(vice.id, "SIGC - Atendido") == 0
    await _run(T0 + 72 * H)  # attending does not stop the climb to the top
    (esc,) = await _esc(d.id)
    assert esc.escalon == 1 and esc.tope_desde == T0 + 72 * H and await _avisos(mini.id) == 1


async def test_atender_otra_institucion_404(institucion, make_user):
    _, d, *_ = await _escenario(institucion)
    await _run(T0)
    (esc,) = await _esc(d.id)
    async with SessionLocal() as s:
        otra = Entidad(
            nombre=f"Otra {uuid.uuid4().hex[:6]}", nivel=Alcance.nacional, origen=Origen.manual
        )
        s.add(otra)
        await s.commit()
    ajeno = await make_user(institucion_id=otra.id)
    async with SessionLocal() as s:
        with pytest.raises(HTTPException) as e:
            await svc.atender(s, esc.id, ajeno, "Algo")
    assert e.value.status_code == 404


async def test_dos_corridas_no_duplican(institucion):
    _, d, dire, vice, _ = await _escenario(institucion)
    await asyncio.gather(_run(T0), _run(T0))
    (esc,) = await _esc(d.id)
    assert await _avisos(dire.id) == 1
    await asyncio.gather(_run(T0 + 24 * H), _run(T0 + 24 * H))
    (esc,) = await _esc(d.id)
    assert esc.escalon == 1 and esc.cargo_id == vice.id
    assert esc.avisados == [str(dire.id), str(vice.id)]
    assert await _avisos(vice.id) == 1


async def test_auditoria(institucion):
    _, d, *_ = await _escenario(institucion)
    await _run(T0)
    await _run(T0 + 24 * H)
    async with SessionLocal() as s:
        s.add(
            Respuesta(
                demanda_id=d.id,
                fecha=date(2026, 10, 29),
                origen=Origen.manual,
                evaluacion={"resultado": "satisface"},
            )  # fmt: skip
        )
        await s.commit()
    await _run(T0 + 25 * H)
    (esc,) = await _esc(d.id)
    async with SessionLocal() as s:
        filas = list(
            await s.scalars(
                select(Auditoria)
                .where(Auditoria.objeto_tipo == "escalamiento", Auditoria.objeto_id == str(esc.id))
                .order_by(Auditoria.fecha, Auditoria.id)
            )
        )
    acciones = [f.accion for f in filas]
    assert acciones.count("crear") == 1
    despues = [f.despues for f in filas if f.accion == "actualizar"]
    assert any(x["escalon"] == 1 for x in despues)  # climb
    assert any(x["resuelto_at"] for x in despues)  # resolve


async def _otra_institucion() -> Entidad:
    async with SessionLocal() as s:
        e = Entidad(
            nombre=f"Inst {uuid.uuid4().hex[:6]}", nivel=Alcance.nacional, origen=Origen.manual
        )
        s.add(e)
        await s.commit()
        return e


async def test_compromiso_limite_es_fin_del_dia_mas_24h(institucion):
    caso, *_ = await _escenario(institucion, plazo=date(2026, 11, 30))
    async with SessionLocal() as s:
        a = Acuerdo(caso_id=caso.id, origen=Origen.manual)
        s.add(a)
        await s.flush()
        k = Compromiso(
            acuerdo_id=a.id, texto="Pozo", fecha_limite=date(2026, 10, 20), origen=Origen.manual
        )
        s.add(k)
        await s.commit()
    await _run(datetime(2026, 10, 21, 23, 59, tzinfo=LA_PAZ))
    assert await _esc(k.id) == []
    await _run(datetime(2026, 10, 22, 0, 5, tzinfo=LA_PAZ))
    assert len(await _esc(k.id)) == 1


async def test_un_objeto_que_falla_no_frena_la_corrida(institucion, monkeypatch):
    _, viejo, *_ = await _escenario(institucion)
    await _run(T0)
    malo, _, *_ = await _escenario(await _otra_institucion())
    _, bueno, *_ = await _escenario(await _otra_institucion())
    original = svc.avisos.componer_aviso

    async def falla(session, esc, *a, **kw):
        if esc.caso_id == malo.id:
            raise RuntimeError("aviso roto")
        return await original(session, esc, *a, **kw)

    monkeypatch.setattr(svc.avisos, "componer_aviso", falla)
    conteo = await _run(T0 + 24 * H)
    assert conteo["errores"] >= 1
    assert len(await _esc(bueno.id)) == 1
    assert (await _esc(viejo.id))[0].escalon == 1
    async with SessionLocal() as s:
        malas = await s.scalar(select(func.count()).where(Escalamiento.caso_id == malo.id))
    assert malas == 0  # rolled back, retried next hour


async def test_evento_en_el_tope_avisa_al_responsable_y_a_gabinete(
    institucion, jids_de_grupos, monkeypatch
):
    from app.core.config import settings

    monkeypatch.setattr(settings, "smtp_host", "smtp.test")  # Vice's e-mail is in service
    caso, d, _, vice, mini = await _escenario(institucion)
    for horas in (0, 24, 48):
        await _run(T0 + horas * H)
    ev = await _evento(caso.id)
    async with SessionLocal() as s:
        await svc.subir_evento(s, caso.id, ev.id, T0 + 50 * H)
        await svc.subir_evento(s, caso.id, uuid.uuid4(), T0 + 50 * H)  # missing event: no-op
        await s.commit()
    (esc,) = await _esc(d.id)
    assert esc.escalon == 1 and esc.cargo_id == vice.id and esc.tope_desde == T0 + 48 * H
    assert esc.ultimo_aviso_at == T0 + 48 * H
    assert await _avisos(vice.id) == 2 and await _avisos(mini.id) == 2  # one each for the event
    async with SessionLocal() as s:
        textos = list(
            await s.scalars(
                select(Aviso.texto).where(Aviso.cargo_id == mini.id, Aviso.canal == "whatsapp")
            )
        )
    assert any(t.split("\n")[1] == "Fuente: Periódico Local" for t in textos)
    async with SessionLocal() as s:
        de_vice = list(await s.scalars(select(Aviso.texto).where(Aviso.cargo_id == vice.id)))
    assert de_vice and not any("Le llega porque Ministro" in t for t in de_vice)
    # Gabinete's arrival aviso names the cargo that did not act, even on a short ladder
    assert any("Le llega porque Vice no actuó" in t for t in textos)


async def test_evento_en_inicio_por_defecto_en_el_tope_avisa_al_cargo(institucion):
    caso, d, _, vice, mini = await _escenario(institucion, competente=False)
    await _set(Cargo, vice.id, por_defecto=False)
    await _set(Cargo, mini.id, por_defecto=True)
    await _run(T0)
    ev = await _evento(caso.id)
    async with SessionLocal() as s:
        await svc.subir_evento(s, caso.id, ev.id, T0 + H)
        await s.commit()
    assert await _avisos(mini.id) == 2


async def test_evento_que_llega_al_tope_avisa_al_responsable_y_una_vez_a_gabinete(
    institucion, jids_de_grupos
):
    caso, d, _, vice, mini = await _escenario(institucion)
    await _run(T0)
    await _run(T0 + 24 * H)
    ev = await _evento(caso.id)
    async with SessionLocal() as s:
        await svc.subir_evento(s, caso.id, ev.id, T0 + 48 * H)
        await s.commit()
    (esc,) = await _esc(d.id)
    assert esc.escalon == 1 and esc.cargo_id == vice.id and esc.tope_desde == T0 + 48 * H
    assert await _avisos(vice.id) == 2 and await _avisos(mini.id) == 1  # climb + event / arrival
    async with SessionLocal() as s:
        textos = list(
            await s.scalars(
                select(Aviso.texto).where(Aviso.cargo_id == vice.id, Aviso.canal == "whatsapp")
            )
        )
    assert any(t.split("\n")[1] == "Fuente: Periódico Local" for t in textos)


async def test_evento_sube_la_escalacion_que_esta_en_el_tope(institucion):
    caso, d, dire, vice, mini = await _escenario(institucion)
    d2 = await _otra_demanda(caso.id, cargo_id=dire.id)
    await _run(T0)
    await _run(T0 + 24 * H)
    # d2 is older and sits one rung below the top, d reaches the top.
    (e2,) = await _esc(d2.id)
    await _set(Escalamiento, e2.id, iniciado_at=T0 - H, ultimo_aviso_at=T0 + 40 * H)
    await _run(T0 + 48 * H)
    ev = await _evento(caso.id)
    async with SessionLocal() as s:
        await svc.subir_evento(s, caso.id, ev.id, T0 + 50 * H)
        await s.commit()
    (e1,), (e2,) = await _esc(d.id), await _esc(d2.id)
    assert e1.tope_desde == T0 + 48 * H and await _avisos(mini.id) == 2  # arrival + event
    assert e2.tope_desde is None and e2.escalon == 1 and e2.ultimo_aviso_at == T0 + 40 * H


async def test_ahora_se_trunca_al_minuto(institucion):
    _, d, *_ = await _escenario(institucion)
    await _run(T0 + timedelta(seconds=37, microseconds=123))
    (esc,) = await _esc(d.id)
    assert esc.ultimo_aviso_at == T0 and esc.iniciado_at == T0


async def _al_ministro(inst):
    caso, *_ = await _escenario(inst)
    for horas in (0, 24, 48):
        await _run(T0 + horas * H)
    return caso


async def _propuestas(caso_id) -> list[Propuesta]:
    async with SessionLocal() as s:
        return list(
            await s.scalars(
                select(Propuesta).where(
                    Propuesta.objeto_tipo == "escalado_caso", Propuesta.objeto_id == caso_id
                )
            )
        )


async def _esc_caso(caso_id) -> list[Escalamiento]:
    async with SessionLocal() as s:
        return list(await s.scalars(select(Escalamiento).where(Escalamiento.caso_id == caso_id)))


async def _pendiente(propuesta_id):
    """Undo the system's application: these tests exercise the analyst's own review."""
    await _set(
        Propuesta, propuesta_id, estado=EstadoPropuesta.pendiente, aprobada_por_sistema=False
    )


async def test_ministro_crea_alerta_conflicto_una_vez(institucion, make_user):
    analista = await make_user()
    caso = await _al_ministro(institucion)
    await _run(T0 + 72 * H)
    async with SessionLocal() as s:
        alertas = list(
            await s.scalars(
                select(Alerta).where(
                    Alerta.objeto_id == caso.id, Alerta.tipo == TipoAlerta.alerta_conflicto
                )
            )
        )
    assert len(alertas) == 1 and alertas[0].nivel == "critica"
    assert all(e.tope_desde is not None for e in await _esc_caso(caso.id))
    assert str(analista.id) in {d["usuario_id"] for d in alertas[0].destinatarios}
    assert len(await _propuestas(caso.id)) == 1


async def test_escala_el_caso_solo_y_el_analista_corrige(institucion):
    """Álvaro (01/11): the rung climb is deterministic, so the pass to `escalado` applies by
    itself, like every type in automatic mode; the analyst reverts it if it is wrong."""
    caso = await _al_ministro(institucion)
    (p,) = await _propuestas(caso.id)
    assert p.agente == "escalamiento" and p.estado == EstadoPropuesta.aprobada
    assert p.aprobada_por_sistema and p.contenido["estado"] == "escalado" and p.confianza == 1.0
    async with SessionLocal() as s:
        assert (await s.get(Caso, caso.id)).estado == "escalado"


@pytest.mark.parametrize("origen", ["acuerdo", "derivado", "en_atencion", "respondido"])
async def test_aprobar_escalado_cambia_estado(institucion, make_user, origen):
    analista = await make_user()
    caso = await _al_ministro(institucion)
    await _set(Caso, caso.id, estado=origen)
    (p,) = await _propuestas(caso.id)
    await _pendiente(p.id)
    async with SessionLocal() as s:
        await revisar(s, p.id, analista, EstadoPropuesta.aprobada)
    async with SessionLocal() as s:
        assert (await s.get(Caso, caso.id)).estado == "escalado"
        audit = await s.scalar(
            select(func.count()).where(
                Auditoria.objeto_tipo == "caso",
                Auditoria.objeto_id == str(caso.id),
                Auditoria.accion == "actualizar",
            )
        )
    assert audit >= 1


async def test_escalado_desde_estado_invalido_409(institucion, make_user):
    analista = await make_user()
    caso = await _al_ministro(institucion)
    await _set(Caso, caso.id, estado="cerrado")
    (p,) = await _propuestas(caso.id)
    await _pendiente(p.id)
    async with SessionLocal() as s:
        with pytest.raises(RevisionError) as e:
            await revisar(s, p.id, analista, EstadoPropuesta.aprobada)
    assert e.value.status_code == 409
    assert e.value.detail == "El caso está cerrado."  # B2-08, before the state transition
    assert (await _propuestas(caso.id))[0].estado == EstadoPropuesta.pendiente


def test_escalado_no_admite_correcciones():
    with pytest.raises(RevisionError) as e:
        validar_correccion("escalado_caso", {"estado": "otro"})
    assert e.value.status_code == 422


async def test_otra_institucion_no_ve_ni_aprueba_escalado(institucion, make_user):
    from app.api.propuestas import filtro_bandeja

    propio = await make_user()
    otra = await _otra_institucion()
    ajeno = await make_user(institucion_id=otra.id)
    caso = await _al_ministro(institucion)
    (p,) = await _propuestas(caso.id)
    await _pendiente(p.id)
    async with SessionLocal() as s:
        with pytest.raises(RevisionError) as e:
            await revisar(s, p.id, ajeno, EstadoPropuesta.aprobada)
        assert e.value.status_code == 404 and e.value.detail == "Propuesta no encontrada."
        for user, esperado in ((ajeno, 0), (propio, 1)):
            filtro = await filtro_bandeja(s, user)
            n = await s.scalar(
                select(func.count()).select_from(Propuesta).where(*filtro, Propuesta.id == p.id)
            )
            assert n == esperado


async def test_ministro_como_primer_escalon_tambien_alerta(institucion):
    caso, d, _, _, mini = await _escenario(institucion)
    await _set(Demanda, d.id, cargo_competente_id=mini.id)
    await _run(T0)
    async with SessionLocal() as s:
        alerta = await s.scalar(select(Alerta).where(Alerta.objeto_id == caso.id))
    assert alerta is not None and alerta.tipo == TipoAlerta.alerta_conflicto
    assert len(await _propuestas(caso.id)) == 1


async def test_despacho_por_defecto_deriva_antes_de_alertar(institucion):
    """Álvaro 2026-10-29: the Despacho is the default start so it routes the item; that alone is
    no conflict. The conflict is 24 h at the Despacho with nobody acting."""
    caso, d, _, vice, mini = await _escenario(institucion, competente=False)
    await _set(Cargo, vice.id, por_defecto=False)
    await _set(Cargo, mini.id, por_defecto=True)
    await _run(T0)
    (esc,) = await _esc(d.id)
    assert esc.cargo_id == mini.id and await _avisos(mini.id) == 1
    assert await _alerta_conflicto(caso.id) == 0 and await _propuestas(caso.id) == []
    await _run(T0 + 23 * H)
    assert await _alerta_conflicto(caso.id) == 0
    await _run(T0 + 24 * H)
    assert await _alerta_conflicto(caso.id) == 1 and len(await _propuestas(caso.id)) == 1
    for horas in (25, 26, 48):  # no repeated proposals at the top
        await _run(T0 + horas * H)
    assert len(await _propuestas(caso.id)) == 1 and await _avisos(mini.id) == 1


async def test_inicio_en_el_tope_no_marca_tope_desde(institucion):
    caso, d, _, vice, mini = await _escenario(institucion, competente=False)
    await _set(Cargo, vice.id, por_defecto=False)
    await _set(Cargo, mini.id, por_defecto=True)
    for horas in (0, 24, 48):
        await _run(T0 + horas * H)
    (esc,) = await _esc(d.id)
    assert esc.cargo_id == mini.id and esc.escalon == 0 and esc.tope_desde is None


async def test_sube_a_los_7_dias_habiles(institucion, monkeypatch):
    """Álvaro 2026-10-29: a rung waits a working week; weekends and holidays do not count."""
    from app.core.config import settings

    monkeypatch.setattr(settings, "escalamiento_dias_habiles", 7)
    monkeypatch.setattr(settings, "feriados", "2026-11-02")  # Monday, Todos Santos
    caso, d, dire, vice, _ = await _escenario(institucion)
    await _run(T0)  # Wednesday 28/10 09:05
    (esc,) = await _esc(d.id)
    assert esc.cargo_id == dire.id
    # 7 working days: 29, 30, 3, 4, 5, 6, 9 -> Monday 9/11 09:05 (Nov 2 is a holiday).
    await _run(datetime(2026, 11, 9, 9, 4, tzinfo=LA_PAZ))
    assert (await _esc(d.id))[0].escalon == 0
    await _run(datetime(2026, 11, 9, 9, 5, tzinfo=LA_PAZ))
    (esc,) = await _esc(d.id)
    assert esc.escalon == 1 and esc.cargo_id == vice.id


async def test_conflicto_al_llegar_al_viceministerio(institucion):
    caso, d, *_ = await _escenario(institucion)
    await _run(T0)
    assert await _alerta_conflicto(caso.id) == 0  # the dirección was told: no conflict yet
    await _run(T0 + 24 * H)  # climbs to the viceministerio
    assert await _alerta_conflicto(caso.id) == 1 and len(await _propuestas(caso.id)) == 1


async def test_gabinete_es_el_tope_y_el_ministro_no_recibe(institucion):
    caso, d, dire, vice, mini = await _escenario(institucion)
    async with SessionLocal() as s:
        jg = Cargo(nombre="Jefe(a) de Gabinete", nivel="gabinete", institucion_id=institucion.id,
                   activo=True, email="jg@x.bo", superior_id=mini.id)  # fmt: skip
        s.add(jg)
        await s.flush()
        (await s.get(Cargo, vice.id)).superior_id = jg.id
        await s.commit()
    for horas in (0, 24, 48, 72, 96):
        await _run(T0 + horas * H)
    (esc,) = await _esc(d.id)
    assert esc.cargo_id == vice.id and esc.escalon == 1 and esc.tope_desde == T0 + 48 * H
    assert str(jg.id) in esc.avisados and await _avisos(jg.id) == 1
    assert await _avisos(mini.id) == 0


async def test_no_propone_escalado_si_ya_esta_escalado(institucion):
    caso, *_ = await _escenario(institucion)
    await _set(Caso, caso.id, estado="escalado")
    for horas in (0, 24, 48):
        await _run(T0 + horas * H)
    assert await _propuestas(caso.id) == []


async def _compromiso_con_entidad(institucion, caso, make_user, fecha_limite):
    async with SessionLocal() as s:
        ent = Entidad(
            nombre=f"Gobernación {uuid.uuid4().hex[:6]}",
            nivel=Alcance.nacional,
            origen=Origen.manual,
        )
        s.add(ent)
        a = Acuerdo(caso_id=caso.id, origen=Origen.manual)
        s.add(a)
        await s.flush()
        k = Compromiso(
            acuerdo_id=a.id,
            texto="Entregar tubos",
            fecha_limite=fecha_limite,
            entidad_responsable_id=ent.id,
            origen=Origen.manual,
        )
        s.add(k)
        await s.commit()
    user = await make_user(Rol.entidad, entidad_id=ent.id, whatsapp="+59171111111")
    return k, user


async def _avisos_usuario(usuario_id) -> list[Aviso]:
    async with SessionLocal() as s:
        return list(await s.scalars(select(Aviso).where(Aviso.usuario_id == usuario_id)))


async def test_pide_confirmacion_el_dia_limite_una_vez(institucion, make_user):
    caso, *_ = await _escenario(institucion, plazo=date(2026, 11, 30))
    k, user = await _compromiso_con_entidad(institucion, caso, make_user, date(2026, 10, 28))
    await _run(T0)
    await _run(T0 + H)
    avisos = await _avisos_usuario(user.id)
    assert {a.canal for a in avisos} == {"email"} and len(avisos) == 1
    assert all(a.escalamiento_id is None and a.caso_id == caso.id for a in avisos)
    assert "Entregar tubos" in avisos[0].texto and f"/compromisos/{k.id}" in avisos[0].texto
    async with SessionLocal() as s:
        assert (await s.get(Compromiso, k.id)).confirmacion_pedida_at == T0
    # 24 h after the request, still unconfirmed: it opens (anchored on the request).
    await _run(T0 + 23 * H)
    assert await _esc(k.id) == []
    await _run(T0 + 24 * H)
    (esc,) = await _esc(k.id)
    assert esc.motivo == MotivoEscalamiento.compromiso_sin_confirmar


async def test_cumplir_resuelve_sin_confirmar(institucion, make_user):
    caso, *_ = await _escenario(institucion, plazo=date(2026, 11, 30))
    k, _ = await _compromiso_con_entidad(institucion, caso, make_user, date(2026, 10, 28))
    await _run(T0)
    await _run(T0 + 24 * H)
    assert len(await _esc(k.id)) == 1
    await _set(Compromiso, k.id, estado=EstadoCompromiso.cumplido)
    await _run(T0 + 25 * H)
    assert (await _esc(k.id))[0].resuelto_at == T0 + 25 * H


async def test_sin_usuarios_de_entidad_usa_la_regla_de_la_fecha(institucion):
    caso, *_ = await _escenario(institucion, plazo=date(2026, 11, 30))
    async with SessionLocal() as s:
        a = Acuerdo(caso_id=caso.id, origen=Origen.manual)
        s.add(a)
        await s.flush()
        k = Compromiso(
            acuerdo_id=a.id, texto="Pozo", fecha_limite=date(2026, 10, 28), origen=Origen.manual
        )
        s.add(k)
        await s.commit()
    await _run(T0)
    async with SessionLocal() as s:
        assert (await s.get(Compromiso, k.id)).confirmacion_pedida_at is None
    assert await _esc(k.id) == []
    await _run(datetime(2026, 10, 30, 0, 5, tzinfo=LA_PAZ))
    assert len(await _esc(k.id)) == 1


async def _registrar(caso_id, tipo):
    from app.schemas.seguimiento import EventoIn
    from app.services.seguimiento import registrar_evento

    async with SessionLocal() as s:
        user = await s.scalar(select(Usuario).limit(1))
        caso = await s.get(Caso, caso_id)
        ev = await registrar_evento(s, user, caso, EventoIn(tipo_evento=tipo, estado="activo"))
        await s.commit()
        return ev


async def test_evento_bloqueo_escala(institucion, make_user):
    await make_user()
    caso, *_ = await _escenario(institucion, plazo=date(2026, 11, 30))
    ev = await _registrar(caso.id, "bloqueo")
    (esc,) = await _esc(ev.id)
    assert esc.motivo == MotivoEscalamiento.evento_medios


async def test_evento_otro_no_escala(institucion, make_user):
    await make_user()
    caso, *_ = await _escenario(institucion, plazo=date(2026, 11, 30))
    ev = await _registrar(caso.id, "otro")
    assert await _esc(ev.id) == []


async def test_fallo_del_escalamiento_no_rompe_el_evento(institucion, make_user, monkeypatch):
    await make_user()
    caso, *_ = await _escenario(institucion, plazo=date(2026, 11, 30))

    async def falla(*a, **kw):
        raise RuntimeError("roto")

    monkeypatch.setattr(svc, "subir_evento", falla)
    ev = await _registrar(caso.id, "bloqueo")
    async with SessionLocal() as s:
        assert await s.get(Evento, ev.id) is not None


async def _alerta_conflicto(caso_id) -> int:
    async with SessionLocal() as s:
        return await s.scalar(
            select(func.count()).where(
                Alerta.objeto_id == caso_id, Alerta.tipo == TipoAlerta.alerta_conflicto
            )
        )


async def _otra_demanda(caso_id, numero=2, plazo=date(2026, 10, 20), cargo_id=None) -> Demanda:
    async with SessionLocal() as s:
        d = Demanda(
            caso_id=caso_id,
            numero=numero,
            texto=f"Demanda {numero}",
            plazo=plazo,
            cargo_competente_id=cargo_id,
            origen=Origen.manual,
        )
        s.add(d)
        await s.commit()
        return d


async def test_resolver_evento_cierra_y_avisa(institucion, make_user):
    caso, _, _, vice, _ = await _escenario(institucion, plazo=date(2026, 11, 30))
    ev = await _evento(caso.id)
    async with SessionLocal() as s:
        await svc.subir_evento(s, caso.id, ev.id, T0)
        await s.commit()
    (esc,) = await _esc(ev.id)
    analista = await make_user()
    async with SessionLocal() as s:
        await svc.resolver_evento(s, esc.id, analista)
        await s.commit()
    (esc,) = await _esc(ev.id)
    assert esc.resuelto_at is not None
    assert await _avisos(vice.id, "SIGC - Cierre") == 1
    async with SessionLocal() as s:
        with pytest.raises(HTTPException) as e:
            await svc.resolver_evento(s, esc.id, analista)
    assert e.value.status_code == 409


async def test_resolver_evento_rechaza_otros_motivos(institucion, make_user):
    _, d, *_ = await _escenario(institucion)
    await _run(T0)
    (esc,) = await _esc(d.id)
    async with SessionLocal() as s:
        with pytest.raises(HTTPException) as e:
            await svc.resolver_evento(s, esc.id, await make_user())
    assert e.value.status_code == 422
    ajeno = await make_user(institucion_id=(await _otra_institucion()).id)
    async with SessionLocal() as s:
        with pytest.raises(HTTPException) as e:
            await svc.resolver_evento(s, esc.id, ajeno)
    assert e.value.status_code == 404


async def test_plazo_movido_resuelve_y_no_sube(institucion):
    _, d, dire, vice, _ = await _escenario(institucion)
    await _run(T0)
    await _set(Demanda, d.id, plazo_interno=date(2026, 10, 30))
    await _run(T0 + H)
    (esc,) = await _esc(d.id)
    assert esc.resuelto_at == T0 + H and esc.escalon == 0
    assert await _avisos(dire.id, "SIGC - Cierre") == 1
    await _run(T0 + 24 * H)
    assert len(await _esc(d.id)) == 1 and await _avisos(vice.id) == 0


async def _compromiso(caso_id, fecha_limite, estado=EstadoCompromiso.pendiente) -> Compromiso:
    async with SessionLocal() as s:
        a = Acuerdo(caso_id=caso_id, origen=Origen.manual)
        s.add(a)
        await s.flush()
        k = Compromiso(
            acuerdo_id=a.id,
            texto="Perforar pozo",
            fecha_limite=fecha_limite,
            estado=estado,
            origen=Origen.manual,
        )
        s.add(k)
        await s.commit()
        return k


async def test_compromiso_con_nueva_fecha_resuelve_y_no_reabre(institucion):
    caso, _, _, vice, _ = await _escenario(institucion, plazo=date(2026, 11, 30))
    k = await _compromiso(caso.id, date(2026, 10, 26))
    await _run(T0)
    assert len(await _esc(k.id)) == 1
    await _set(Compromiso, k.id, fecha_limite=date(2026, 11, 5))
    await _run(T0 + H)
    (esc,) = await _esc(k.id)
    assert esc.resuelto_at == T0 + H
    assert await _avisos(vice.id, "SIGC - Cierre") == 1
    await _run(T0 + 2 * H)
    assert len(await _esc(k.id)) == 1


async def test_compromiso_incumplido_no_escala(institucion, make_user):
    caso, *_ = await _escenario(institucion, plazo=date(2026, 11, 30))
    k = await _compromiso(caso.id, date(2026, 10, 26), EstadoCompromiso.incumplido)
    hoy_k, user = await _compromiso_con_entidad(institucion, caso, make_user, date(2026, 10, 28))
    await _set(Compromiso, hoy_k.id, estado=EstadoCompromiso.incumplido)
    await _run(T0)
    assert await _esc(k.id) == []
    assert await _avisos_usuario(user.id) == []


async def test_compromiso_que_pasa_a_incumplido_resuelve_con_aviso(institucion):
    caso, _, _, vice, _ = await _escenario(institucion, plazo=date(2026, 11, 30))
    k = await _compromiso(caso.id, date(2026, 10, 26))
    await _run(T0)
    await _set(Compromiso, k.id, estado=EstadoCompromiso.incumplido)
    await _run(T0 + H)
    (esc,) = await _esc(k.id)
    assert esc.resuelto_at == T0 + H
    assert await _avisos(vice.id, "SIGC - Cierre") == 1


async def test_atender_marca_los_del_mismo_cargo(institucion, make_user):
    caso, d, dire, vice, mini = await _escenario(institucion)
    d2 = await _otra_demanda(caso.id, cargo_id=dire.id)
    await _run(T0)
    await _run(T0 + 24 * H)
    (e1,), (e2,) = await _esc(d.id), await _esc(d2.id)
    assert e1.cargo_id == e2.cargo_id == vice.id
    analista = await make_user()
    async with SessionLocal() as s:
        await svc.atender(s, e1.id, analista, "Se convocó a mesa de diálogo")
        await s.commit()
    (e1,), (e2,) = await _esc(d.id), await _esc(d2.id)
    assert e1.atendido_at is not None and e2.atendido_at is not None
    assert e2.atendido_por == analista.id
    async with SessionLocal() as s:
        segs = await s.scalar(select(func.count()).where(Seguimiento.caso_id == caso.id))
    assert segs == 1
    assert await _avisos(dire.id, "SIGC - Atendido") == 1
    await _run(T0 + 72 * H)  # attended or not, both keep climbing to the top
    (e1,), (e2,) = await _esc(d.id), await _esc(d2.id)
    assert e1.tope_desde == e2.tope_desde == T0 + 72 * H
    assert e1.cargo_id == e2.cargo_id == vice.id and await _avisos(mini.id) == 2


async def test_alerta_conflicto_se_limpia_y_vuelve(institucion):
    caso, d, dire, _, mini = await _escenario(institucion)
    d2 = await _otra_demanda(caso.id, cargo_id=dire.id)
    for horas in (0, 24, 48):
        await _run(T0 + horas * H)
    assert await _alerta_conflicto(caso.id) == 1
    async with SessionLocal() as s:
        s.add(
            Respuesta(
                demanda_id=d.id,
                fecha=date(2026, 10, 30),
                origen=Origen.manual,
                evaluacion={"resultado": "satisface"},
            )  # fmt: skip
        )
        await s.commit()
    await _run(T0 + 49 * H)
    assert await _alerta_conflicto(caso.id) == 1  # d2 still reached the ministro
    async with SessionLocal() as s:
        s.add(
            Respuesta(
                demanda_id=d2.id,
                fecha=date(2026, 10, 30),
                origen=Origen.manual,
                evaluacion={"resultado": "satisface"},
            )  # fmt: skip
        )
        await s.commit()
    await _run(T0 + 50 * H)
    assert await _alerta_conflicto(caso.id) == 0
    await _otra_demanda(caso.id, numero=3, cargo_id=mini.id)
    await _run(T0 + 51 * H)
    assert await _alerta_conflicto(caso.id) == 1


async def test_sin_fecha_de_inicio_no_abre_pero_sube(institucion, monkeypatch, caplog):
    from app.core.config import settings

    _, viejo, *_ = await _escenario(institucion)
    await _run(T0)
    _, nuevo, *_ = await _escenario(await _otra_institucion())
    monkeypatch.setattr(settings, "escalamiento_desde", None)
    await _run(T0 + 24 * H)
    assert await _esc(nuevo.id) == []
    assert (await _esc(viejo.id))[0].escalon == 1
    assert any("ESCALAMIENTO_DESDE" in r.getMessage() for r in caplog.records)


async def test_abrir_sin_fecha_de_inicio_no_abre(institucion, monkeypatch):
    """Events and evaluated responses call abrir() directly: they must stay off too."""
    from app.core.config import settings
    from app.services.escalamiento import abrir

    caso, d, *_ = await _escenario(institucion)
    monkeypatch.setattr(settings, "escalamiento_desde", None)
    async with SessionLocal() as s:
        esc = await abrir(
            s, caso_id=caso.id, objeto_tipo="demanda", objeto_id=d.id,
            motivo=MotivoEscalamiento.respuesta_incompleta, ahora=T0,
        )  # fmt: skip
        await s.commit()
    assert esc is None and await _esc(d.id) == []


async def test_plazo_anterior_al_inicio_no_abre(institucion, monkeypatch):
    from app.core.config import settings

    monkeypatch.setattr(settings, "escalamiento_desde", date(2026, 10, 21))
    caso, viejo, dire, *_ = await _escenario(institucion)  # plazo 20/10
    nuevo = await _otra_demanda(caso.id, plazo=date(2026, 10, 25), cargo_id=dire.id)
    k_viejo = await _compromiso(caso.id, date(2026, 10, 15))
    k_nuevo = await _compromiso(caso.id, date(2026, 10, 22))
    await _run(T0)
    assert await _esc(viejo.id) == [] and await _esc(k_viejo.id) == []
    assert len(await _esc(nuevo.id)) == 1 and len(await _esc(k_nuevo.id)) == 1


@pytest.mark.parametrize("estado", ["cerrado", "vigilancia"])
async def test_caso_cerrado_o_en_vigilancia_no_abre(institucion, make_user, estado):
    caso, d, *_ = await _escenario(institucion)
    k = await _compromiso(caso.id, date(2026, 10, 26))
    hoy_k, user = await _compromiso_con_entidad(institucion, caso, make_user, date(2026, 10, 28))
    await _set(Caso, caso.id, estado=estado)
    await _run(T0)
    assert await _esc(d.id) == [] and await _esc(k.id) == []
    assert await _avisos_usuario(user.id) == []


async def test_escalamiento_de_caso_cerrado_no_sube(institucion):
    caso, d, dire, *_ = await _escenario(institucion)
    await _run(T0)
    await _set(Caso, caso.id, estado="cerrado")
    await _run(T0 + 48 * H)
    (esc,) = await _esc(d.id)
    assert esc.escalon == 0 and esc.cargo_id == dire.id
    async with SessionLocal() as s:  # the direct entry point refuses too
        await svc.subir(s, await s.get(Escalamiento, esc.id), T0 + 72 * H, "x")
        await s.commit()
    assert (await _esc(d.id))[0].escalon == 0


async def test_conflicto_no_propone_escalado_desde_conflicto(institucion):
    caso, *_ = await _escenario(institucion)
    await _run(T0)
    await _set(Caso, caso.id, estado="conflicto")
    await _run(T0 + 24 * H)  # reaches the viceministerio
    assert await _alerta_conflicto(caso.id) == 1
    assert await _propuestas(caso.id) == []


async def test_propuesta_de_escalado_nombra_el_cargo_alcanzado(institucion):
    caso = await _al_ministro(institucion)
    (p,) = await _propuestas(caso.id)
    assert p.justificacion.startswith("El escalamiento llegó al nivel de conflicto (Vice) (")
    assert "ministro" not in p.justificacion


async def test_aprobar_escalado_sin_escalamientos_abiertos_409(institucion, make_user):
    analista = await make_user()
    caso = await _al_ministro(institucion)
    async with SessionLocal() as s:
        await s.execute(
            Escalamiento.__table__.update()
            .where(Escalamiento.caso_id == caso.id)
            .values(resuelto_at=T0)
        )
        await s.commit()
    (p,) = await _propuestas(caso.id)
    await _pendiente(p.id)
    await _set(Caso, caso.id, estado="acuerdo")  # the system had already escalated it
    async with SessionLocal() as s:
        with pytest.raises(RevisionError) as e:
            await revisar(s, p.id, analista, EstadoPropuesta.aprobada)
    assert e.value.status_code == 409
    assert e.value.detail == ("El caso ya no tiene escalamientos abiertos; rechace la propuesta.")


async def _punto_de_entidad(inst, make_user, con_enlace=True):
    """An overdue demand of an entity under tuición whose tutor is the default vice."""
    caso, d, dire, vice, mini = await _escenario(inst, competente=False)
    async with SessionLocal() as s:
        ent = Entidad(
            nombre=f"SENASAG {uuid.uuid4().hex[:6]}",
            nivel=Alcance.nacional,
            origen=Origen.manual,
            bajo_tuicion=True,
            cargo_tutor_id=vice.id,
        )
        s.add(ent)
        await s.flush()
        (await s.get(Demanda, d.id)).entidad_responsable_id = ent.id
        await s.commit()
    enlace = None
    if con_enlace:
        enlace = await make_user(Rol.entidad, entidad_id=ent.id, whatsapp="+59172222222")
    return caso, d, ent, enlace, vice


async def test_entidad_bajo_tuicion_avisa_primero_a_su_enlace(institucion, make_user):
    caso, d, ent, enlace, vice = await _punto_de_entidad(institucion, make_user)
    await _run(T0)
    (esc,) = await _esc(d.id)
    assert esc.entidad_id == ent.id and esc.cargo_id is None
    assert esc.escalon == 0 and esc.avisados == []
    avisos = await _avisos_usuario(enlace.id)
    assert {a.canal for a in avisos} == {"email"}
    assert all(a.escalamiento_id == esc.id for a in avisos)
    assert await _avisos(vice.id) == 0
    assert await _alerta_conflicto(caso.id) == 0


async def test_entidad_sin_respuesta_sube_al_vice_tutor(institucion, make_user):
    caso, d, ent, _, vice = await _punto_de_entidad(institucion, make_user)
    await _run(T0)
    await _run(T0 + 24 * H)
    (esc,) = await _esc(d.id)
    assert esc.escalon == 1 and esc.cargo_id == vice.id and esc.avisados == [str(vice.id)]
    assert await _avisos(vice.id) == 1
    async with SessionLocal() as s:
        texto = await s.scalar(
            select(Aviso.texto).where(Aviso.cargo_id == vice.id, Aviso.canal == "email")
        )
    assert f"Le llega porque {ent.nombre} no respondió" in texto
    assert await _alerta_conflicto(caso.id) == 1


async def test_entidad_sin_enlace_arranca_en_el_vice_tutor(institucion, make_user):
    _, d, _, _, vice = await _punto_de_entidad(institucion, make_user, con_enlace=False)
    await _run(T0)
    (esc,) = await _esc(d.id)
    assert esc.entidad_id is None and esc.cargo_id == vice.id and esc.avisados == [str(vice.id)]


async def test_punto_de_gabinete_abre_en_gabinete_sin_conflicto(institucion):
    """Álvaro 2026-11-03: a Minister-dialogue point is owned by the Jefatura de Gabinete; its
    escalation opens there (no superior) and, like the default start, is no conflict yet."""
    caso, d, _, vice, mini = await _escenario(institucion, competente=False)
    await _set(Cargo, vice.id, por_defecto=False)
    async with SessionLocal() as s:
        jg = Cargo(nombre="Jefatura de Gabinete", nivel="gabinete", institucion_id=institucion.id,
                   activo=True, email="jg2@x.bo", por_defecto=True)  # fmt: skip
        s.add(jg)
        await s.flush()
        (await s.get(Demanda, d.id)).cargo_competente_id = jg.id
        await s.commit()
    await _run(T0)
    (esc,) = await _esc(d.id)
    assert esc.cargo_id == jg.id and esc.escalon == 0 and esc.tope_desde is None
    assert await _avisos(jg.id) == 1
    assert await _alerta_conflicto(caso.id) == 0 and await _propuestas(caso.id) == []
