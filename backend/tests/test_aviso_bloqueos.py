import re
import uuid
from datetime import date, datetime

import pytest
from sqlalchemy import select, update

from app.core.config import settings
from app.core.dates import LA_PAZ
from app.core.db import SessionLocal
from app.models import Alerta, Caso, Demanda, Entidad, Evento
from app.models.alerta import TipoAlerta
from app.models.base import Alcance, Calidad, Origen, Rol
from app.models.caso import TipoOrigen
from app.models.grupo_whatsapp import GrupoWhatsapp
from app.services import aviso_bloqueos
from tests.conftest import codigo_caso, login

INICIO = datetime(2026, 10, 30, 12, 0, tzinfo=LA_PAZ)  # Friday
VIERNES = date(2026, 10, 30)


def _a(dia: int, h: int, m: int = 10) -> datetime:
    return datetime(2026, 11, dia, h, m, tzinfo=LA_PAZ)


class FakeWhatsApp:
    def __init__(self):
        self.enviados: list[str] = []

    async def enviar(self, numero, texto):
        self.enviados.append(texto)


@pytest.fixture(autouse=True)
async def _sin_bloqueos_ajenos():
    """The daily run reads every live blockade in the shared test DB: lift the ones other test
    modules left, so each test sees only its own (the group message caps at 10)."""
    async with SessionLocal() as s:
        await s.execute(
            update(Evento)
            .where(Evento.tipo_evento_id == "bloqueo", Evento.estado != "levantado")
            .values(estado="levantado")
        )
        await s.commit()


@pytest.fixture(autouse=True)
async def grupo(grupos_limpios, monkeypatch, institucion):
    """The autoridades group has a JID and the test's institution is the only one with
    authorities."""
    async with SessionLocal() as s:
        await s.execute(
            update(GrupoWhatsapp)
            .where(GrupoWhatsapp.clave == "autoridades")
            .values(jid="grupo@g.us")
        )
        await s.commit()

    async def una(_session):
        return [institucion.id]

    monkeypatch.setattr("app.services.reporte_urgente._instituciones_con_autoridad", una)


async def _bloqueo(institucion, estado="activo", caso_id=None, inicio=INICIO) -> Evento:
    async with SessionLocal() as s:
        e = Evento(
            tipo_evento_id="bloqueo", estado=estado, institucion_id=institucion.id,
            caso_id=caso_id, inicio=inicio, ruta="4", origen=Origen.manual,
            calidad=Calidad.original,
        )  # fmt: skip
        s.add(e)
        await s.commit()
        return e


async def _alertas(e, tipo=None) -> list[Alerta]:
    async with SessionLocal() as s:
        q = select(Alerta).where(Alerta.objeto_id == e.id)
        if tipo:
            q = q.where(Alerta.tipo == tipo)
        return list(await s.scalars(q))


def _ids(a: Alerta) -> set[str]:
    return {d["usuario_id"] for d in a.destinatarios if d.get("usuario_id")}


async def _cambio(e, ahora):
    async with SessionLocal() as s:
        e = await s.get(Evento, e.id)
        await aviso_bloqueos.avisar_cambio(s, e, ahora)
        await s.commit()


async def _diario(ahora, wa):
    async with SessionLocal() as s:
        n = await aviso_bloqueos.avisar_diario(s, ahora, wa)
        await s.commit()
        return n


async def _levantar(e, fin):
    async with SessionLocal() as s:
        e = await s.get(Evento, e.id)
        e.estado, e.fin = "levantado", fin
        await s.commit()


async def test_announced_notifies_analysts_once(institucion, make_user):
    analista = await make_user(Rol.analista)
    ajeno = await make_user(Rol.analista, institucion_id=(await _otra()).id)
    e = await _bloqueo(institucion, "anunciado")
    await _cambio(e, _a(2, 14))
    await _cambio(e, _a(2, 15))  # never repeats
    [a] = await _alertas(e)
    assert a.tipo == TipoAlerta.bloqueo_anunciado and a.objeto_tipo == "evento"
    assert _ids(a) == {str(analista.id)} and str(ajeno.id) not in _ids(a)
    assert a.enviada_at is None


async def _otra() -> Entidad:
    async with SessionLocal() as s:
        o = Entidad(
            nombre=f"Otra {uuid.uuid4().hex[:6]}", nivel=Alcance.nacional, origen=Origen.manual
        )
        s.add(o)
        await s.commit()
        return o


async def test_hours_gate_then_one_alert_and_one_group_message(institucion, make_user):
    analista = await make_user(Rol.analista)
    e1 = await _bloqueo(institucion, "activo")
    e2 = await _bloqueo(institucion, "intermitente")
    e3 = await _bloqueo(institucion, "anunciado")  # not daily
    wa = FakeWhatsApp()
    assert await _diario(_a(3, 8, 0), wa) == 0  # before 09:00
    assert wa.enviados == [] and await _alertas(e1) == []
    assert await _diario(_a(3, 9), wa) >= 2
    [msg] = wa.enviados
    assert str(e1.id) in msg and str(e2.id) in msg and str(e3.id) not in msg
    [a1], [a2] = await _alertas(e1), await _alertas(e2)
    assert a1.tipo == TipoAlerta.bloqueo_diario and _ids(a1) == {str(analista.id)}
    assert a2.tipo == TipoAlerta.bloqueo_diario
    assert await _alertas(e3) == []
    assert len(wa.enviados) == 1  # one combined message
    assert "Bloqueo activo · día 5" in msg and "Bloqueo intermitente · día 5" in msg
    # Review focus 3: the same day sends nothing more
    assert await _diario(_a(3, 10), wa) == 0
    assert len(wa.enviados) == 1
    async with SessionLocal() as s:
        assert (await s.get(Evento, e1.id)).ultimo_aviso_diario == date(2026, 11, 3)


async def test_registered_in_the_afternoon_goes_next_day_again_refreshing_the_alert(
    institucion, make_user
):
    analista = await make_user(Rol.analista)
    e = await _bloqueo(institucion, "activo", inicio=datetime(2026, 11, 10, 14, 0, tzinfo=LA_PAZ))
    wa = FakeWhatsApp()
    await _diario(_a(10, 14, 10), wa)
    await _diario(_a(10, 15, 10), wa)
    [a] = await _alertas(e)  # exactly one notice, one group line, for that blockade
    assert sum(t.count(str(e.id)) for t in wa.enviados) == 1
    assert "día 1" in "".join(wa.enviados)
    async with SessionLocal() as s:  # the e-mail went out and the user read it
        al = await s.get(Alerta, a.id)
        al.enviada_at, al.leida_por = _a(10, 15), [str(analista.id)]
        await s.commit()
    nuevo = await make_user(Rol.analista)
    await _diario(_a(11, 9), wa)
    [b] = await _alertas(e)
    assert b.id == a.id  # same row, refreshed
    assert b.enviada_at is None and b.leida_por == []
    assert str(nuevo.id) in _ids(b)
    assert any("día 2" in t for t in wa.enviados)


async def test_saturday_sends(institucion, make_user):
    await make_user(Rol.analista)
    e = await _bloqueo(institucion)
    wa = FakeWhatsApp()
    assert _a(7, 9).weekday() == 5
    assert await _diario(_a(7, 9), wa) >= 1
    assert len(await _alertas(e)) == 1 and len(wa.enviados) == 1


async def test_lifted_notifies_once_and_leaves_the_daily_run(institucion, make_user):
    await make_user(Rol.analista)
    e = await _bloqueo(institucion)
    wa = FakeWhatsApp()
    await _diario(_a(2, 9), wa)
    await _levantar(e, _a(3, 7))
    await _cambio(e, _a(3, 7))
    await _cambio(e, _a(3, 8))
    [lev] = await _alertas(e, TipoAlerta.bloqueo_levantado)
    assert lev.objeto_tipo == "evento"
    async with SessionLocal() as s:
        txt = await aviso_bloqueos.texto(s, await s.get(Evento, e.id), lev.tipo, date(2026, 11, 3))
    assert txt.startswith("Bloqueo levantado tras 5 días")
    wa2 = FakeWhatsApp()
    await _diario(_a(4, 9), wa2)
    assert not any(str(e.id) in t for t in wa2.enviados)
    async with SessionLocal() as s:  # the marker stays on the last day it was alerted
        assert (await s.get(Evento, e.id)).ultimo_aviso_diario == date(2026, 11, 2)


async def test_with_case_includes_unit_liaisons_and_text_has_no_contacts(institucion, make_user):
    analista = await make_user(Rol.analista)
    async with SessionLocal() as s:
        unidad = Entidad(
            nombre=f"Unidad {uuid.uuid4().hex[:6]}", nivel=Alcance.nacional, origen=Origen.manual
        )
        s.add(unidad)
        await s.flush()
        c = Caso(
            id=uuid.uuid4(), codigo=codigo_caso(), tipo_origen=TipoOrigen.conflicto,
            titulo="Asfaltado, llamar al 71234567 o a juan@x.bo, CI 8567890", estado="en_atencion",
            alcance=Alcance.nacional, institucion_propietaria_id=institucion.id,
            origen=Origen.simat, calidad=Calidad.original,
        )  # fmt: skip
        s.add(c)
        await s.flush()
        s.add_all(
            [
                Demanda(caso_id=c.id, numero=1, texto="A", origen=Origen.manual,
                        entidad_responsable_id=unidad.id, plazo=date(2026, 10, 1)),
                Demanda(caso_id=c.id, numero=2, texto="B", origen=Origen.manual,
                        entidad_responsable_id=unidad.id, plazo=date(2026, 10, 2)),
            ]
        )  # fmt: skip
        await s.commit()
    enlace = await make_user(Rol.entidad, entidad_id=unidad.id)
    e = await _bloqueo(institucion, caso_id=c.id)
    wa = FakeWhatsApp()
    await _diario(_a(3, 9), wa)
    [a] = await _alertas(e)
    assert _ids(a) == {str(analista.id), str(enlace.id)}
    async with SessionLocal() as s:
        txt = await aviso_bloqueos.texto(s, await s.get(Evento, e.id), a.tipo, date(2026, 11, 3))
    lineas = txt.split("\n")
    assert lineas[0] == "Bloqueo activo · día 5"
    assert lineas[1].startswith("Ruta 4")
    assert lineas[2] == "Fuente: registrado por el ministerio"  # B3-39
    assert lineas[3].startswith(f"Caso: {c.codigo} Asfaltado") and "2 puntos vencidos" in lineas[3]
    assert "71234567" not in txt and "juan@x.bo" not in txt and "8567890" not in txt
    assert lineas[-1].startswith("Ver en el mapa: ") and str(e.id) in lineas[-1]


async def test_merged_and_other_types_are_never_alerted(institucion, make_user):
    await make_user(Rol.analista)
    e = await _bloqueo(institucion)
    async with SessionLocal() as s:
        x = await s.get(Evento, e.id)
        x.fusionado_en_id = (await _bloqueo(institucion, "levantado")).id
        otro = Evento(
            tipo_evento_id="paro", estado="activo", institucion_id=institucion.id,
            inicio=INICIO, origen=Origen.manual,
        )  # fmt: skip
        s.add(otro)
        await s.commit()
    await _diario(_a(3, 9), FakeWhatsApp())
    await _cambio(e, _a(3, 9))
    assert await _alertas(e) == [] and await _alertas(otro) == []


async def test_api_hooks_create_and_lift(client, institucion, make_user):
    await login(client, (await make_user(Rol.analista)).email)
    r = await client.post(
        "/api/bloqueos", json={"estado": "anunciado", "inicio": "2026-10-30T12:00:00Z"}
    )
    assert r.status_code == 201, r.text
    bid = r.json()["id"]
    e = Evento(id=uuid.UUID(bid))
    assert len(await _alertas(e, TipoAlerta.bloqueo_anunciado)) == 1
    assert (
        await client.patch(f"/api/bloqueos/{bid}", json={"estado": "levantado"})
    ).status_code == 200
    await client.patch(f"/api/bloqueos/{bid}", json={"estado": "levantado"})
    assert len(await _alertas(e, TipoAlerta.bloqueo_levantado)) == 1


async def test_group_message_goes_after_the_commit(institucion, make_user, monkeypatch):
    await make_user(Rol.analista)
    e = await _bloqueo(institucion)
    vistos = []

    class Revisa(FakeWhatsApp):
        async def enviar(self, numero, texto):
            async with SessionLocal() as s2:  # a NEW session: only committed data shows
                vistos.append((await s2.get(Evento, e.id)).ultimo_aviso_diario)
                vistos.append(len(await _alertas(e)))
            await super().enviar(numero, texto)

    wa = Revisa()
    async with SessionLocal() as s:
        await aviso_bloqueos.avisar_diario(s, _a(3, 9), wa)  # no commit by the caller
    assert vistos == [date(2026, 11, 3), 1]


async def test_failed_send_is_lost_not_retried(institucion, make_user):
    from app.integrations.whatsapp import WhatsAppError

    await make_user(Rol.analista)
    e = await _bloqueo(institucion)

    class Cae(FakeWhatsApp):
        async def enviar(self, numero, texto):
            raise WhatsAppError("down")

    assert await _diario(_a(3, 9), Cae()) >= 1
    async with SessionLocal() as s:
        assert (await s.get(Evento, e.id)).ultimo_aviso_diario == date(2026, 11, 3)
    wa = FakeWhatsApp()
    assert await _diario(_a(3, 10), wa) == 0 and wa.enviados == []


async def test_one_failing_blockade_does_not_stop_the_others(institucion, make_user, monkeypatch):
    await make_user(Rol.analista)
    malo, bueno = await _bloqueo(institucion), await _bloqueo(institucion)
    real = aviso_bloqueos.texto

    async def texto(session, e, tipo, hoy):
        if e.id == malo.id:
            raise RuntimeError("boom")
        return await real(session, e, tipo, hoy)

    monkeypatch.setattr(aviso_bloqueos, "texto", texto)
    wa = FakeWhatsApp()
    await _diario(_a(3, 9), wa)
    assert await _alertas(malo) == [] and len(await _alertas(bueno)) == 1
    async with SessionLocal() as s:
        assert (await s.get(Evento, malo.id)).ultimo_aviso_diario is None  # retried next hour
    assert str(bueno.id) in wa.enviados[0] and str(malo.id) not in wa.enviados[0]


async def test_group_message_is_capped_at_ten_most_days_first(institucion, make_user):
    await make_user(Rol.analista)
    viejo = await _bloqueo(institucion, inicio=datetime(2026, 1, 1, 12, 0, tzinfo=LA_PAZ))
    for _ in range(11):
        await _bloqueo(institucion)
    wa = FakeWhatsApp()
    await _diario(_a(20, 9), wa)
    [msg] = wa.enviados
    assert msg.count("Ver en el mapa") == 10 and str(viejo.id) in msg
    resto = re.search(r"y (\d+) bloqueos? más", msg)
    assert resto and int(resto[1]) >= 2


async def test_pending_notice_of_a_merged_blockade_is_closed_without_mailing(
    institucion, make_user, monkeypatch
):
    from app.services.notificaciones import enviar_pendientes
    from tests.conftest import SmtpFalso

    await make_user(Rol.analista)
    e = await _bloqueo(institucion, "anunciado")
    await _cambio(e, _a(2, 14))
    async with SessionLocal() as s:
        x = await s.get(Evento, e.id)
        x.fusionado_en_id = (await _bloqueo(institucion)).id
        await s.commit()
    monkeypatch.setattr(settings, "smtp_host", "smtp.sigc.test")
    SmtpFalso.enviados = []
    async with SessionLocal() as s:
        await enviar_pendientes(s, smtp=SmtpFalso)
    # a daily report left pending by another test file is multipart: read its plain part
    assert not any(str(e.id) in m.get_body(("plain",)).get_content() for m in SmtpFalso.enviados)
    [a] = await _alertas(e, TipoAlerta.bloqueo_anunciado)
    assert a.enviada_at is not None


async def test_failing_blockade_log_uses_captured_id(institucion, make_user, monkeypatch, caplog):
    await make_user(Rol.analista)
    e = await _bloqueo(institucion)

    async def boom(*a, **k):
        raise RuntimeError("x")

    monkeypatch.setattr(aviso_bloqueos, "_alertar", boom)
    async with SessionLocal() as s:
        await aviso_bloqueos.avisar_diario(s, _a(3, 9), FakeWhatsApp())
    assert any(str(e.id) in r.getMessage() for r in caplog.records)


# ---- block 3 review (B3-36, B3-39) ---------------------------------------------------------


async def _preguntar(ahora):
    async with SessionLocal() as s:
        return await aviso_bloqueos.preguntar_sin_novedad(s, ahora)


async def test_b3_36_asks_whoever_can_answer_and_never_lifts(institucion, make_user):
    analista, admin = await make_user(Rol.analista), await make_user(Rol.admin)
    await make_user(Rol.autoridad)  # cannot edit a blockade: not asked
    quieto = await _bloqueo(institucion)
    fresco = await _bloqueo(institucion)
    async with SessionLocal() as s:
        (await s.get(Evento, quieto.id)).novedad_at = _a(1, 9)  # 3 days before the run below
        (await s.get(Evento, fresco.id)).novedad_at = _a(3, 9)
        await s.commit()
    assert await _preguntar(_a(4, 8, 0)) == 0  # before the hour gate
    assert await _preguntar(_a(4, 9)) == 1
    [p] = await _alertas(quieto, TipoAlerta.bloqueo_sin_novedad)
    assert _ids(p) == {str(analista.id), str(admin.id)}
    assert await _alertas(fresco, TipoAlerta.bloqueo_sin_novedad) == []
    async with SessionLocal() as s:
        e = await s.get(Evento, quieto.id)
        assert e.estado == "activo" and e.fin is None  # the system never lifts it by itself
        txt = await aviso_bloqueos.texto(s, e, TipoAlerta.bloqueo_sin_novedad, date(2026, 11, 4))
    assert txt.startswith("¿Sigue el bloqueo? Sin novedades hace ")
    assert txt.split("\n")[-1].startswith("Responder (sigue o se levantó): ")
    assert await _preguntar(_a(5, 9)) == 0  # not every day
    # again after the same number of days unanswered; by then the other one is quiet too
    assert await _preguntar(_a(7, 9)) == 2
    async with SessionLocal() as s:
        assert (await s.get(Evento, quieto.id)).sigue_preguntado == date(2026, 11, 7)


async def test_b3_39_daily_text_names_the_source_and_unverified(institucion, make_user):
    from tests.test_b3_bloqueos import _aplicada_por_sistema  # noqa: PLC0415

    await make_user(Rol.analista)
    async with SessionLocal() as s:
        e = Evento(
            tipo_evento_id="bloqueo", estado="activo", institucion_id=institucion.id,
            inicio=INICIO, origen=Origen.ia, calidad=Calidad.original,
            fuentes=["https://medio.test/a", "https://medio.test/b"],
        )  # fmt: skip
        s.add(e)
        await s.commit()
    await _aplicada_por_sistema(institucion, e.id, "evento_medios", "medios")
    async with SessionLocal() as s:
        txt = await aviso_bloqueos.texto(
            s, await s.get(Evento, e.id), TipoAlerta.bloqueo_diario, date(2026, 11, 3)
        )
    assert "Fuente: prensa (2 notas) · sin verificar" in txt.split("\n")
    assert "Lugar sin registrar" in txt.split("\n")  # nothing known: it says so (B3-29)


async def test_b3_39_group_message_never_mixes_institutions(institucion, make_user):
    await make_user(Rol.analista)
    async with SessionLocal() as s:
        otra = Entidad(nombre=f"Otra {uuid.uuid4().hex[:6]}", nivel=Alcance.nacional,
                       origen=Origen.manual)  # fmt: skip
        s.add(otra)
        await s.commit()
    mio, ajeno = await _bloqueo(institucion), await _bloqueo(otra)
    wa = FakeWhatsApp()
    assert await _diario(_a(3, 9), wa) == 2  # both are alerted to their own analysts
    [msg] = wa.enviados  # the group is this institution's (fixture `grupo`)
    assert str(mio.id) in msg and str(ajeno.id) not in msg


async def test_group_send_goes_through_the_shared_gate(institucion, make_user, monkeypatch):
    """Rule 8, one gate for every copy to the group (`reporte_grupo.al_grupo`): blockades of a
    single institution still do not go out when the group is another institution's."""
    await make_user(Rol.analista)
    e = await _bloqueo(institucion)

    async def otra(_session):
        return [uuid.uuid4()]  # the only institution with authorities is not this one

    monkeypatch.setattr("app.services.reporte_urgente._instituciones_con_autoridad", otra)
    wa = FakeWhatsApp()
    assert await _diario(_a(3, 9), wa) == 1
    assert wa.enviados == []  # nothing to the group...
    [a] = await _alertas(e, TipoAlerta.bloqueo_diario)  # ...the analysts keep their alert
    assert a.destinatarios


async def test_b3_39_group_gets_only_the_institution_that_owns_it(monkeypatch):
    async def una(_session):
        return ["A"]

    monkeypatch.setattr("app.services.reporte_urgente._instituciones_con_autoridad", una)
    assert await aviso_bloqueos._para_el_grupo(None, {"A": ["a1"], "B": ["b1"]}) == ["a1"]
    assert await aviso_bloqueos._para_el_grupo(None, {"B": ["b1"]}) == []

    async def dos(_session):
        return ["A", "B"]

    monkeypatch.setattr("app.services.reporte_urgente._instituciones_con_autoridad", dos)
    assert await aviso_bloqueos._para_el_grupo(None, {"A": ["a1"], "B": ["b1"]}) == []
    assert await aviso_bloqueos._para_el_grupo(None, {"A": ["a1"]}) == []


# ---- review of the block 3 fixes -----------------------------------------------------------


async def test_review_flapping_abc_sends_one_resumed_and_one_lifted_notice_a_day(
    institucion, make_user
):
    """(2) The ABC report comes and goes every half hour: the blockade follows it, the notices
    do not. One `reanudado` and one `levantado` a day when the system moves it."""
    from app.core.dates import ahora  # noqa: PLC0415
    from app.services import bloqueos, seguimiento  # noqa: PLC0415

    await make_user(Rol.analista)
    e = await _bloqueo(institucion, "levantado")

    async def ciclo():
        async with SessionLocal() as s:
            ev = await s.get(Evento, e.id)
            ev.estado, ev.fin = "levantado", ahora()
            await s.flush()
            assert await bloqueos.reabrir(s, ev)
            await seguimiento.editar_evento(s, ev, {"estado": "levantado"}, tope_diario=True)
            await s.commit()

    await ciclo()
    [rea] = await _alertas(e, TipoAlerta.bloqueo_reanudado)
    [lev] = await _alertas(e, TipoAlerta.bloqueo_levantado)
    async with SessionLocal() as s:  # both already mailed
        for a in (rea, lev):
            (await s.get(Alerta, a.id)).enviada_at = ahora()
        await s.commit()
    await ciclo()
    await ciclo()
    [rea2] = await _alertas(e, TipoAlerta.bloqueo_reanudado)
    [lev2] = await _alertas(e, TipoAlerta.bloqueo_levantado)
    assert rea2.enviada_at is not None and lev2.enviada_at is not None  # not armed again today


async def test_review_the_daily_writes_are_audited_as_the_system_user(institucion, make_user):
    """(8) `sigue_preguntado` and the daily marker are the system's writes, not nobody's."""
    from app.models.auditoria import Auditoria  # noqa: PLC0415
    from app.services.aprobacion_automatica import usuario_sistema  # noqa: PLC0415

    await make_user(Rol.analista)
    e = await _bloqueo(institucion)
    async with SessionLocal() as s:
        (await s.get(Evento, e.id)).novedad_at = _a(1, 9)
        await s.commit()
    await _diario(_a(4, 9), FakeWhatsApp())
    assert await _preguntar(_a(4, 9)) == 1
    async with SessionLocal() as s:
        sistema = (await usuario_sistema(s)).id
        filas = list(
            await s.scalars(
                select(Auditoria).where(
                    Auditoria.objeto_tipo == "evento", Auditoria.objeto_id == str(e.id),
                    Auditoria.accion == "actualizar",
                )
            )
        )  # fmt: skip
    escritas = [
        f for f in filas if f.despues["sigue_preguntado"] or f.despues["ultimo_aviso_diario"]
    ]
    assert escritas and all(f.usuario_id == sistema for f in escritas)
