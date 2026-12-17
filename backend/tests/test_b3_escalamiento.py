"""Block 3 review, escalation findings B3-01..B3-16 (docs/revision/2026-11-bloque-3-seguimiento.md).
One ladder per point; "Resuelto" only when a reply satisfies; office hours and holidays; avisos
that fail are retried before the ladder moves on."""

from datetime import date, datetime, timedelta

from sqlalchemy import select

from app.core import dates
from app.core.config import settings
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
    Escalamiento,
    Evento,
    Feriado,
    Respuesta,
)
from app.models.alerta import TipoAlerta
from app.models.base import Origen, Rol
from app.models.demanda import EstadoCompromiso
from app.models.escalamiento import EstadoAviso, MotivoEscalamiento
from app.services import calendario
from app.services import escalamiento as svc
from app.services.envio_avisos import enviar_avisos
from tests.conftest import SmtpFalso, login
from tests.test_envio_avisos import _config, _wa
from tests.test_escalamiento import T0, H, _avisos, _esc, _escenario, _otra_demanda, _run, _set

INCOMPLETA = MotivoEscalamiento.respuesta_incompleta
SABADO = datetime(2026, 10, 31, 10, 5, tzinfo=LA_PAZ)
LUNES_8 = datetime(2026, 11, 2, 8, 5, tzinfo=LA_PAZ)


async def _respuesta(d, evaluacion=None, fecha=date(2026, 10, 29)) -> Respuesta:
    async with SessionLocal() as s:
        r = Respuesta(demanda_id=d.id, fecha=fecha, origen=Origen.manual, evaluacion=evaluacion)
        s.add(r)
        await s.commit()
        return r


async def _abrir(caso, objeto_tipo, objeto_id, motivo, ahora=T0):
    async with SessionLocal() as s:
        esc = await svc.abrir(
            s, caso_id=caso.id, objeto_tipo=objeto_tipo, objeto_id=objeto_id, motivo=motivo,
            ahora=ahora,
        )  # fmt: skip
        await s.commit()
        return esc


async def _fila(**valores) -> Escalamiento:
    async with SessionLocal() as s:
        e = Escalamiento(**valores)
        s.add(e)
        await s.commit()
        return e


async def _avisos_de(esc_id, cargo_id=None) -> list[Aviso]:
    async with SessionLocal() as s:
        q = select(Aviso).where(Aviso.escalamiento_id == esc_id).order_by(Aviso.created_at)
        if cargo_id:
            q = q.where(Aviso.cargo_id == cargo_id)
        return list(await s.scalars(q))


# --- B3-01: only a reply that satisfies ends the ladder ---------------------------------------


async def test_respuesta_sin_evaluar_no_corta_la_escalera(institucion):
    _, d, _, vice, _ = await _escenario(institucion)
    await _run(T0)
    await _run(T0 + 24 * H)
    await _respuesta(d)
    await _run(T0 + 25 * H)
    (esc,) = await _esc(d.id)
    assert esc.resuelto_at is None and esc.escalon == 1
    assert await _avisos(vice.id, "SIGC - Cierre") == 0
    await _run(T0 + 48 * H)
    (esc,) = await _esc(d.id)
    assert esc.tope_desde == T0 + 48 * H  # it keeps climbing


async def test_respuesta_que_no_atiende_sigue_en_su_escalon(institucion):
    caso, d, _, vice, _ = await _escenario(institucion)
    await _run(T0)
    await _run(T0 + 24 * H)
    r = await _respuesta(d, {"resultado": "no_satisface"})
    nueva = await _abrir(caso, "respuesta", r.id, INCOMPLETA, T0 + 25 * H)
    assert nueva is None and await _esc(r.id) == []  # no second ladder for the point
    await _run(T0 + 26 * H)
    (esc,) = await _esc(d.id)
    assert esc.resuelto_at is None and esc.escalon == 1 and esc.cargo_id == vice.id
    assert await _avisos(vice.id, "SIGC - Cierre") == 0


async def test_resuelto_cuando_atiende_y_el_aviso_no_dice_sin_respuesta(institucion):
    _, d, dire, *_ = await _escenario(institucion)
    await _run(T0)
    await _respuesta(d, {"resultado": "satisface"})
    await _run(T0 + H)
    (esc,) = await _esc(d.id)
    assert esc.resuelto_at == T0 + H
    propios = await _avisos_de(esc.id, dire.id)
    cierre = [a for a in propios if (a.asunto or "").startswith("SIGC - Cierre")]
    assert cierre and "Resuelto" in cierre[0].texto and "sin respuesta" not in cierre[0].texto


# --- B3-06 / B3-09: one ladder per point ------------------------------------------------------


async def test_dos_respuestas_incompletas_una_sola_escalera(institucion):
    caso, d, dire, *_ = await _escenario(institucion, plazo=date(2026, 11, 30))
    r1 = await _respuesta(d, {"resultado": "parcial"})
    r2 = await _respuesta(d, {"resultado": "no_satisface"})
    assert await _abrir(caso, "respuesta", r1.id, INCOMPLETA) is not None
    assert await _abrir(caso, "respuesta", r2.id, INCOMPLETA, T0 + H) is None
    assert await _esc(r2.id) == [] and await _avisos(dire.id) == 1


async def test_escaleras_duplicadas_del_punto_se_unen_en_silencio(institucion):
    """Left by the old rule: the less advanced one closes without a «Resuelto» aviso."""
    caso, d, dire, vice, _ = await _escenario(institucion, plazo=date(2026, 11, 30))
    r1 = await _respuesta(d, {"resultado": "parcial"})
    r2 = await _respuesta(d, {"resultado": "no_satisface"})
    comun = {"caso_id": caso.id, "objeto_tipo": "respuesta", "motivo": INCOMPLETA,
             "iniciado_at": T0, "ultimo_aviso_at": T0}  # fmt: skip
    arriba = await _fila(
        **comun, objeto_id=r1.id, escalon=1, cargo_id=vice.id,
        avisados=[str(dire.id), str(vice.id)],
    )  # fmt: skip
    abajo = await _fila(**comun, objeto_id=r2.id, escalon=0, cargo_id=dire.id,
                        avisados=[str(dire.id)])  # fmt: skip
    await _run(T0 + H)
    async with SessionLocal() as s:
        assert (await s.get(Escalamiento, arriba.id)).resuelto_at is None
        assert (await s.get(Escalamiento, abajo.id)).resuelto_at == T0 + H
    assert await _avisos(dire.id, "SIGC - Cierre") == 0


async def test_incompleta_con_veredicto_en_espera_se_cierra_en_silencio(institucion):
    caso, d, dire, *_ = await _escenario(institucion, plazo=date(2026, 11, 30))
    r = await _respuesta(d)  # the verdict was never applied: no evaluation in force
    esc = await _fila(
        caso_id=caso.id, objeto_tipo="respuesta", objeto_id=r.id, motivo=INCOMPLETA, escalon=0,
        cargo_id=dire.id, avisados=[str(dire.id)], iniciado_at=T0, ultimo_aviso_at=T0,
    )  # fmt: skip
    await _run(T0 + H)
    async with SessionLocal() as s:
        assert (await s.get(Escalamiento, esc.id)).resuelto_at == T0 + H
    assert await _avisos(dire.id, "SIGC - Cierre") == 0


# --- B3-14: a reactivated point goes on from its rung -----------------------------------------


async def test_reactivar_sigue_desde_el_mismo_escalon(institucion):
    from app.services.reactivacion import _escalar_incumplido

    caso, _, dire, vice, _ = await _escenario(institucion, plazo=date(2026, 11, 30))
    async with SessionLocal() as s:
        a = Acuerdo(caso_id=caso.id, origen=Origen.manual)
        s.add(a)
        await s.flush()
        k = Compromiso(
            acuerdo_id=a.id, texto="Perforar pozo", fecha_limite=date(2026, 10, 1),
            cargo_competente_id=dire.id, estado=EstadoCompromiso.incumplido, origen=Origen.manual,
        )  # fmt: skip
        s.add(k)
        await s.commit()
    antes = T0 - timedelta(days=20)
    await _fila(  # closed when the case went under watch, standing at the viceministerio
        caso_id=caso.id, objeto_tipo="compromiso", objeto_id=k.id, escalon=1, cargo_id=vice.id,
        motivo=MotivoEscalamiento.compromiso_sin_confirmar, avisados=[str(dire.id), str(vice.id)],
        iniciado_at=antes, ultimo_aviso_at=antes, resuelto_at=antes + H,
    )  # fmt: skip
    async with SessionLocal() as s:
        await _escalar_incumplido(s, await s.get(Caso, caso.id), await s.get(Compromiso, k.id), T0)
        await s.commit()
    (nueva,) = await _esc(k.id, MotivoEscalamiento.compromiso_incumplido)
    assert nueva.escalon == 1 and nueva.cargo_id == vice.id
    assert nueva.avisados == [str(dire.id), str(vice.id)]
    assert nueva.ultimo_aviso_at == T0  # the rung gets its full interval again
    assert await _avisos(vice.id) == 1 and await _avisos(dire.id) == 0


# --- B3-15: a new reply to a point older than the go-live date does not escalate ---------------


async def test_incompleta_de_un_punto_anterior_al_arranque_no_escala(institucion, monkeypatch):
    monkeypatch.setattr(settings, "escalamiento_desde", date(2026, 10, 21))
    caso, viejo, dire, *_ = await _escenario(institucion)  # deadline 20/10
    nuevo = await _otra_demanda(caso.id, plazo=date(2026, 10, 25), cargo_id=dire.id)
    r_viejo = await _respuesta(viejo, {"resultado": "no_satisface"})
    r_nuevo = await _respuesta(nuevo, {"resultado": "no_satisface"})
    assert await _abrir(caso, "respuesta", r_viejo.id, INCOMPLETA) is None
    assert await _abrir(caso, "respuesta", r_nuevo.id, INCOMPLETA) is not None


# --- B3-05: the top reminder with no responsible cargo ----------------------------------------


async def test_recordatorio_del_tope_sin_cargo_responsable(institucion):
    caso, d, _, _, mini = await _escenario(institucion)
    ayer = T0 - timedelta(days=1)
    await _fila(  # an entity's point that reached the top straight from its liaisons
        caso_id=caso.id, objeto_tipo="demanda", objeto_id=d.id, escalon=0, cargo_id=None,
        motivo=MotivoEscalamiento.plazo_vencido, avisados=[str(mini.id)],
        iniciado_at=ayer, ultimo_aviso_at=ayer, tope_desde=ayer,
    )  # fmt: skip
    async with SessionLocal() as s:
        await svc.recordar_tope(s, T0, T0.date())
    assert await _avisos(mini.id, "SIGC - Recordatorio") == 1


# --- B3-07 / B3-08: business days and office hours --------------------------------------------


async def test_no_abre_ni_sube_fuera_de_horario(institucion, monkeypatch):
    monkeypatch.setattr(settings, "escalamiento_solo_habil", True)
    _, d, _, vice, _ = await _escenario(institucion)
    await _run(SABADO)
    assert await _esc(d.id) == []
    await _run(LUNES_8.replace(hour=0))  # the hourly run at 00:05
    assert await _esc(d.id) == []
    await _run(LUNES_8)
    (esc,) = await _esc(d.id)
    assert esc.iniciado_at == LUNES_8
    await _run(datetime(2026, 11, 3, 3, 5, tzinfo=LA_PAZ))  # not due before the office opens
    assert (await _esc(d.id))[0].escalon == 0
    await _run(datetime(2026, 11, 3, 8, 5, tzinfo=LA_PAZ))
    (esc,) = await _esc(d.id)
    assert esc.escalon == 1 and esc.cargo_id == vice.id


async def test_feriado_del_catalogo_no_abre(institucion, monkeypatch):
    monkeypatch.setattr(settings, "escalamiento_solo_habil", True)
    monkeypatch.setattr(calendario, "_catalogo", (float("inf"), frozenset({date(2026, 11, 2)})))
    _, d, *_ = await _escenario(institucion)
    await _run(LUNES_8.replace(hour=10))  # Monday 2 November, Todos los Difuntos
    assert await _esc(d.id) == []
    await _run(LUNES_8 + timedelta(days=1))
    assert len(await _esc(d.id)) == 1


async def test_catalogo_sembrado_y_leido_de_la_base(monkeypatch):
    async with SessionLocal() as s:
        fechas = set(await s.scalars(select(Feriado.fecha)))
    assert {date(2026, 12, 25), date(2027, 1, 1), date(2027, 2, 8), date(2027, 3, 26)} <= fechas
    assert date(2026, 1, 22) not in fechas and date(2026, 1, 23) in fechas  # DS 5521
    monkeypatch.setattr(calendario, "_catalogo", None)  # read the real catalog
    assert date(2026, 12, 25) in calendario.feriados()
    assert not calendario.es_habil(date(2026, 12, 25)) and calendario.es_habil(date(2026, 12, 24))


def test_proxima_apertura(monkeypatch):
    monkeypatch.setattr(settings, "escalamiento_solo_habil", True)
    monkeypatch.setattr(calendario, "_catalogo", (float("inf"), frozenset({date(2026, 11, 2)})))
    martes_8 = datetime(2026, 11, 3, 8, 0, tzinfo=LA_PAZ)
    assert calendario.proxima_apertura(SABADO) == martes_8  # weekend, then the holiday
    assert calendario.proxima_apertura(datetime(2026, 11, 3, 5, 0, tzinfo=LA_PAZ)) == martes_8
    assert calendario.proxima_apertura(datetime(2026, 11, 3, 17, 59, tzinfo=LA_PAZ)) is None
    assert calendario.proxima_apertura(
        datetime(2026, 11, 3, 18, 0, tzinfo=LA_PAZ)
    ) == martes_8 + timedelta(days=1)
    monkeypatch.setattr(settings, "escalamiento_solo_habil", False)
    assert calendario.proxima_apertura(SABADO) is None


async def test_aviso_de_escalamiento_sale_en_el_acto_aun_fuera_de_horario(institucion, monkeypatch):
    monkeypatch.setattr(settings, "escalamiento_solo_habil", True)
    monkeypatch.setattr(dates, "ahora", lambda: SABADO)
    _config(monkeypatch)
    caso, d, dire, *_ = await _escenario(institucion)
    esc = await _abrir(caso, "demanda", d.id, MotivoEscalamiento.plazo_vencido, SABADO)
    avisos = await _avisos_de(esc.id, dire.id)
    assert avisos and all(a.no_antes is None for a in avisos)  # a climb is urgent: no waiting
    async with SessionLocal() as s:
        await enviar_avisos(s, whatsapp=_wa(), smtp=SmtpFalso)
    assert all(a.estado == EstadoAviso.enviado for a in await _avisos_de(esc.id, dire.id))


async def _evento(caso, fuentes, estado_caso=None) -> Evento:
    async with SessionLocal() as s:
        if estado_caso:
            (await s.get(Caso, caso.id)).estado = estado_caso
        ev = Evento(
            caso_id=caso.id, tipo_evento_id="bloqueo", estado="activo", fuentes=fuentes,
            origen=Origen.manual, inicio=datetime(2026, 10, 30, 12, tzinfo=LA_PAZ),
        )  # fmt: skip
        s.add(ev)
        await s.commit()
        return ev


async def test_aviso_por_hecho_de_presion_sale_en_el_acto(institucion, monkeypatch):
    monkeypatch.setattr(settings, "escalamiento_solo_habil", True)
    monkeypatch.setattr(dates, "ahora", lambda: SABADO)
    caso, *_ = await _escenario(institucion, plazo=date(2026, 11, 30))
    ev = await _evento(caso, ["https://www.erbol.com.bo/nota/1"])
    async with SessionLocal() as s:
        await svc.subir_evento(s, caso.id, ev.id, SABADO)
        await s.commit()
    (esc,) = await _esc(ev.id)
    avisos = await _avisos_de(esc.id)
    assert avisos and all(a.no_antes is None for a in avisos)


# --- B3-02: a case under watch gets no event escalation ---------------------------------------


async def test_evento_en_caso_en_vigilancia_no_abre_escalamiento(institucion):
    caso, *_ = await _escenario(institucion, plazo=date(2026, 11, 30))
    ev = await _evento(caso, ["Periódico Local"], estado_caso="vigilancia")
    async with SessionLocal() as s:
        await svc.subir_evento(s, caso.id, ev.id, T0)
        await s.commit()
    assert await _esc(ev.id) == []


# --- B3-03: an aviso that fails is retried, and the ladder waits for it ------------------------


async def test_fallo_de_envio_espera_cada_vez_mas(institucion, monkeypatch):
    from tests.test_envio_avisos import _avisos as _sueltos
    from tests.test_envio_avisos import _caso, _estados

    _config(monkeypatch)
    ahora = datetime(2026, 11, 3, 10, 0, tzinfo=LA_PAZ)
    monkeypatch.setattr(dates, "ahora", lambda: ahora)
    ids = await _sueltos(await _caso(institucion))
    for _ in range(2):  # the second run comes before the wait is over: no new attempt
        async with SessionLocal() as s:
            await enviar_avisos(s, whatsapp=_wa(503), smtp=SmtpFalso)
        (a,) = await _estados(ids)
        assert a.intentos == 1 and a.estado == EstadoAviso.pendiente
        assert a.no_antes == ahora + timedelta(minutes=15)
    monkeypatch.setattr(dates, "ahora", lambda: ahora + timedelta(minutes=16))
    async with SessionLocal() as s:
        await enviar_avisos(s, whatsapp=_wa(503), smtp=SmtpFalso)
    (a,) = await _estados(ids)
    assert a.intentos == 2 and a.no_antes == ahora + timedelta(minutes=46)


async def test_no_sube_mientras_el_aviso_de_llegada_falla(institucion, monkeypatch):
    _config(monkeypatch)
    _, d, dire, vice, _ = await _escenario(institucion)
    await _run(T0)
    (esc,) = await _esc(d.id)
    llegada = await _avisos_de(esc.id, dire.id)
    assert llegada and all(a.llegada for a in llegada)
    for a in llegada:  # every channel failed once and is still being retried
        await _set(Aviso, a.id, intentos=1)
    await _run(T0 + 24 * H)
    (esc,) = await _esc(d.id)
    assert esc.escalon == 0 and await _avisos(vice.id) == 0
    await _set(Aviso, llegada[0].id, estado=EstadoAviso.enviado)  # one channel got through
    await _run(T0 + 25 * H)
    assert (await _esc(d.id))[0].escalon == 1


async def test_aviso_fallido_del_todo_no_congela_la_escalera(institucion, monkeypatch):
    """Review: after the last attempt the ladder climbs anyway and says nobody could tell the
    cargo; it must not stay on that rung for ever."""
    _config(monkeypatch)
    _, d, dire, vice, _ = await _escenario(institucion)
    await _run(T0)
    (esc,) = await _esc(d.id)
    for a in await _avisos_de(esc.id, dire.id):
        await _set(Aviso, a.id, intentos=8, estado=EstadoAviso.error)
    await _run(T0 + 24 * H)
    (esc,) = await _esc(d.id)
    assert esc.escalon == 1 and esc.cargo_id == vice.id
    assert all(a.estado == EstadoAviso.error for a in await _avisos_de(esc.id, dire.id))
    texto = (await _avisos_de(esc.id, vice.id))[0].texto
    assert "el aviso a Dir no pudo entregarse" in texto and "Dir no actuó" not in texto


async def test_admin_ve_el_aviso_fallido_cada_dia_mientras_dure(institucion, monkeypatch):
    _config(monkeypatch)
    _, d, dire, *_ = await _escenario(institucion)
    await _run(T0)
    (esc,) = await _esc(d.id)
    fallidos = await _avisos_de(esc.id, dire.id)
    for a in fallidos:
        await _set(Aviso, a.id, intentos=8, estado=EstadoAviso.error)
    async with SessionLocal() as s:
        alerta = Alerta(
            tipo=TipoAlerta.escalamiento, nivel="advertencia", objeto_tipo="aviso",
            objeto_id=fallidos[0].id, destinatarios=[], leida_at=T0 - 24 * H, leida_por=["x"],
        )  # fmt: skip
        s.add(alerta)
        await s.commit()

    async def _leida():
        async with SessionLocal() as s:
            a = await s.get(Alerta, alerta.id)
            return a.leida_at, a.leida_por

    await _run(T0 + H)  # read yesterday: unread again today
    assert await _leida() == (None, [])
    await _set(Alerta, alerta.id, leida_at=T0 + H, leida_por=["x"])
    await _run(T0 + 2 * H)  # read today: left alone until tomorrow
    assert (await _leida())[1] == ["x"]


async def test_envio_tardio_reinicia_el_plazo_del_escalon(institucion, monkeypatch):
    _config(monkeypatch, wa=False)
    _, d, dire, *_ = await _escenario(institucion)
    await _run(T0)
    (esc,) = await _esc(d.id)
    for a in await _avisos_de(esc.id, dire.id):
        await _set(Aviso, a.id, intentos=3)
    tarde = T0 + 20 * H
    monkeypatch.setattr(dates, "ahora", lambda: tarde)
    async with SessionLocal() as s:
        await enviar_avisos(s, whatsapp=_wa(), smtp=SmtpFalso)
    assert (await _esc(d.id))[0].ultimo_aviso_at == tarde


# --- B3-04: a cargo nobody can reach ----------------------------------------------------------


async def test_cargo_sin_canales_avisa_al_admin_cada_vez(institucion, make_user):
    admin = await make_user(Rol.admin)
    caso, _, dire, vice, _ = await _escenario(institucion)
    await _set(Cargo, dire.id, whatsapp=None, email=None)
    await _run(T0)

    async def _alerta():
        async with SessionLocal() as s:
            return await s.scalar(
                select(Alerta).where(
                    Alerta.objeto_id == dire.id, Alerta.tipo == TipoAlerta.sin_whatsapp
                )
            )

    alerta = await _alerta()
    assert alerta is not None
    await _set(Alerta, alerta.id, enviada_at=T0, leida_at=T0, leida_por=[str(admin.id)])
    await _otra_demanda(caso.id, cargo_id=dire.id)  # a second point reaches the same cargo
    await _run(T0 + H)
    alerta = await _alerta()
    assert alerta.enviada_at is None and alerta.leida_at is None and alerta.leida_por == []
    await _run(T0 + 25 * H)  # the climb does not blame a cargo that never got the aviso
    async with SessionLocal() as s:
        al_vice = await s.scalars(select(Aviso.texto).where(Aviso.cargo_id == vice.id))
        texto = "\n".join(al_vice)
    assert "no tiene correo ni WhatsApp" in texto and "Dir no actuó" not in texto


# --- B3-10: the hourly run is audited as the system user ---------------------------------------


async def test_la_corrida_audita_como_usuario_sistema(institucion):
    from app.services.aprobacion_automatica import usuario_sistema

    _, d, *_ = await _escenario(institucion)
    await _run(T0)
    (esc,) = await _esc(d.id)
    async with SessionLocal() as s:
        quien = await s.scalar(
            select(Auditoria.usuario_id).where(
                Auditoria.objeto_tipo == "escalamiento",
                Auditoria.objeto_id == str(esc.id),
                Auditoria.accion == "crear",
            )
        )
        assert quien == (await usuario_sistema(s)).id


# --- B3-13 / B3-16: what the avisos say -------------------------------------------------------


async def test_aviso_de_incompleta_dice_la_fecha_de_la_respuesta(institucion):
    caso, d, dire, *_ = await _escenario(institucion, plazo=date(2026, 9, 1))
    r = await _respuesta(d, {"resultado": "parcial"}, fecha=date(2026, 10, 27))
    esc = await _abrir(caso, "respuesta", r.id, INCOMPLETA)
    (a, *_) = await _avisos_de(esc.id, dire.id)
    primera = a.texto.split("\n")[0]
    assert primera == 'Respuesta incompleta del 27/10/2026 a "Asfaltado"'


async def test_aviso_de_bloqueo_de_prensa_nombra_el_hecho_y_el_medio(institucion):
    caso, _, _, vice, _ = await _escenario(institucion, plazo=date(2026, 11, 30))
    ev = await _evento(caso, ["https://www.erbol.com.bo/noticias/regiones/30102026/bloqueo"])
    async with SessionLocal() as s:
        await svc.subir_evento(s, caso.id, ev.id, T0)
        await s.commit()
    (esc,) = await _esc(ev.id)
    correo = next(a for a in await _avisos_de(esc.id) if a.canal == "email")
    assert correo.asunto.startswith("SIGC - Escalamiento: Bloqueo")
    assert "30/10/2026" in correo.asunto and "Fuente" not in correo.asunto
    assert "Fuente: erbol.com.bo" in correo.texto and "sin fuente" not in correo.texto


# --- B3-11: what the case file needs ----------------------------------------------------------


async def test_api_nombra_el_tope_los_avisados_y_el_punto(client, institucion, make_user):
    caso, d, dire, vice, mini = await _escenario(institucion)
    for horas in (0, 24, 48):
        await _run(T0 + horas * H)
    await login(client, (await make_user(Rol.analista)).email)
    filas = (await client.get(f"/api/escalamientos?caso_id={caso.id}")).json()
    (fila,) = [f for f in filas if f["punto"] and f["punto"]["numero"] == 1]
    assert fila["objeto_tipo"] == "demanda" and fila["cargo"] == "Vice"
    assert fila["cargo_tope"] == "Ministro" and fila["avisados"] == ["Dir", "Vice", "Ministro"]


async def test_api_da_el_punto_de_una_respuesta_incompleta(client, institucion, make_user):
    caso, d, *_ = await _escenario(institucion, plazo=date(2026, 11, 30))
    r = await _respuesta(d, {"resultado": "parcial"})
    await _abrir(caso, "respuesta", r.id, INCOMPLETA)
    await login(client, (await make_user(Rol.analista)).email)
    (fila,) = (await client.get(f"/api/escalamientos?caso_id={caso.id}")).json()
    assert fila["objeto_tipo"] == "respuesta" and fila["cargo_tope"] is None
    assert fila["punto"] == {"tipo": "demanda", "numero": 1, "texto": "Asfaltado"}


# --- B3-08: the admin keeps the holiday catalog -----------------------------------------------


async def test_admin_mantiene_los_feriados(client, make_user, monkeypatch):
    await login(client, (await make_user(Rol.admin)).email)
    nuevo = {"fecha": "2031-07-16", "nombre": "Aniversario de La Paz"}
    r = await client.post("/api/feriados", json=nuevo)
    assert r.status_code == 201 and r.json() == nuevo
    assert (await client.post("/api/feriados", json=nuevo)).status_code == 409
    assert nuevo in (await client.get("/api/feriados?anio=2031")).json()
    de_2026 = (await client.get("/api/feriados?anio=2026")).json()
    assert de_2026 and all(f["fecha"].startswith("2026") for f in de_2026)
    async with SessionLocal() as s:  # rule 5
        assert await s.scalar(
            select(Auditoria.id).where(
                Auditoria.objeto_tipo == "feriado", Auditoria.accion == "crear",
                Auditoria.despues["fecha"].astext == "2031-07-16",
            )
        )  # fmt: skip
    assert (await client.delete("/api/feriados/2031-07-16")).status_code == 204
    assert (await client.delete("/api/feriados/2031-07-16")).status_code == 404
    assert (await client.get("/api/feriados?anio=2031")).json() == []


async def test_solo_el_admin_cambia_los_feriados(client, make_user):
    await login(client, (await make_user(Rol.analista)).email)
    r = await client.post("/api/feriados", json={"fecha": "2031-08-17", "nombre": "Prueba"})
    assert r.status_code == 403
    assert (await client.delete("/api/feriados/2026-12-25")).status_code == 403
    assert (await client.get("/api/feriados")).status_code == 200


# --- B3-23 (sender side): the group copy of an escalation aviso follows rule 8 ------------------


async def test_quitar_la_respuesta_con_escalera_abierta_no_revienta(institucion):
    """Removing an HDR deletes its replies and then closes their escalation."""
    caso, d, *_ = await _escenario(institucion, plazo=date(2026, 11, 30))
    r = await _respuesta(d, {"resultado": "parcial"})
    await _abrir(caso, "respuesta", r.id, INCOMPLETA)
    async with SessionLocal() as s:
        await s.delete(await s.get(Respuesta, r.id))
        await s.flush()
        await svc.cerrar_incompleta(s, r.id, caso.id, T0 + H)
        await s.commit()
    assert (await _esc(r.id))[0].resuelto_at == T0 + H


async def test_incompleta_sin_veredicto_de_un_punto_vencido_sigue_abierta(institucion):
    """Rule 1: with the point overdue and no reply that satisfies, its only ladder stays."""
    caso, d, dire, *_ = await _escenario(institucion)  # deadline 20/10: overdue
    r = await _respuesta(d)
    esc = await _fila(
        caso_id=caso.id, objeto_tipo="respuesta", objeto_id=r.id, motivo=INCOMPLETA, escalon=0,
        cargo_id=dire.id, avisados=[str(dire.id)], iniciado_at=T0, ultimo_aviso_at=T0,
    )  # fmt: skip
    await _run(T0 + H)
    async with SessionLocal() as s:
        assert (await s.get(Escalamiento, esc.id)).resuelto_at is None
    assert await _esc(d.id) == []  # and no second ladder for the point


async def test_cargo_con_unico_canal_sin_configurar_es_inalcanzable(institucion, monkeypatch):
    _config(monkeypatch, wa=False)  # the server has no WhatsApp service
    _, d, dire, vice, _ = await _escenario(institucion)
    await _set(Cargo, dire.id, email=None)  # WhatsApp is its only channel
    await _run(T0)
    async with SessionLocal() as s:
        assert await s.scalar(
            select(Alerta.id).where(
                Alerta.objeto_id == dire.id, Alerta.tipo == TipoAlerta.sin_whatsapp
            )
        )
    await _run(T0 + 24 * H)
    (esc,) = await _esc(d.id)
    texto = (await _avisos_de(esc.id, vice.id))[0].texto
    assert esc.escalon == 1 and "no se le pudo avisar" in texto and "Dir no actuó" not in texto


async def test_escalon_avisado_de_noche_cuenta_desde_la_apertura(institucion, monkeypatch):
    """What the file shows («sube el») and what happens must be the same day."""
    monkeypatch.setattr(settings, "escalamiento_solo_habil", True)
    caso, d, dire, vice, _ = await _escenario(institucion)
    noche = SABADO.replace(hour=20, minute=0)  # e.g. a verdict applied on Saturday night
    esc = await _fila(
        caso_id=caso.id, objeto_tipo="demanda", objeto_id=d.id, escalon=0, cargo_id=dire.id,
        motivo=MotivoEscalamiento.plazo_vencido, avisados=[str(dire.id)],
        iniciado_at=noche, ultimo_aviso_at=noche,
    )  # fmt: skip
    async with SessionLocal() as s:
        sube_el, sube_a = await svc.proximo(s, await s.get(Escalamiento, esc.id))
    assert (sube_el, sube_a) == (date(2026, 11, 3), "Vice")  # Monday 8:00 + one working day
    await _run(LUNES_8.replace(hour=17))
    assert (await _esc(d.id))[0].escalon == 0
    await _run(LUNES_8 + timedelta(days=1))
    assert (await _esc(d.id))[0].escalon == 1


async def test_vence_a_ultima_hora_y_sube_ese_mismo_dia(institucion, monkeypatch):
    monkeypatch.setattr(settings, "escalamiento_solo_habil", True)
    caso, d, dire, *_ = await _escenario(institucion)
    tarde = LUNES_8.replace(hour=17, minute=59)
    esc = await _fila(
        caso_id=caso.id, objeto_tipo="demanda", objeto_id=d.id, escalon=0, cargo_id=dire.id,
        motivo=MotivoEscalamiento.plazo_vencido, avisados=[str(dire.id)],
        iniciado_at=tarde, ultimo_aviso_at=tarde,
    )  # fmt: skip
    async with SessionLocal() as s:
        sube_el, _ = await svc.proximo(s, await s.get(Escalamiento, esc.id))
    assert sube_el == date(2026, 11, 3)
    await _run(datetime(2026, 11, 3, 18, 5, tzinfo=LA_PAZ))  # the first run after 17:59
    assert (await _esc(d.id))[0].escalon == 1


async def test_reintento_tardio_no_reinicia_si_otro_canal_ya_entrego(
    institucion, monkeypatch, jids_de_grupos
):
    _config(monkeypatch)
    _, d, dire, *_ = await _escenario(institucion)
    await _run(T0)
    (esc,) = await _esc(d.id)
    correo, wa = sorted(await _avisos_de(esc.id, dire.id), key=lambda a: a.canal)
    await _set(Aviso, correo.id, estado=EstadoAviso.enviado, enviado_at=T0)  # on time
    await _set(Aviso, wa.id, intentos=3)  # the other channel kept failing
    monkeypatch.setattr(dates, "ahora", lambda: T0 + 20 * H)
    async with SessionLocal() as s:
        await enviar_avisos(s, whatsapp=_wa(), smtp=SmtpFalso)
    assert (await _esc(d.id))[0].ultimo_aviso_at == T0
