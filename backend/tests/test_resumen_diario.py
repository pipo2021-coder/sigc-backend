from datetime import date, datetime

import pytest
from sqlalchemy import delete, false, select

from app.agents.detector.agent import PROMPT_VERSION as DETECTOR_VERSION
from app.core.db import SessionLocal
from app.models import Alerta, Propuesta
from app.models.alerta import NivelAlerta, TipoAlerta
from app.models.base import Rol
from app.models.propuesta import EstadoPropuesta
from app.services import resumen_diario as mod
from tests.test_reactivacion_propuesta import duena  # noqa: F401  (fixture)

LUNES = date(2026, 11, 2)  # a Monday


@pytest.fixture(autouse=True)
async def limpio(monkeypatch):
    monkeypatch.setattr(mod, "feriados", lambda: set())
    monkeypatch.setattr(mod, "hoy_la_paz", lambda: LUNES)

    async def borrar():
        async with SessionLocal() as s:
            await s.execute(delete(Alerta).where(Alerta.tipo == TipoAlerta.resumen_diario))
            await s.execute(delete(Propuesta).where(Propuesta.objeto_tipo == "caso_codice"))
            await s.commit()

    await borrar()
    yield
    await borrar()


async def _pendiente(referencia="Pliego X", **extra):
    async with SessionLocal() as s:
        s.add(
            Propuesta(
                agente="detector",
                objeto_tipo="caso_codice",
                version_prompt=DETECTOR_VERSION,
                justificacion="x",
                estado=EstadoPropuesta.requiere_revision,
                contenido={"nur": "N1", "referencia": referencia, **extra},
            )  # fmt: skip
        )
        await s.commit()


async def _armar(usuario):
    async with SessionLocal() as s:
        return await mod.armar(s, usuario)


async def _armada_el(u, cuando=datetime(2026, 11, 2, 12, tzinfo=mod.LA_PAZ)):
    """The test clock is fixed, the row's updated_at is real: pin it to the test's day."""
    from sqlalchemy import text

    async with SessionLocal() as s:
        await s.execute(
            text("UPDATE alerta SET updated_at = :c WHERE objeto_id = :i"), {"c": cuando, "i": u.id}
        )
        await s.commit()


async def _marcar(u):
    """A marker that only a re-arm clears (leida_por is reset on every re-arm)."""
    from sqlalchemy import update

    async with SessionLocal() as s:
        await s.execute(  # core UPDATE: the ORM onupdate would move updated_at to the real now
            update(Alerta)
            .where(Alerta.objeto_id == u.id, Alerta.tipo == TipoAlerta.resumen_diario)
            .values(leida_por=["m"], updated_at=datetime(2026, 11, 2, 12, tzinfo=mod.LA_PAZ))
        )
        await s.commit()


async def _intacta(u) -> bool:
    return (await _alerta_de(u)).leida_por == ["m"]


async def _generar():
    async with SessionLocal() as s:
        return await mod.generar(s)


async def test_digest_lists_only_own_institution(duena, make_user, institucion):  # noqa: F811
    await _pendiente("Pliego A")
    await _pendiente("Falta", falta_documento=True, deteccion={"organizacion": "Regantes"})
    propio = await make_user(Rol.analista, institucion_id=duena.id)
    d = await _armar(propio)
    assert d["revision_total"] >= 1 and "Pliego A" in str(d["revision_antiguas"] + [d])
    assert "Regantes" in [x["organizacion"] for x in d["documentos"]]
    assert "/validacion" in d["enlace"]
    # an analyst of another institution sees none of the ministry's proposals
    async with SessionLocal() as s:
        from app.models import Entidad
        from app.models.base import Alcance, Origen

        otra = Entidad(nombre="Otra inst", nivel=Alcance.nacional, origen=Origen.manual)
        s.add(otra)
        await s.commit()
    ajeno = await make_user(Rol.analista, institucion_id=otra.id)
    d = await _armar(ajeno)  # shared types (organizacion) left by other tests may show
    assert d is None or ("Pliego A" not in str(d) and not d["documentos"])


async def test_no_digest_when_nothing_pending(make_user, institucion, monkeypatch):
    async def nada(*a, **k):
        return False  # whatever other tests left behind belongs to nobody here

    async def bandeja_vacia(*a, **k):
        return [false()]

    monkeypatch.setattr(mod, "de_la_institucion", nada)
    monkeypatch.setattr(mod, "filtro_bandeja", bandeja_vacia)
    async with SessionLocal() as s:
        from app.models import Entidad
        from app.models.base import Alcance, Origen

        vacia = Entidad(nombre="Vacia", nivel=Alcance.nacional, origen=Origen.manual)
        s.add(vacia)
        await s.commit()
    u = await make_user(Rol.analista, institucion_id=vacia.id)
    assert await _armar(u) is None
    await _generar()
    async with SessionLocal() as s:
        assert await s.scalar(select(Alerta).where(Alerta.objeto_id == u.id)) is None


async def test_one_digest_per_day(duena, make_user):  # noqa: F811
    await _pendiente()
    u = await make_user(Rol.analista, institucion_id=duena.id)
    assert await _generar() >= 1
    await _armada_el(u)
    await _marcar(u)
    await _generar()
    assert await _intacta(u)  # armed today, not sent yet: nothing to re-arm
    async with SessionLocal() as s:
        a = await s.scalar(select(Alerta).where(Alerta.objeto_id == u.id))
        assert a.nivel == NivelAlerta.info and a.objeto_tipo == "usuario"
        a.enviada_at = datetime(2026, 11, 2, 8, 5, tzinfo=mod.LA_PAZ)
        await s.commit()
    await _marcar(u)
    await _generar()
    assert await _intacta(u)  # already sent today
    async with SessionLocal() as s:
        a = await s.scalar(select(Alerta).where(Alerta.objeto_id == u.id))
        a.enviada_at = datetime(2026, 10, 30, 8, 5, tzinfo=mod.LA_PAZ)
        await s.commit()
    await _generar()  # next business day: same row re-armed
    assert not await _intacta(u)
    async with SessionLocal() as s:
        filas = list(await s.scalars(select(Alerta).where(Alerta.objeto_id == u.id)))
        assert len(filas) == 1 and filas[0].enviada_at is None


async def test_mail_lists_the_digest(duena, make_user):  # noqa: F811
    from app.services import notificaciones

    await _pendiente("Pliego A")
    u = await make_user(Rol.analista, institucion_id=duena.id)
    async with SessionLocal() as s:
        a = Alerta(tipo=TipoAlerta.resumen_diario, nivel=NivelAlerta.info,
                   objeto_tipo="usuario", objeto_id=u.id)  # fmt: skip
        ctx = await notificaciones._contexto(s, a)
    m = notificaciones._mensaje(a, ctx, {"email": u.email, "nombre": u.nombre})
    cuerpo = m.get_content()
    assert "Pliego A" in cuerpo and "/validacion" in cuerpo


async def _otra_institucion(make_user, nombre="Ajena"):
    from app.models import Entidad
    from app.models.base import Alcance, Origen

    async with SessionLocal() as s:
        e = Entidad(nombre=nombre, nivel=Alcance.nacional, origen=Origen.manual)
        s.add(e)
        await s.commit()
    return await make_user(Rol.analista, institucion_id=e.id)


async def test_unknown_proposal_type_belongs_to_nobody(duena, make_user):  # noqa: F811
    async with SessionLocal() as s:
        s.add(
            Propuesta(
                agente="x",
                objeto_tipo="tipo_desconocido_t5",
                justificacion="x",
                estado=EstadoPropuesta.requiere_revision,
                contenido={"referencia": "Rara"},
            )  # fmt: skip
        )
        await s.commit()
    try:
        # shared types (organizacion) left by other tests may show, the unknown one never
        assert "Rara" not in str((await _armar(await _otra_institucion(make_user, "Ajena2"))) or "")
        propio = await make_user(Rol.analista, institucion_id=duena.id)
        assert "Rara" not in str((await _armar(propio)) or "")
    finally:
        async with SessionLocal() as s:
            await s.execute(delete(Propuesta).where(Propuesta.objeto_tipo == "tipo_desconocido_t5"))
            await s.commit()


async def _alerta_de(u):
    async with SessionLocal() as s:
        return await s.scalar(
            select(Alerta)
            .where(Alerta.objeto_id == u.id, Alerta.tipo == TipoAlerta.resumen_diario)
            .execution_options(populate_existing=True)
        )


async def test_stale_unsent_digest_is_rearmed_but_not_twice_a_day(duena, make_user):  # noqa: F811
    from sqlalchemy import text

    await _pendiente()
    u = await make_user(Rol.analista, institucion_id=duena.id)
    await _generar()
    async with SessionLocal() as s:  # yesterday's digest never went out; the data is stale
        await s.execute(
            text("UPDATE alerta SET updated_at = '2026-10-30 12:00+00', leida_por = '[\"x\"]', "
                 "destinatarios = '[]' WHERE objeto_id = :i"), {"i": u.id}
        )  # fmt: skip
        await s.commit()
    assert await _generar() >= 1
    a = await _alerta_de(u)
    assert a.leida_por == [] and a.destinatarios[0]["email"] == u.email
    await _armada_el(u)
    await _marcar(u)
    await _generar()
    assert await _intacta(u)  # armed today and still unsent: left alone


async def test_no_digest_on_weekend_or_holiday(duena, make_user, monkeypatch):  # noqa: F811
    await _pendiente()
    u = await make_user(Rol.analista, institucion_id=duena.id)
    monkeypatch.setattr(mod, "hoy_la_paz", lambda: date(2026, 11, 7))  # Saturday
    assert await _generar() == 0
    monkeypatch.setattr(mod, "hoy_la_paz", lambda: LUNES)
    monkeypatch.setattr(mod, "feriados", lambda: {LUNES})
    assert await _generar() == 0
    assert await _alerta_de(u) is None


async def test_nothing_left_at_send_time_means_no_mail(duena, make_user):  # noqa: F811
    from app.services import notificaciones

    u = await make_user(Rol.analista, institucion_id=duena.id)
    async with SessionLocal() as s:
        a = Alerta(tipo=TipoAlerta.resumen_diario, nivel=NivelAlerta.info,
                   objeto_tipo="usuario", objeto_id=u.id)  # fmt: skip
        # nothing pending for this user (strict filter hides other leftovers only if none match)
        s.add(a)
        await s.commit()
        orig = mod.armar

        async def vacio(*_):
            return None

        mod.armar = vacio
        try:
            assert await notificaciones._contexto(s, a) is None  # the mailer closes it unsent
        finally:
            mod.armar = orig


async def test_critical_alerts_block_appears(duena, make_user):  # noqa: F811
    import uuid

    u = await make_user(Rol.analista, institucion_id=duena.id)
    oid = uuid.uuid4()
    async with SessionLocal() as s:
        s.add(
            Alerta(tipo=TipoAlerta.riesgo_alto, nivel=NivelAlerta.critica, objeto_tipo="caso",
                   objeto_id=oid, destinatarios=[{"usuario_id": str(u.id)}])
        )  # fmt: skip
        await s.commit()
    try:
        d = await _armar(u)
        assert len(d["criticas"]) == 1
        assert "Alertas críticas abiertas: 1" in mod.texto(d)
    finally:
        async with SessionLocal() as s:
            await s.execute(delete(Alerta).where(Alerta.objeto_id == oid))
            await s.commit()


async def test_simulation_digests_query_and_marking(duena, make_user):  # noqa: F811
    import uuid

    from scripts import simulacion

    await _pendiente("Pliego S")
    u = await make_user(Rol.analista, institucion_id=duena.id)
    await _generar()
    oid = uuid.uuid4()
    async with SessionLocal() as s:
        s.add(Alerta(tipo=TipoAlerta.riesgo_alto, nivel=NivelAlerta.advertencia,
                     objeto_tipo="caso", objeto_id=oid))  # fmt: skip
        await s.commit()
    try:
        async with SessionLocal() as s:
            digests = await simulacion._digests(s)
            assert any(d["analista"] == u.nombre and "Propuestas por validar" in d["texto"]
                       for d in digests)  # fmt: skip
            antes = await simulacion._foto(s)  # the digest and the other alert pre-exist
            await simulacion._dar_por_enviados(s, antes)
            await s.commit()
        assert (await _alerta_de(u)).enviada_at is not None
        async with SessionLocal() as s:
            otra = await s.scalar(select(Alerta).where(Alerta.objeto_id == oid))
            assert otra.enviada_at is None  # not new, not a digest: untouched
    finally:
        async with SessionLocal() as s:
            await s.execute(delete(Alerta).where(Alerta.objeto_id == oid))
            await s.commit()


async def test_digest_holds_what_the_inbox_shows(duena, make_user, monkeypatch):  # noqa: F811
    monkeypatch.setattr(mod, "MAX_ANTIGUAS", 10_000)  # rows left by other tests: list them all

    def propuesta(tipo, version, referencia):
        return Propuesta(
            agente="detector", objeto_tipo=tipo, version_prompt=version, justificacion="x",
            estado=EstadoPropuesta.requiere_revision, contenido={"referencia": referencia},
        )  # fmt: skip

    filas = [
        propuesta("caso_codice", "prompt_v0", "Vieja T2"),  # superseded prompt version
        propuesta("filtro_detector", None, "Filtro T2"),  # admin-only
        propuesta("organizacion", DETECTOR_VERSION, "Org T2"),  # shared type
    ]
    async with SessionLocal() as s:
        s.add_all(filas)
        await s.commit()
    try:
        d = str(await _armar(await make_user(Rol.analista, institucion_id=duena.id)))
        assert "Org T2" in d
        assert "Vieja T2" not in d and "Filtro T2" not in d
    finally:
        async with SessionLocal() as s:
            await s.execute(delete(Propuesta).where(Propuesta.id.in_([f.id for f in filas])))
            await s.commit()
