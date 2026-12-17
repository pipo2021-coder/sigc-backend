import uuid
from datetime import date, datetime, timedelta

import pytest
from sqlalchemy import select

from app.core.config import settings
from app.core.dates import LA_PAZ
from app.core.db import SessionLocal
from app.models import (
    Alerta,
    Cargo,
    Caso,
    CasoActor,
    Demanda,
    Entidad,
    Escalamiento,
    Evento,
    Municipio,
    Organizacion,
    Respuesta,
    Usuario,
)
from app.models.alerta import TipoAlerta
from app.models.base import Alcance, Origen, Rol
from app.models.caso import RolActor, TipoOrigen
from app.models.escalamiento import MotivoEscalamiento
from app.services.asignacion import feriados, restar_dias_habiles
from app.services.avisos import componer_aviso
from tests.conftest import codigo_caso

HOY = date(2026, 10, 28)


def _correo(avisos):
    """WhatsApp goes to groups (own rows); these tests look at the person's e-mail aviso."""
    return [a for a in avisos if a.canal == "email"]


async def _base(
    s,
    motivo=MotivoEscalamiento.plazo_vencido,
    texto="Asfaltado del camino",
    caso_id=None,
    **cargo_kw,
):
    inst = Entidad(nombre="Inst", nivel=Alcance.nacional, origen=Origen.manual)
    s.add(inst)
    await s.flush()
    muni = (await s.execute(select(Municipio).limit(1))).scalar_one()
    caso = Caso(
        id=caso_id or uuid.uuid4(),
        codigo=codigo_caso(),
        tipo_origen=TipoOrigen.acuerdo,
        titulo="Caso",
        estado="acuerdo",
        alcance=Alcance.nacional,
        institucion_propietaria_id=inst.id,
        municipio_ine=muni.codigo_ine,
        origen=Origen.manual,
    )
    org = Organizacion(nombre_normalizado="Federación de Regantes", origen=Origen.manual)
    s.add_all([caso, org])
    await s.flush()
    s.add(CasoActor(caso_id=caso.id, organizacion_id=org.id, rol=RolActor.demandante))
    d = Demanda(
        caso_id=caso.id, numero=1, texto=texto, plazo=HOY - timedelta(days=12), origen=Origen.manual
    )
    s.add(d)
    vice = Cargo(nombre="Vice de Recursos", nivel="viceministerio", institucion_id=inst.id)
    s.add(vice)
    await s.flush()
    dire = Cargo(
        nombre="Dir de Riego", nivel="direccion", institucion_id=inst.id, superior_id=vice.id,
        email="riego@x.bo",  # reachable: a cargo with no channel is not blamed (B3-04)
    )  # fmt: skip
    for k, v in cargo_kw.items():
        setattr(vice, k, v)
    s.add(dire)
    await s.flush()
    esc = Escalamiento(
        caso_id=caso.id,
        objeto_tipo="demanda",
        objeto_id=d.id,
        motivo=motivo,
        escalon=1,
        cargo_id=vice.id,
        iniciado_at=HOY,
        avisados=[str(dire.id)],
    )
    s.add(esc)
    await s.flush()
    return inst, caso, d, vice, esc, muni


@pytest.fixture(autouse=True)
def _correo_en_servicio(monkeypatch):
    monkeypatch.setattr(settings, "smtp_host", "smtp.test")


async def test_texto_plazo_vencido(jids_de_grupos):
    async with SessionLocal() as s:
        _, caso, _, vice, esc, muni = await _base(s, whatsapp="+59171234567", email="vice@x.bo")
        avisos = await componer_aviso(s, esc, vice, "escalamiento", hoy=HOY)
        wa = next(a for a in avisos if a.canal == "whatsapp")
        assert 'Pliego "Asfaltado del camino" sin respuesta hace 12 días' in wa.texto
        assert "Organización: Federación de Regantes" in wa.texto
        assert f"Municipio: {muni.nombre}" in wa.texto
        assert "Le llega porque Dir de Riego no actuó en 1 días hábiles" in wa.texto
        assert f"Ver caso: {settings.sigc_url}/casos/{caso.id}" in wa.texto
        assert "71234567" not in wa.texto
        assert wa.destino == "autoridades" and wa.cargo_id == vice.id  # a group key, not a phone


async def test_antecedentes_ordenados_y_max_5():
    async with SessionLocal() as s:
        _, caso, _, vice, esc, _ = await _base(s, email="v@x.bo")
        for n in range(2, 9):  # 7 overdue demands, ages 20..80 days
            s.add(
                Demanda(
                    caso_id=caso.id,
                    numero=n,
                    texto=f"Otra {n}",
                    plazo=HOY - timedelta(days=n * 10),
                    origen=Origen.manual,
                )
            )
        await s.flush()
        (aviso,) = _correo(await componer_aviso(s, esc, vice, "escalamiento", hoy=HOY))
        lineas = aviso.texto.split("Antecedentes:")[1].split("Ver caso")[0].strip().splitlines()
        assert len(lineas) == 5
        edades = [int(ln.split("hace ")[1].split(" ")[0]) for ln in lineas]
        assert edades == sorted(edades, reverse=True) and edades[0] == 80


async def test_evento_va_primero():
    async with SessionLocal() as s:
        _, caso, _, vice, esc, muni = await _base(
            s, MotivoEscalamiento.evento_medios, email="v@x.bo"
        )
        ev = Evento(
            caso_id=caso.id,
            tipo_evento_id="bloqueo",
            estado="activo",
            municipio_ine=muni.codigo_ine,
            fuentes=["Periódico Local"],
            origen=Origen.manual,
        )
        s.add(ev)
        await s.flush()
        (aviso,) = _correo(await componer_aviso(s, esc, vice, "escalamiento", evento=ev, hoy=HOY))
        assert f"en {muni.nombre}" in aviso.texto.splitlines()[0]  # the fact first (B3-16)
        assert aviso.texto.splitlines()[1] == "Fuente: Periódico Local"


async def _alertas_sin_contacto(s, cargo_id):
    return (
        await s.scalars(
            select(Alerta).where(
                Alerta.objeto_id == cargo_id, Alerta.tipo == TipoAlerta.sin_whatsapp
            )
        )
    ).all()


async def _admin(s, inst):
    s.add(
        Usuario(
            email=f"a{uuid.uuid4().hex[:6]}@x.bo", nombre="Admin", rol=Rol.admin,
            institucion_id=inst.id,
        )
    )  # fmt: skip
    await s.flush()


async def test_cargo_con_correo_va_por_correo_sin_alerta(jids_de_grupos):
    """E-mail is the ministry's channel (2026-10-29): no phone is not a gap to report."""
    async with SessionLocal() as s:
        inst, _, _, vice, esc, _ = await _base(s, email="v@x.bo")
        await _admin(s, inst)
        avisos = await componer_aviso(s, esc, vice, "escalamiento", hoy=HOY)
        assert [a.canal for a in avisos] == ["email", "whatsapp", "whatsapp"] and avisos[0].asunto
        assert await _alertas_sin_contacto(s, vice.id) == []


async def test_cargo_sin_contacto_alerta_una_vez():
    async with SessionLocal() as s:
        inst, _, _, vice, esc, _ = await _base(s, email=None)
        await _admin(s, inst)
        assert _correo(await componer_aviso(s, esc, vice, "escalamiento", hoy=HOY)) == []
        await componer_aviso(s, esc, vice, "escalamiento", hoy=HOY)  # no second alert
        alertas = await _alertas_sin_contacto(s, vice.id)
        assert len(alertas) == 1 and len(alertas[0].destinatarios) == 1


async def test_no_filtra_contactos():
    async with SessionLocal() as s:
        _, _, _, vice, esc, _ = await _base(
            s, texto="Llamar a Juan al 71234567", whatsapp="+59170000000", email="v@x.bo"
        )
        (aviso,) = _correo(await componer_aviso(s, esc, vice, "escalamiento", hoy=HOY))
        assert "71234567" not in aviso.texto and "[contacto omitido]" in aviso.texto


async def test_aviso_drops_a_labelled_ci():  # B2-01: notices reach people without ver_contactos
    async with SessionLocal() as s:
        _, _, _, vice, esc, _ = await _base(
            s, texto="Dirigente Juan, CI 8567890 LP", whatsapp="+59170000000", email="v@x.bo"
        )
        (aviso,) = _correo(await componer_aviso(s, esc, vice, "escalamiento", hoy=HOY))
        assert "8567890" not in aviso.texto and "[contacto omitido]" in aviso.texto


async def test_enlace_no_se_corrompe():
    async with SessionLocal() as s:
        cid = uuid.UUID("71234567-0000-4000-8000-000000000000")
        _, caso, _, vice, esc, _ = await _base(s, caso_id=cid, email="v@x.bo")
        (aviso,) = _correo(await componer_aviso(s, esc, vice, "escalamiento", hoy=HOY))
        assert f"Ver caso: {settings.sigc_url}/casos/{cid}" in aviso.texto


async def test_cierre():
    async with SessionLocal() as s:
        _, _, _, vice, esc, _ = await _base(s, email="v@x.bo")
        (aviso,) = _correo(await componer_aviso(s, esc, vice, "cierre", hoy=HOY))
        assert aviso.texto.startswith('Resuelto: Pliego "Asfaltado del camino"')
        assert "Le llega porque" not in aviso.texto and "Ver caso:" in aviso.texto


async def test_atendido():
    async with SessionLocal() as s:
        _, _, _, vice, esc, _ = await _base(s, email="v@x.bo")
        (aviso,) = _correo(await componer_aviso(s, esc, vice, "atendido", hoy=HOY))
        assert aviso.texto.startswith('Se registró una acción sobre el caso: Pliego "Asfaltado')
        assert "Vice de Recursos" not in aviso.texto.split("\n")[0]
        assert "Le llega porque" not in aviso.texto


async def test_respuesta_no_duplica_antecedente():
    async with SessionLocal() as s:
        _, caso, d, vice, esc, _ = await _base(s, email="v@x.bo")
        r = Respuesta(demanda_id=d.id, origen=Origen.manual)
        s.add(r)
        await s.flush()
        esc.objeto_tipo, esc.objeto_id = "respuesta", r.id
        esc.motivo = MotivoEscalamiento.respuesta_incompleta
        await s.flush()
        (aviso,) = _correo(await componer_aviso(s, esc, vice, "escalamiento", hoy=HOY))
        assert aviso.texto.count("Asfaltado del camino") == 1
        assert "Antecedentes:" not in aviso.texto


def _hace_habiles(n: int) -> date:
    return restar_dias_habiles(HOY, n, feriados())


def _a_las_9(d: date) -> datetime:
    return datetime(d.year, d.month, d.day, 9, tzinfo=LA_PAZ)


async def test_recordatorio_lists_every_point_and_the_gabinete_line():
    async with SessionLocal() as s:
        _, caso, d1, vice, esc1, _ = await _base(s, email="v@x.bo")
        d1.plazo = _hace_habiles(10)
        d2 = Demanda(
            caso_id=caso.id,
            numero=2,
            texto="Puente",
            plazo=_hace_habiles(3),
            origen=Origen.manual,
        )
        s.add(d2)
        await s.flush()
        esc2 = Escalamiento(
            caso_id=caso.id,
            objeto_tipo="demanda",
            objeto_id=d2.id,
            motivo=MotivoEscalamiento.plazo_vencido,
            escalon=1,
            cargo_id=vice.id,
            iniciado_at=_a_las_9(HOY),
            tope_desde=_a_las_9(_hace_habiles(2)),
        )
        esc1.tope_desde = _a_las_9(_hace_habiles(5))
        s.add(esc2)
        await s.flush()
        avisos = await componer_aviso(s, esc1, vice, "recordatorio", hoy=HOY, otros=[esc2])
        t = avisos[0].texto
        assert t.startswith("Recordatorio: sin respuesta\n")
        assert t.count("Punto ") == 2
        assert "sin respuesta hace 10 días hábiles" in t and "hace 3 días hábiles" in t
        # The oldest tope_desde among the listed points drives the Gabinete line.
        assert "Jefatura de Gabinete avisada desde" in t and "(hace 5 días hábiles)" in t
        assert "Qué hacer: la unidad responsable debe registrar la respuesta" in t
        assert "Organización:" not in t and "Municipio:" not in t
        assert f"Ver caso: {settings.sigc_url}/casos/{caso.id}" in t
        assert avisos[0].asunto.startswith("SIGC - Recordatorio")


async def test_recordatorio_blocks_for_incomplete_response_and_commitment():
    async with SessionLocal() as s:
        _, caso, d, vice, esc, _ = await _base(
            s, MotivoEscalamiento.respuesta_incompleta, email="v@x.bo"
        )
        esc.iniciado_at = _a_las_9(date(2026, 10, 20))
        esc.tope_desde = _a_las_9(_hace_habiles(1))
        r = Respuesta(demanda_id=d.id, origen=Origen.manual)
        s.add(r)
        await s.flush()
        esc.objeto_tipo, esc.objeto_id = "respuesta", r.id
        (aviso,) = _correo(await componer_aviso(s, esc, vice, "recordatorio", hoy=HOY))
        assert "respuesta incompleta desde 20/10/2026" in aviso.texto
        assert "(hace 1 día hábil)" in aviso.texto


async def test_recordatorio_goes_to_enlace_only(jids_de_grupos):
    async with SessionLocal() as s:
        _, _, _, vice, esc, _ = await _base(s, whatsapp="+59171234567", enlace_email="enlace@x.bo")
        avisos = await componer_aviso(s, esc, vice, "recordatorio", hoy=HOY, al_enlace=True)
        assert [(a.canal, a.destino) for a in avisos] == [
            ("email", "enlace@x.bo"),
            ("whatsapp", "autoridades"),
            ("whatsapp", "analistas"),
        ]
        assert avisos[0].cargo_id == vice.id


async def test_recordatorio_without_enlace_uses_the_cargo_contacts(jids_de_grupos):
    async with SessionLocal() as s:
        _, _, _, vice, esc, _ = await _base(s, whatsapp="+59171234567", email="v@x.bo")
        avisos = await componer_aviso(s, esc, vice, "recordatorio", hoy=HOY, al_enlace=True)
        assert sorted(a.canal for a in avisos) == ["email", "whatsapp", "whatsapp"]
