import itertools
import json
import uuid

import pytest
from sqlalchemy import select, text

from app.core.config import settings
from app.core.db import SessionLocal
from app.models import Alerta, Caso, Evento, MuestraRevision, Propuesta
from app.models.abc import ReporteAbc
from app.models.alerta import TipoAlerta
from app.models.base import Origen, Rol
from app.models.propuesta import EstadoPropuesta
from app.services import abc, aprobacion_automatica
from app.services.medios import AplicarError
from app.services.notificaciones import enviar_pendientes
from tests.conftest import SmtpFalso, codigo_caso, login
from tests.test_abc_cruce import (
    AHORA,
    KM,
    LUEGO,
    _bloqueo,
    _evento,
    _get,
    _http,
    _reporte,
)

pytestmark = pytest.mark.usefixtures("sin_aplicacion_automatica")  # analyst-review tests
INTENTAR = aprobacion_automatica.intentar  # the real one, before the marker switches it off

_n = itertools.count(1)


@pytest.fixture
async def mundo(tmp_path):
    """A place and route of its own per test: the shared DB keeps other tests' blockades."""
    from app.services.red_vial import cargar_red_vial  # noqa: PLC0415

    k = next(_n)
    async with SessionLocal() as s:
        ine, lon, lat = (
            await s.execute(
                text(
                    "SELECT codigo_ine, ST_X(ST_PointOnSurface(geom)), "
                    "ST_Y(ST_PointOnSurface(geom)) FROM municipio WHERE geom IS NOT NULL "
                    "ORDER BY codigo_ine OFFSET :k LIMIT 1"
                ),
                {"k": 20 + k},
            )
        ).one()
        ruta = 990300 + k
        f = {
            "type": "Feature",
            "properties": {
                "RUTA": ruta, "Tramo": "TX", "De": "Alfa", "A": "Beta", "DEPTO": "Oruro",
                "LONGITUD": 10.0,
            },
            "geometry": {
                "type": "LineString",
                "coordinates": [[lon - 5 * KM, lat], [lon + 5 * KM, lat]],
            },
        }  # fmt: skip
        p = tmp_path / "red.geojson"
        p.write_text(json.dumps({"type": "FeatureCollection", "features": [f]}))
        await cargar_red_vial(s, json.loads(p.read_text()), p.parent)
        await s.commit()
    return {"ine": ine, "lon": lon, "lat": lat, "ruta": ruta}


@pytest.fixture
def duena(institucion, monkeypatch):
    monkeypatch.setattr(settings, "admin_institucion", institucion.nombre)
    return institucion


async def _run(eventos, ahora_=AHORA, **kw):
    async with SessionLocal() as s:
        return await abc.leer(s, _http(eventos, **kw), ahora_)


async def _liberar(eventos):
    await _run(eventos)
    return await _run(eventos, LUEGO)


async def _propuestas(id_registro):
    r = await _reporte(id_registro)
    async with SessionLocal() as s:
        return list(
            await s.scalars(
                select(Propuesta).where(
                    Propuesta.objeto_tipo == "bloqueo_abc",
                    Propuesta.contenido["reporte_id"].astext == str(r.id),
                )
            )
        )


async def _alertas(propuesta_id):
    async with SessionLocal() as s:
        return list(
            await s.scalars(
                select(Alerta).where(
                    Alerta.objeto_id == propuesta_id, Alerta.tipo == TipoAlerta.bloqueo_abc
                )
            )
        )


async def _aprobar(p, usuario, correccion=None):
    async with SessionLocal() as s:
        p = await s.get(Propuesta, p.id)
        await abc.aplicar(s, p, usuario, correccion)
        await s.commit()


async def _con_propuesta(mundo, duena, make_user, **kw):
    u = await make_user(Rol.analista)
    ev = _evento(mundo, **kw)
    await _run([ev])
    (p,) = await _propuestas(ev["id_registro"])
    return u, ev, p


async def test_unmatched_report_creates_one_proposal_and_alert(mundo, duena, make_user):
    u = await make_user(Rol.analista)
    ev = _evento(mundo)
    out = await _run([ev])
    assert out["propuestos"] >= 1
    (p,) = await _propuestas(ev["id_registro"])
    assert p.agente == "abc" and p.estado == EstadoPropuesta.pendiente
    c = p.contenido
    assert c["institucion_id"] == str(duena.id) and c["id_registro"] == ev["id_registro"]
    assert c["evento"]["tipo_evento"] == "bloqueo" and c["evento"]["estado"] == "activo"
    assert (
        c["evento"]["ruta"] == str(mundo["ruta"]) and c["evento"]["municipio_ine"] == mundo["ine"]
    )
    assert c["tramo"] == "A – B"
    assert c["resumen"] == f"Bloqueo reportado por la ABC en Ruta {mundo['ruta']}, A – B"
    (al,) = await _alertas(p.id)
    assert str(u.id) in [d["usuario_id"] for d in al.destinatarios]
    await _run([ev])  # second run: still one of each
    assert len(await _propuestas(ev["id_registro"])) == 1
    assert len(await _alertas(p.id)) == 1


async def test_pending_proposal_discarded_when_a_blockade_later_matches(mundo, duena, make_user):
    _, ev, p = await _con_propuesta(mundo, duena, make_user)
    async with SessionLocal() as s:
        b = await _bloqueo(s, duena, mundo, dlon_km=2, ruta=mundo["ruta"])
        await s.commit()
        bid = b.id
    await _run([ev])
    assert (await _get(Propuesta, p.id)).estado == EstadoPropuesta.rechazada
    assert "coincide" in (await _get(Propuesta, p.id)).motivo
    assert (await _get(Evento, bid)).confirmado_abc_at is not None
    assert str(bid) in (await _reporte(ev["id_registro"])).evento_ids


async def test_discarded_proposal_leaves_no_open_sample(mundo, duena, make_user):
    """A failed proposal sits in the sample; once rejected here nothing is left to decide."""
    _, ev, p = await _con_propuesta(mundo, duena, make_user)
    async with SessionLocal() as s:
        s.add(MuestraRevision(propuesta_id=p.id))
        await _bloqueo(s, duena, mundo, dlon_km=2, ruta=mundo["ruta"])
        await s.commit()
    await _run([ev])
    assert (await _get(Propuesta, p.id)).estado == EstadoPropuesta.rechazada
    assert await _get(MuestraRevision, p.id) is None


async def test_approve_creates_confirmed_blockade(mundo, duena, make_user):
    u, ev, p = await _con_propuesta(mundo, duena, make_user)
    await _aprobar(p, u)
    r = await _reporte(ev["id_registro"])
    (eid,) = r.evento_ids
    e = await _get(Evento, uuid.UUID(eid))
    assert e.origen == Origen.abc and e.calidad.value == "validado"
    assert e.confirmado_abc_at is not None and abc.FUENTE in e.fuentes
    assert e.estado == "activo" and e.institucion_id == duena.id
    assert e.geom is not None and e.ruta == str(mundo["ruta"]) and e.km_tramo is not None


async def test_approve_after_report_liberated_creates_lifted(mundo, duena, make_user):
    u, ev, p = await _con_propuesta(mundo, duena, make_user)
    await _liberar([_evento(mundo, lat=-1.0, lon=-1.0)])  # `ev` vanished: liberated
    r = await _reporte(ev["id_registro"])
    assert r.liberado_at is not None
    await _aprobar(p, u)
    (eid,) = (await _reporte(ev["id_registro"])).evento_ids
    e = await _get(Evento, uuid.UUID(eid))
    assert e.estado == "levantado" and e.fin == r.liberado_at


async def test_correction_sets_case_and_municipio(mundo, duena, make_user):
    u, ev, p = await _con_propuesta(mundo, duena, make_user)
    async with SessionLocal() as s:
        caso = Caso(
            codigo=codigo_caso(), titulo="Caso ABC", estado="conflicto",
            tipo_origen="conflicto", alcance="municipal", origen=Origen.manual,
            institucion_propietaria_id=duena.id,
        )  # fmt: skip
        s.add(caso)
        await s.commit()
        cid = caso.id
    await _aprobar(p, u, {"caso_id": str(cid), "estado": "intermitente"})
    (eid,) = (await _reporte(ev["id_registro"])).evento_ids
    e = await _get(Evento, uuid.UUID(eid))
    assert e.caso_id == cid and e.estado == "intermitente"


async def test_correction_can_create_case(mundo, duena, make_user):
    u, ev, p = await _con_propuesta(mundo, duena, make_user)
    await _aprobar(p, u, {"crear_caso": True})
    (eid,) = (await _reporte(ev["id_registro"])).evento_ids
    e = await _get(Evento, uuid.UUID(eid))
    caso = await _get(Caso, e.caso_id)
    assert caso.institucion_propietaria_id == duena.id and caso.municipio_ine == mundo["ine"]


async def _con_levantamiento(mundo, duena, make_user):
    u = await make_user(Rol.analista)
    async with SessionLocal() as s:
        b = await _bloqueo(s, duena, mundo, dlon_km=1, ruta=mundo["ruta"])
        await s.commit()
        bid = b.id
    ev = _evento(mundo)
    await _run([ev])
    await _liberar([_evento(mundo, lat=-1.0, lon=-1.0)])  # liberated: lift proposed
    async with SessionLocal() as s:
        ps = list(
            await s.scalars(
                select(Propuesta).where(
                    Propuesta.objeto_tipo == "levantamiento_abc", Propuesta.objeto_id == bid
                )
            )
        )
    return u, bid, ps


async def test_lift_proposal_approved_lifts(mundo, duena, make_user):
    u, bid, ps = await _con_levantamiento(mundo, duena, make_user)
    (p,) = ps  # idempotent: one pending per event
    assert p.contenido["resumen"].startswith(
        f"La ABC reporta transitable Ruta {mundo['ruta']} desde "
    )
    await _aprobar(p, u)
    e = await _get(Evento, bid)
    assert e.estado == "levantado" and e.fin is not None


async def test_lift_proposal_noop_if_already_lifted(mundo, duena, make_user):
    u, bid, ps = await _con_levantamiento(mundo, duena, make_user)
    async with SessionLocal() as s:
        (await s.get(Evento, bid)).estado = "levantado"
        await s.commit()
    with pytest.raises(AplicarError) as e:
        await _aprobar(ps[0], u)
    assert e.value.status == 409


async def test_lift_follows_merge_and_skips_lifted(mundo, duena, make_user):
    async with SessionLocal() as s:
        a = await _bloqueo(s, duena, mundo, dlon_km=1, ruta=mundo["ruta"])
        b = await _bloqueo(s, duena, mundo, dlon_km=1, ruta=mundo["ruta"])
        a.fusionado_en_id = b.id
        r = ReporteAbc(
            id_registro=next(_n) + 9_900_000, lat=0, lon=0, fecha_registro=AHORA,
            visto_primero=AHORA, visto_ultimo=AHORA, evento_ids=[], liberado_at=AHORA,
        )  # fmt: skip
        s.add(r)
        await s.flush()
        p = await abc.proponer_levantamiento(s, r, a)
        assert p.objeto_id == b.id
        assert await abc.proponer_levantamiento(s, r, a) is None
        b2 = await _bloqueo(s, duena, mundo, dlon_km=1, ruta=mundo["ruta"])
        b2.estado = "levantado"
        assert await abc.proponer_levantamiento(s, r, b2) is None
        await s.rollback()


async def test_approve_endpoint_returns_409_for_lifted(client, mundo, duena, make_user):
    u, bid, ps = await _con_levantamiento(mundo, duena, make_user)
    async with SessionLocal() as s:
        (await s.get(Evento, bid)).estado = "levantado"
        await s.commit()
    await login(client, u.email)
    assert (await client.post(f"/api/propuestas/{ps[0].id}/aprobar")).status_code == 409


async def test_reappearing_report_retires_pending_lift_proposal(mundo, duena, make_user):
    async with SessionLocal() as s:
        b = await _bloqueo(s, duena, mundo, dlon_km=1, ruta=mundo["ruta"])
        await s.commit()
        bid = b.id
    ev = _evento(mundo)
    await _run([ev])
    await _liberar([_evento(mundo, lat=-1.0, lon=-1.0)])  # liberated: lift proposed
    async with SessionLocal() as s:
        p = await s.scalar(
            select(Propuesta).where(
                Propuesta.objeto_tipo == "levantamiento_abc", Propuesta.objeto_id == bid
            )
        )
    assert p.estado == EstadoPropuesta.pendiente
    await _run([ev])  # the report is back
    p = await _get(Propuesta, p.id)
    assert p.estado == EstadoPropuesta.rechazada and "volvió a reportar" in p.motivo
    assert (await _get(Evento, bid)).estado != "levantado"


async def test_unproposed_report_is_retried_once_the_owner_exists(
    mundo, duena, make_user, monkeypatch
):
    await make_user(Rol.analista)
    monkeypatch.setattr(settings, "admin_institucion", "Institución inexistente")
    ev = _evento(mundo)
    await _run([ev])
    assert await _propuestas(ev["id_registro"]) == []
    monkeypatch.setattr(settings, "admin_institucion", duena.nombre)
    await _run([ev])
    await _run([ev])
    assert len(await _propuestas(ev["id_registro"])) == 1


async def _levantamientos(bid):
    async with SessionLocal() as s:
        return list(
            await s.scalars(
                select(Propuesta).where(
                    Propuesta.objeto_tipo == "levantamiento_abc", Propuesta.objeto_id == bid
                )
            )
        )


async def test_no_lift_while_another_report_still_confirms(mundo, duena):
    async with SessionLocal() as s:
        b = await _bloqueo(s, duena, mundo, dlon_km=1, ruta=mundo["ruta"])
        await s.commit()
        bid = b.id
    uno, otro = _evento(mundo), _evento(mundo, lon=mundo["lon"] + 2 * KM)
    await _run([uno, otro])
    assert str(bid) in (await _reporte(otro["id_registro"])).evento_ids
    await _liberar([otro])  # `uno` gone, `otro` still closed
    assert (await _reporte(uno["id_registro"])).liberado_at is not None
    assert await _levantamientos(bid) == []


async def test_no_lift_while_a_report_confirms_a_merged_event(mundo, duena):
    async with SessionLocal() as s:
        a = await _bloqueo(s, duena, mundo, dlon_km=1, ruta=mundo["ruta"])
        b = await _bloqueo(s, duena, mundo, dlon_km=1, ruta=mundo["ruta"])
        a.fusionado_en_id = b.id
        base = next(_n) + 9_800_000
        r, otro = (
            ReporteAbc(
                id_registro=base + i, lat=0, lon=0, fecha_registro=AHORA,
                visto_primero=AHORA, visto_ultimo=AHORA, evento_ids=ids, liberado_at=lib,
            )
            for i, ids, lib in ((0, [str(b.id)], AHORA), (1, [str(a.id)], None))
        )  # fmt: skip
        s.add_all([r, otro])
        await s.flush()
        assert await abc.proponer_levantamiento(s, r, b) is None
        otro.liberado_at = AHORA
        assert (await abc.proponer_levantamiento(s, r, b)).objeto_id == b.id
        await s.rollback()


async def test_lift_refused_while_another_report_still_confirms(mundo, duena, make_user):
    u, bid, ps = await _con_levantamiento(mundo, duena, make_user)
    async with SessionLocal() as s:
        s.add(ReporteAbc(
            id_registro=next(_n) + 9_700_000, lat=0, lon=0, fecha_registro=AHORA,
            visto_primero=AHORA, visto_ultimo=AHORA, evento_ids=[str(bid)],
        ))  # fmt: skip
        await s.commit()
    with pytest.raises(AplicarError) as e:
        await _aprobar(ps[0], u)
    assert e.value.status == 409
    assert str(e.value) == "La ABC todavía reporta cerrado este bloqueo en otro tramo."
    assert (await _get(Evento, bid)).estado != "levantado"


async def test_reappearing_report_discards_its_pending_proposal_when_it_matches(
    mundo, duena, make_user
):
    _, ev, p = await _con_propuesta(mundo, duena, make_user)
    await _liberar([_evento(mundo, lat=-1.0, lon=-1.0)])
    async with SessionLocal() as s:
        b = await _bloqueo(s, duena, mundo, dlon_km=2, ruta=mundo["ruta"])
        await s.commit()
        bid = b.id
    await _run([ev], LUEGO)  # back, and a blockade matches now
    assert str(bid) in (await _reporte(ev["id_registro"])).evento_ids
    p = await _get(Propuesta, p.id)
    assert p.estado == EstadoPropuesta.rechazada and "coincide" in p.motivo


async def test_lift_context_shows_the_surviving_blockade(mundo, duena, make_user):
    _, bid, (p,) = await _con_levantamiento(mundo, duena, make_user)
    async with SessionLocal() as s:
        sobrevive = await _bloqueo(
            s, duena, mundo, dlon_km=1, ruta=mundo["ruta"], fuentes=[abc.FUENTE]
        )
        (await s.get(Evento, bid)).fusionado_en_id = sobrevive.id
        await s.commit()
    async with SessionLocal() as s:
        p = await s.get(Propuesta, p.id)
        c = await abc.contexto(s, p)
        assert c["bloqueo"]["id"] == str(sobrevive.id)
        assert abc.FUENTE in c["bloqueo"]["fuentes"]  # proposals reach analysts only
        assert {"caso_sugerido", "municipio"} <= c.keys()
        p.objeto_id = uuid.uuid4()  # the blockade no longer exists
        assert (await abc.contexto(s, p))["bloqueo"] is None
        await s.rollback()


async def test_abc_proposals_reach_the_inbox(client, mundo, duena, make_user):
    u, _, p = await _con_propuesta(mundo, duena, make_user)
    await login(client, u.email)
    lista = (await client.get("/api/propuestas?tipo=bloqueo_abc&limit=200")).json()
    assert str(p.id) in [i["id"] for i in lista["items"]]
    _, _, (lev,) = await _con_levantamiento(mundo, duena, make_user)
    lista = (await client.get("/api/propuestas?tipo=levantamiento_abc&limit=200")).json()
    assert str(lev.id) in [i["id"] for i in lista["items"]]


async def test_abc_blockade_applies_as_system(monkeypatch, mundo, duena, make_user):
    monkeypatch.setattr(aprobacion_automatica, "intentar", INTENTAR)  # on by default
    ev = _evento(mundo)
    await _run([ev])
    (p,) = await _propuestas(ev["id_registro"])
    assert p.estado == EstadoPropuesta.aprobada and p.aprobada_por_sistema
    (eid,) = (await _reporte(ev["id_registro"])).evento_ids
    e = await _get(Evento, uuid.UUID(eid))
    assert e.origen == Origen.abc and e.confirmado_abc_at is not None


async def test_abc_lift_applies_as_system(monkeypatch, mundo, duena, make_user):
    monkeypatch.setattr(aprobacion_automatica, "intentar", INTENTAR)  # on by default
    _, bid, (p,) = await _con_levantamiento(mundo, duena, make_user)
    assert p.estado == EstadoPropuesta.aprobada and p.aprobada_por_sistema
    assert (await _get(Evento, bid)).estado == "levantado"


async def test_abc_alert_of_an_applied_blockade_reaches_the_analysts(
    monkeypatch, mundo, duena, make_user
):
    monkeypatch.setattr(aprobacion_automatica, "intentar", INTENTAR)
    u = await make_user(Rol.analista)
    ev = _evento(mundo)
    await _run([ev])
    (p,) = await _propuestas(ev["id_registro"])
    assert p.aprobada_por_sistema
    (al,) = await _alertas(p.id)
    monkeypatch.setattr(settings, "smtp_host", "smtp.sigc.test")
    SmtpFalso.enviados = []
    async with SessionLocal() as s:
        await enviar_pendientes(s, smtp=SmtpFalso)
    [m] = [m for m in SmtpFalso.enviados if m["To"] == u.email]
    assert m["Subject"] == f"[SIGC] {p.contenido['resumen']}"
    assert "sin verificar" in m.get_content() and "/bloqueos" in m.get_content()
