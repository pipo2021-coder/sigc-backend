from datetime import UTC, datetime

from sqlalchemy import func, select

from app.core.config import settings
from app.core.db import SessionLocal
from app.models import Acuerdo, Auditoria, Aviso, Cargo, Caso, Compromiso, Escalamiento
from app.models.base import Origen, Rol
from app.models.demanda import EstadoCompromiso
from app.models.escalamiento import MotivoEscalamiento
from app.services import escalamiento as svc
from app.services.avisos import componer_aviso
from tests.conftest import login
from tests.test_reactivacion import _inc, _reactivar, _seguimiento, _vigilante

MOTIVO = MotivoEscalamiento.compromiso_incumplido


async def _escalera(institucion):
    async with SessionLocal() as s:
        s.add(Cargo(nombre="Vice", nivel="viceministerio", institucion_id=institucion.id,
                    activo=True, por_defecto=True, email="vice-ci@x.bo"))  # fmt: skip
        await s.commit()


async def _escs(item_id) -> list[Escalamiento]:
    async with SessionLocal() as s:
        return list(await s.scalars(select(Escalamiento).where(Escalamiento.objeto_id == item_id)))


async def _incumplir(client, caso_id, compromiso):
    seg = await _seguimiento(client, caso_id)
    r = await _reactivar(client, caso_id, [_inc("compromiso", compromiso)], seguimiento_id=seg)
    assert r.status_code == 200, r.text


async def test_failed_commitment_opens_one_escalation_and_fulfilment_resolves_it(
    client, institucion, make_user
):
    await _escalera(institucion)
    caso, _, compromiso, *_ = await _vigilante(institucion)
    await login(client, (await make_user(Rol.analista)).email)
    await _incumplir(client, caso.id, compromiso)
    (esc,) = await _escs(compromiso.id)
    assert esc.motivo == MOTIVO and esc.escalon == 0 and esc.objeto_tipo == "compromiso"
    assert esc.resuelto_at is None

    # Realistic path: fulfilled and back in vigilancia before the hourly pass resolved the
    # escalation, then failed again: the still-open one is not duplicated.
    async with SessionLocal() as s:
        (await s.get(Caso, caso.id)).estado = "vigilancia"
        (await s.get(Compromiso, compromiso.id)).estado = EstadoCompromiso.cumplido
        await s.commit()
    await _incumplir(client, caso.id, compromiso)
    assert len(await _escs(compromiso.id)) == 1

    async with SessionLocal() as s:
        await svc.run(s, datetime.now(UTC))
    assert (await _escs(compromiso.id))[0].resuelto_at is None  # still failed: stays open
    async with SessionLocal() as s:
        (await s.get(Compromiso, compromiso.id)).estado = EstadoCompromiso.cumplido
        await s.commit()
    async with SessionLocal() as s:
        await svc.run(s, datetime.now(UTC))
    assert (await _escs(compromiso.id))[0].resuelto_at is not None


async def test_nothing_opens_while_escalation_is_off(client, institucion, make_user, monkeypatch):
    await _escalera(institucion)
    monkeypatch.setattr(settings, "escalamiento_desde", None)
    caso, _, compromiso, *_ = await _vigilante(institucion)
    await login(client, (await make_user(Rol.analista)).email)
    await _incumplir(client, caso.id, compromiso)
    assert await _escs(compromiso.id) == []


async def test_aviso_names_the_failed_commitment_reason_and_date(client, institucion, make_user):
    await _escalera(institucion)
    caso, _, compromiso, *_ = await _vigilante(institucion)
    await login(client, (await make_user(Rol.analista)).email)
    await _incumplir(client, caso.id, compromiso)
    (esc,) = await _escs(compromiso.id)
    async with SessionLocal() as s:
        fecha = (await s.scalar(
            select(Auditoria.fecha).where(
                Auditoria.accion == "incumplir",
                Auditoria.despues["objeto_id"].astext == str(compromiso.id),
            )
        ))  # fmt: skip
        cargo = await s.get(Cargo, esc.cargo_id)
        avisos = await componer_aviso(s, esc, cargo, "escalamiento", hoy=fecha.date())
        texto = "\n".join(a.texto for a in avisos)
    assert "compromiso incumplido (No se ejecutó), registrado" in texto
    assert "sin respuesta hace" not in texto


async def _otro_compromiso(caso_id, texto="Otro compromiso"):
    async with SessionLocal() as s:
        base = await s.get(Compromiso, (await s.scalar(
            select(Compromiso.id).join(Acuerdo).where(Acuerdo.caso_id == caso_id)
        )))  # fmt: skip
        k = Compromiso(acuerdo_id=base.acuerdo_id, texto=texto, origen=Origen.manual,
                       estado=EstadoCompromiso.cumplido,
                       entidad_responsable_id=base.entidad_responsable_id,
                       asignado_at=base.asignado_at)  # fmt: skip
        s.add(k)
        await s.commit()
        return k


async def test_each_commitment_aviso_names_its_own_reason(client, institucion, make_user):
    await _escalera(institucion)
    caso, _, k1, *_ = await _vigilante(institucion)
    k2 = await _otro_compromiso(caso.id)
    await login(client, (await make_user(Rol.analista)).email)
    seg = await _seguimiento(client, caso.id)
    r = await _reactivar(
        client, caso.id,
        [_inc("compromiso", k1, "no_ejecutado"), _inc("compromiso", k2, "ejecutado_en_parte")],
        seguimiento_id=seg,
    )  # fmt: skip
    assert r.status_code == 200, r.text
    async with SessionLocal() as s:
        textos = {}
        for k in (k1, k2):
            (esc,) = await _escs(k.id)
            cargo = await s.get(Cargo, esc.cargo_id)
            av = await componer_aviso(s, esc, cargo, "escalamiento", hoy=datetime.now(UTC).date())
            textos[k.id] = "\n".join(a.texto for a in av)
    assert "(No se ejecutó)" in textos[k1.id] and "(No se ejecutó)" not in textos[k2.id]
    assert "(Se ejecutó en parte)" in textos[k2.id] and "en parte" not in textos[k1.id]


async def test_an_escalation_failure_does_not_undo_the_reactivation(
    client, institucion, make_user, monkeypatch
):
    await _escalera(institucion)

    async def boom(*a, **kw):
        raise RuntimeError("boom")

    monkeypatch.setattr(svc, "abrir", boom)
    caso, _, k, *_ = await _vigilante(institucion)
    await login(client, (await make_user(Rol.analista)).email)
    await _incumplir(client, caso.id, k)
    async with SessionLocal() as s:
        assert (await s.get(Compromiso, k.id)).estado == EstadoCompromiso.incumplido
        assert (await s.get(Caso, caso.id)).estado == "en_atencion"
    assert await _escs(k.id) == []


async def _previa(k, caso_id, institucion, escalon=1, tope=False):
    """An open 'sin confirmar' escalation that already climbed to the default vice."""
    async with SessionLocal() as s:
        vice = await s.scalar(
            select(Cargo).where(Cargo.institucion_id == institucion.id, Cargo.por_defecto)
        )
        mini = Cargo(nombre="Min", nivel="ministro", institucion_id=institucion.id, activo=True,
                     email="min-ci@x.bo")  # fmt: skip
        s.add(mini)
        await s.flush()
        hace = datetime(2026, 10, 1, tzinfo=UTC)
        e = Escalamiento(
            caso_id=caso_id, objeto_tipo="compromiso", objeto_id=k.id,
            motivo=MotivoEscalamiento.compromiso_sin_confirmar, escalon=escalon,
            cargo_id=vice.id, iniciado_at=hace, ultimo_aviso_at=hace,
            avisados=[str(vice.id)], tope_desde=hace if tope else None,
        )  # fmt: skip
        s.add(e)
        await s.commit()
        return e, vice


async def test_incumplido_inherits_the_position_of_an_open_unconfirmed_one(
    client, institucion, make_user
):
    await _escalera(institucion)
    caso, _, k, *_ = await _vigilante(institucion)
    previa, vice = await _previa(k, caso.id, institucion, escalon=2, tope=True)
    await login(client, (await make_user(Rol.analista)).email)
    await _incumplir(client, caso.id, k)
    escs = {e.motivo: e for e in await _escs(k.id)}
    viejo, nuevo = escs[MotivoEscalamiento.compromiso_sin_confirmar], escs[MOTIVO]
    assert viejo.resuelto_at is not None and nuevo.resuelto_at is None
    assert (nuevo.escalon, nuevo.cargo_id, nuevo.avisados) == (2, vice.id, [str(vice.id)])
    assert nuevo.tope_desde == previa.tope_desde and nuevo.ultimo_aviso_at == previa.ultimo_aviso_at
    async with SessionLocal() as s:
        tipos = list(await s.scalars(select(Aviso.asunto).where(
            Aviso.escalamiento_id.in_([viejo.id, nuevo.id]), Aviso.canal == "email")))  # fmt: skip
        nuevos = await s.scalar(select(func.count()).where(
            Aviso.escalamiento_id == nuevo.id, Aviso.canal == "email"))  # fmt: skip
    assert not any("esuelto" in t or "ierre" in t for t in tipos)  # no closing aviso
    assert nuevos == 1  # notified once, at its current cargo


async def test_incumplido_without_a_previous_escalation_starts_at_rung_0(
    client, institucion, make_user
):
    await _escalera(institucion)
    caso, _, k, *_ = await _vigilante(institucion)
    await login(client, (await make_user(Rol.analista)).email)
    await _incumplir(client, caso.id, k)
    (esc,) = await _escs(k.id)
    assert esc.escalon == 0 and esc.tope_desde is None
