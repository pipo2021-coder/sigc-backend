"""Block 3 review, blockades (B3-28 … B3-42): one test per finding, each failing before its fix."""

# ruff: noqa: F811  (the `mundo` fixture is imported and then named as a test argument)

import uuid
from datetime import UTC, date, datetime, timedelta

from geoalchemy2 import WKBElement, WKTElement
from sqlalchemy import select, text

from app.core.audit import punto_ewkt
from app.core.dates import ahora
from app.core.db import SessionLocal
from app.models import Alerta, Caso, Evento, Municipio, Propuesta, Servicio
from app.models.alerta import TipoAlerta
from app.models.auditoria import Auditoria
from app.models.base import Alcance, Calidad, Origen, Rol
from app.models.caso import TipoOrigen
from app.models.propuesta import EstadoPropuesta
from app.services import bloqueos, reversion, urgencias
from tests.conftest import codigo_caso, login
from tests.test_bloqueos import _body, mundo  # noqa: F401

HOY = date(2026, 11, 5)


async def _suelto(institucion, ine=None, estado="activo", **extra) -> uuid.UUID:
    """A blockade as the press leaves it: no point, no route; a municipality at most."""
    async with SessionLocal() as s:
        e = Evento(
            tipo_evento_id="bloqueo", estado=estado, institucion_id=institucion.id,
            municipio_ine=ine, origen=Origen.ia,
            **{"calidad": Calidad.original, "inicio": datetime(2026, 11, 3, 12, 0, tzinfo=UTC),
               **extra},
        )  # fmt: skip
        s.add(e)
        await s.commit()
        return e.id


async def _caso(institucion, ine=None):
    async with SessionLocal() as s:
        c = Caso(
            id=uuid.uuid4(), codigo=codigo_caso(), tipo_origen=TipoOrigen.conflicto,
            titulo="Caso", estado="en_atencion", alcance=Alcance.municipal, municipio_ine=ine,
            institucion_propietaria_id=institucion.id, origen=Origen.manual,
            calidad=Calidad.validado,
        )  # fmt: skip
        s.add(c)
        await s.commit()
        return c


async def _vista(eid, **kw):
    async with SessionLocal() as s:
        return await bloqueos.vista(s, await s.get(Evento, eid), HOY, **kw)


async def _alertas(eid, tipo):
    async with SessionLocal() as s:
        return list(
            await s.scalars(select(Alerta).where(Alerta.objeto_id == eid, Alerta.tipo == tipo))
        )


# ---- B3-29: one place text, with the municipality as a fallback ---------------------------


async def test_b3_29_place_text_falls_back_to_the_municipality(
    client, institucion, make_user, mundo
):
    eid = await _suelto(institucion, mundo["ine"])
    async with SessionLocal() as s:
        muni = await s.get(Municipio, mundo["ine"])
    esperado = f"{muni.nombre} ({muni.departamento}) · sin punto en el mapa"
    await login(client, (await make_user(Rol.analista)).email)
    b = (await client.get(f"/api/bloqueos/{eid}")).json()
    assert b["ubicacion"]["texto"] == esperado
    assert b["ubicacion"]["municipio"] == muni.nombre
    assert b["ubicacion"]["departamento"] == muni.departamento
    imp = (await client.get(f"/api/bloqueos/{eid}/impacto")).json()
    assert imp["bloqueo"]["ubicacion_texto"] == esperado  # the same text on every screen
    nada = await _vista(await _suelto(institucion))
    assert nada["ubicacion"]["texto"] is None  # nothing known: the screen says so


async def test_b3_29_hoy_names_the_place_of_a_blockade_without_a_case(
    institucion, make_user, mundo
):
    eid = await _suelto(institucion, mundo["ine"], inicio=ahora() - timedelta(hours=5))
    analista = await make_user(Rol.analista)
    async with SessionLocal() as s:
        items = (await urgencias._armar(s, analista, ahora()))["items"]
        muni = await s.get(Municipio, mundo["ine"])
    item = next(i for i in items if i["id"] == f"bloqueo_activo:{eid}")
    assert item["donde"]["municipio"] == muni.nombre
    assert item["donde"]["texto"].startswith(f"{muni.nombre} ({muni.departamento})")


# ---- B3-30: impact without a point is the municipality's, and "not measured" without both --


async def test_b3_30_impact_without_point_is_the_municipality_not_5_km(institucion, mundo):
    async with SessionLocal() as s:
        dentro = Servicio(
            id=7_300_001, tipo="educacion", nombre="UE Dentro", ambito="rural",
            geom=WKTElement(f"POINT({mundo['lon']} {mundo['lat']})", srid=4326),
        )  # fmt: skip
        await s.merge(dentro)
        await s.commit()
    eid = await _suelto(institucion, mundo["ine"])
    async with SessionLocal() as s:
        e = await s.get(Evento, eid)
        imp = await bloqueos.impacto(s, e, HOY)
        det = await bloqueos.impacto_detalle(s, e, HOY)
    assert imp["base"] == "municipio" and det["base"] == "municipio"
    assert imp["educacion_total"] >= 1
    # the zone is the municipality alone: no neighbours "at 0 km"
    assert [z["codigo_ine"] for z in det["zona"]] == [mundo["ine"]]
    assert det["zona"][0]["distancia_km"] is None
    assert all(u["distancia_km"] is None for u in det["educacion"]["items"])


async def test_b3_30_impact_without_place_is_not_measured_never_zero(institucion):
    eid = await _suelto(institucion)
    async with SessionLocal() as s:
        e = await s.get(Evento, eid)
        imp = await bloqueos.impacto(s, e, HOY)
        det = await bloqueos.impacto_detalle(s, e, HOY)
    assert imp["base"] is None and det["base"] is None
    assert imp["educacion_total"] is None and imp["salud_total"] is None
    assert imp["proyectos_total"] is None


async def test_b3_30_impact_with_a_point_keeps_measuring_from_it(
    client, institucion, make_user, mundo
):
    await login(client, (await make_user(Rol.analista)).email)
    b = (await client.post("/api/bloqueos", json=_body(mundo))).json()
    assert b["impacto"]["base"] == "punto"
    det = (await client.get(f"/api/bloqueos/{b['id']}/impacto")).json()
    assert det["base"] == "punto" and det["zona"][0]["distancia_km"] == 0


# ---- B3-31: a blockade without a point still has a place on the map ------------------------


async def test_b3_31_no_point_sits_inside_its_municipality_flagged_approximate(institucion, mundo):
    v = await _vista(await _suelto(institucion, mundo["ine"]))
    u = v["ubicacion"]
    assert u["aproximado"] is True and u["lat"] is not None and u["lon"] is not None
    async with SessionLocal() as s:
        dentro = await s.scalar(
            text(
                "SELECT ST_Contains(geom, ST_SetSRID(ST_MakePoint(:x, :y), 4326)) "
                "FROM municipio WHERE codigo_ine = :ine"
            ),
            {"x": u["lon"], "y": u["lat"], "ine": mundo["ine"]},
        )
    assert dentro is True
    nada = (await _vista(await _suelto(institucion)))["ubicacion"]
    assert nada["lat"] is None and nada["aproximado"] is False  # counted, never drawn


async def test_b3_31_own_point_is_not_approximate(client, institucion, make_user, mundo):
    await login(client, (await make_user(Rol.analista)).email)
    b = (await client.post("/api/bloqueos", json=_body(mundo))).json()
    assert b["ubicacion"]["aproximado"] is False


# ---- B3-33: registrations keep the municipality they have at hand --------------------------


async def test_b3_33_municipality_from_the_point(client, institucion, make_user, mundo):
    await login(client, (await make_user(Rol.analista)).email)
    b = (await client.post("/api/bloqueos", json=_body(mundo))).json()
    assert b["ubicacion"]["municipio_ine"] == mundo["ine"]


async def test_b3_33_municipality_from_the_case_without_a_point(
    client, institucion, make_user, mundo
):
    await login(client, (await make_user(Rol.analista)).email)
    caso = await _caso(institucion, mundo["ine"])
    cuerpo = {"tipo_evento": "bloqueo", "estado": "activo", "inicio": "2026-10-30T12:00:00Z"}
    r = await client.post(f"/api/casos/{caso.id}/eventos", json=cuerpo)
    assert r.status_code == 201, r.text
    async with SessionLocal() as s:
        e = await s.scalar(select(Evento).where(Evento.caso_id == caso.id))
    assert e.municipio_ine == mundo["ine"]


# ---- B3-32: the same blockade typed by hand and read from the press ------------------------


async def test_b3_32_point_and_pointless_in_one_municipality_are_proposed_to_merge(
    client,
    institucion,
    make_user,
    mundo,
    sin_aplicacion_automatica,
):
    prensa = await _suelto(institucion, mundo["ine"], fuentes=["https://medio.test/nota"])
    await login(client, (await make_user(Rol.analista)).email)
    b = (await client.post("/api/bloqueos", json=_body(mundo))).json()
    async with SessionLocal() as s:
        [p] = list(
            await s.scalars(
                select(Propuesta).where(
                    Propuesta.objeto_tipo == "fusion_bloqueo",
                    Propuesta.objeto_id == uuid.UUID(b["id"]),
                )
            )
        )
        assert p.contenido["fusionar_id"] == str(prensa) and p.contenido["distancia_km"] is None
        # the existing merge pattern, no new step: applying it leaves ONE blockade with all of it
        await bloqueos.aplicar_fusion(s, p)
        await s.commit()
        sobrevive, otro = await s.get(Evento, uuid.UUID(b["id"])), await s.get(Evento, prensa)
        assert otro.fusionado_en_id == sobrevive.id
        assert "https://medio.test/nota" in sobrevive.fuentes


async def test_b3_32_survivor_without_point_learns_it(institucion, mundo):
    viejo = await _suelto(institucion, mundo["ine"], inicio=datetime(2026, 11, 1, tzinfo=UTC))
    async with SessionLocal() as s:
        nuevo = Evento(
            tipo_evento_id="bloqueo", estado="activo", institucion_id=institucion.id,
            origen=Origen.manual, inicio=datetime(2026, 11, 2, tzinfo=UTC),
        )  # fmt: skip
        s.add(nuevo)
        await s.flush()
        await bloqueos.ubicar_evento(s, nuevo, mundo["lon"], mundo["lat"])
        await bloqueos.completar_municipio(s, nuevo)
        p = Propuesta(
            agente="bloqueos", objeto_tipo="fusion_bloqueo", objeto_id=viejo,
            estado=EstadoPropuesta.pendiente,
            contenido={"institucion_id": str(institucion.id), "sobrevive_id": str(viejo),
                       "fusionar_id": str(nuevo.id)},
        )  # fmt: skip
        s.add(p)
        await s.flush()
        await bloqueos.aplicar_fusion(s, p)
        await s.commit()
    v = await _vista(viejo)
    assert v["ubicacion"]["aproximado"] is False and v["ubicacion"]["ruta"] is not None


# ---- B3-34: what the system applied is told apart and can be corrected ---------------------


async def _aplicada_por_sistema(institucion, eid, objeto="bloqueo_abc", agente="abc") -> uuid.UUID:
    """The proposal that registered the event, as the automatic approval leaves it."""
    async with SessionLocal() as s:
        p = Propuesta(
            agente=agente, objeto_tipo=objeto, objeto_id=uuid.uuid4(),
            estado=EstadoPropuesta.aprobada, aprobada_por_sistema=True, revisado_at=ahora(),
            contenido={"institucion_id": str(institucion.id)},
        )  # fmt: skip
        s.add(p)
        await s.flush()
        creacion = await s.scalar(
            select(Auditoria.id).where(
                Auditoria.objeto_tipo == "evento", Auditoria.objeto_id == str(eid),
                Auditoria.accion == "crear",
            )
        )  # fmt: skip
        s.add(
            Auditoria(
                accion=reversion.MARCA,
                objeto_tipo="propuesta",
                objeto_id=str(p.id),
                despues={"auditoria": [str(creacion)]},
            )
        )
        await s.commit()
        return p.id


async def test_b3_34_list_tells_what_the_system_applied(client, institucion, make_user, mundo):
    eid = await _suelto(institucion, mundo["ine"])
    pid = await _aplicada_por_sistema(institucion, eid, "evento_medios", "medios")
    await login(client, (await make_user(Rol.analista)).email)
    b = next(x for x in (await client.get("/api/bloqueos")).json() if x["id"] == str(eid))
    assert b["origen"] == "ia" and b["calidad"] == "original" and b["sin_verificar"] is True
    assert b["sistema"] == [
        {"propuesta_id": str(pid), "hecho": "registro", "fuente": "prensa",
         "cuando": b["sistema"][0]["cuando"], "confirmada": False, "sin_verificar": True}
    ]  # fmt: skip
    # the existing endpoint confirms it; then it is no longer "sin verificar"
    r = await client.post(f"/api/propuestas/{pid}/confirmar")
    assert r.status_code == 200, r.text
    b = (await client.get(f"/api/bloqueos/{eid}")).json()
    assert b["sin_verificar"] is False and b["sistema"][0]["confirmada"] is True
    assert b["calidad"] == "validado"


async def test_b3_34_other_roles_see_the_mark_but_no_proposal_ids(client, institucion, make_user):
    eid = await _suelto(institucion)
    await _aplicada_por_sistema(institucion, eid)
    await login(client, (await make_user(Rol.autoridad)).email)
    b = (await client.get(f"/api/bloqueos/{eid}")).json()
    assert b["sin_verificar"] is True and b["sistema"] == []


async def test_b3_34_a_system_merge_can_be_confirmed(client, institucion, make_user, mundo):
    eid = await _suelto(institucion, mundo["ine"])
    async with SessionLocal() as s:
        p = Propuesta(
            agente="bloqueos", objeto_tipo="fusion_bloqueo", objeto_id=eid,
            estado=EstadoPropuesta.aprobada, aprobada_por_sistema=True, revisado_at=ahora(),
            contenido={"institucion_id": str(institucion.id), "sobrevive_id": str(eid),
                       "fusionar_id": str(uuid.uuid4())},
        )  # fmt: skip
        s.add(p)
        await s.commit()
        pid = p.id
    await login(client, (await make_user(Rol.analista)).email)
    b = (await client.get(f"/api/bloqueos/{eid}")).json()
    assert [(x["hecho"], x["propuesta_id"]) for x in b["sistema"]] == [("union", str(pid))]
    assert (await client.post(f"/api/propuestas/{pid}/confirmar")).status_code == 200


# ---- B3-35 and B3-41: start date, municipality and point can be corrected, with before/after


async def test_b3_35_start_and_municipality_are_corrected_with_audit(
    client, institucion, make_user, mundo
):
    eid = await _suelto(institucion)
    await login(client, (await make_user(Rol.analista)).email)
    r = await client.patch(
        f"/api/bloqueos/{eid}",
        json={"estado": "activo", "inicio": "2026-11-01T08:00:00", "municipio_ine": mundo["ine"]},
    )
    assert r.status_code == 200, r.text
    b = r.json()
    assert (
        b["inicio"].startswith("2026-11-01T08:00")
        and b["ubicacion"]["municipio_ine"] == mundo["ine"]
    )
    async with SessionLocal() as s:
        fila = (
            await s.scalars(
                select(Auditoria)
                .where(Auditoria.objeto_tipo == "evento", Auditoria.objeto_id == str(eid),
                       Auditoria.accion == "actualizar")
                .order_by(Auditoria.fecha.desc())
            )
        ).first()  # fmt: skip
    assert fila.antes["municipio_ine"] is None and fila.despues["municipio_ine"] == mundo["ine"]
    assert fila.antes["inicio"] != fila.despues["inicio"]


async def test_b3_35_rejects_unknown_municipality_and_a_live_blockade_in_the_future(
    client, institucion, make_user
):
    eid = await _suelto(institucion)
    await login(client, (await make_user(Rol.analista)).email)
    r = await client.patch(
        f"/api/bloqueos/{eid}", json={"estado": "activo", "municipio_ine": "999999"}
    )
    assert r.status_code == 422
    futuro = (ahora() + timedelta(days=2)).isoformat()
    r = await client.patch(f"/api/bloqueos/{eid}", json={"estado": "activo", "inicio": futuro})
    assert r.status_code == 422 and "futuro" in r.json()["detail"]
    r = await client.post("/api/bloqueos", json={"estado": "activo", "inicio": futuro})
    assert r.status_code == 422
    r = await client.patch(f"/api/bloqueos/{eid}", json={"estado": "anunciado", "inicio": futuro})
    assert r.status_code == 200, r.text


async def test_b3_41_moving_the_point_leaves_before_and_after(
    client, institucion, make_user, mundo
):
    await login(client, (await make_user(Rol.analista)).email)
    b = (await client.post("/api/bloqueos", json=_body(mundo))).json()
    r = await client.patch(
        f"/api/bloqueos/{b['id']}", json={"estado": "activo", **_body(mundo, dx_km=2)}
    )
    assert r.status_code == 200, r.text
    async with SessionLocal() as s:
        fila = (
            await s.scalars(
                select(Auditoria)
                .where(Auditoria.objeto_tipo == "evento", Auditoria.objeto_id == b["id"],
                       Auditoria.accion == "actualizar")
                .order_by(Auditoria.fecha.desc())
            )
        ).first()  # fmt: skip
        e = await s.get(Evento, uuid.UUID(b["id"]))
        assert isinstance(e.geom, WKBElement)
        assert punto_ewkt(e.geom) == fila.despues["geom"]  # what an undo compares against
    assert fila.antes["geom"].startswith("SRID=4326;POINT(")
    assert fila.antes["geom"] != fila.despues["geom"]


def test_b3_41_point_text_is_the_same_for_wkt_and_ewkb():
    wkt = WKTElement("POINT(-66.15 -17.39)", srid=4326)
    assert punto_ewkt(wkt) == "SRID=4326;POINT(-66.15 -17.39)"
    assert punto_ewkt("SRID=4326;POINT(-66.15 -17.39)") == punto_ewkt(wkt)
    assert punto_ewkt(None) is None


# ---- B3-36: "is it still on?" --------------------------------------------------------------


def test_b3_36_an_old_note_does_not_open_a_live_blockade():
    ahora_ = datetime(2026, 11, 10, 12, 0, tzinfo=UTC)
    hace = lambda d: ahora_ - timedelta(days=d)  # noqa: E731
    assert bloqueos.estado_por_frescura("activo", hace(2), ahora_) == "activo"
    assert bloqueos.estado_por_frescura("activo", hace(4), ahora_) is None
    assert bloqueos.estado_por_frescura("anunciado", hace(6), ahora_) == "anunciado"
    assert bloqueos.estado_por_frescura("anunciado", hace(8), ahora_) is None
    assert bloqueos.estado_por_frescura("levantado", hace(20), ahora_) == "levantado"


async def test_b3_36_view_asks_after_the_days_without_news(client, institucion, make_user):
    quieto = await _suelto(institucion, novedad_at=ahora() - timedelta(days=4))
    fresco = await _suelto(institucion, novedad_at=ahora() - timedelta(days=1))
    assert (await _vista(quieto))["sin_novedad"] == {"dias": 4}
    assert (await _vista(fresco))["sin_novedad"] is None
    await login(client, (await make_user(Rol.analista)).email)
    r = await client.post(f"/api/bloqueos/{quieto}/sigue", json={"sigue": True})
    assert r.status_code == 200, r.text
    assert r.json()["sin_novedad"] is None and r.json()["estado"] == "activo"  # the count restarts
    r = await client.post(f"/api/bloqueos/{fresco}/sigue", json={"sigue": False})
    assert r.json()["estado"] == "levantado" and r.json()["fin"] is not None
    assert len(await _alertas(fresco, TipoAlerta.bloqueo_levantado)) == 1
    # a lifted blockade has nothing to answer
    assert (
        await client.post(f"/api/bloqueos/{fresco}/sigue", json={"sigue": True})
    ).status_code == 409


async def test_b3_36_only_who_can_edit_answers(client, institucion, make_user):
    eid = await _suelto(institucion)
    await login(client, (await make_user(Rol.autoridad)).email)
    assert (
        await client.post(f"/api/bloqueos/{eid}/sigue", json={"sigue": False})
    ).status_code == 403


# ---- B3-37 and B3-38: texts for a blockade without a date, and an announced one overdue ----


async def test_b3_37_no_start_date_says_so_instead_of_counting_days(institucion):
    v = await _vista(await _suelto(institucion, inicio=None))
    assert v["dias"].startswith("sin fecha de inicio (registrado el ")
    assert v["inicio"] is None and v["registrado"] is not None


async def test_b3_38_overdue_announced_stays_in_hoy_with_the_question(institucion, make_user):
    ayer = ahora() - timedelta(days=1)
    eid = await _suelto(institucion, estado="anunciado", inicio=ayer)
    viejo = await _suelto(institucion, estado="anunciado", inicio=ahora() - timedelta(days=30))
    analista = await make_user(Rol.analista)
    async with SessionLocal() as s:
        items = {i["id"]: i for i in (await urgencias._armar(s, analista, ahora()))["items"]}
    item = items[f"medida_anunciada:{eid}"]
    assert item["plazo"]["texto"].endswith("¿empezó?")
    assert f"medida_anunciada:{viejo}" not in items  # a month-old announcement is not "urgent"


# ---- B3-28 and B3-42: reopening is the same blockade, and it tells -------------------------


async def test_b3_28_reopen_is_audited_and_notified(institucion, make_user):
    await make_user(Rol.analista)
    eid = await _suelto(institucion, estado="levantado", fin=datetime(2026, 11, 4, tzinfo=UTC))
    async with SessionLocal() as s:
        e = await s.get(Evento, eid)
        # a note from before the lift is the blockade's past, not a resumption
        assert await bloqueos.reabrir(s, e, desde=datetime(2026, 11, 3, tzinfo=UTC)) is False
        assert e.estado == "levantado"
        assert await bloqueos.reabrir(s, e, fuente="https://medio.test/reanudan") is True
        assert await bloqueos.reabrir(s, e) is False  # already alive: nothing to do
        await s.commit()
    async with SessionLocal() as s:
        e = await s.get(Evento, eid)
        assert e.estado == "activo" and e.fin is None
        assert "https://medio.test/reanudan" in e.fuentes
        fila = (
            await s.scalars(
                select(Auditoria).where(
                    Auditoria.objeto_tipo == "evento", Auditoria.objeto_id == str(eid),
                    Auditoria.accion == "actualizar",
                )
            )
        ).first()  # fmt: skip
    assert fila.antes["estado"] == "levantado" and fila.despues["estado"] == "activo"
    assert fila.antes["fin"] is not None and fila.despues["fin"] is None
    assert len(await _alertas(eid, TipoAlerta.bloqueo_reanudado)) == 1


async def test_b3_42_reopen_and_second_lift_both_notify(client, institucion, make_user):
    eid = await _suelto(institucion)
    await login(client, (await make_user(Rol.analista)).email)
    assert (
        await client.patch(f"/api/bloqueos/{eid}", json={"estado": "levantado"})
    ).status_code == 200
    [lev] = await _alertas(eid, TipoAlerta.bloqueo_levantado)
    async with SessionLocal() as s:  # as if the first notice had already been mailed and read
        a = await s.get(Alerta, lev.id)
        a.enviada_at = a.leida_at = ahora()
        await s.commit()
    assert (
        await client.patch(f"/api/bloqueos/{eid}", json={"estado": "activo"})
    ).status_code == 200
    assert len(await _alertas(eid, TipoAlerta.bloqueo_reanudado)) == 1
    assert (
        await client.patch(f"/api/bloqueos/{eid}", json={"estado": "levantado"})
    ).status_code == 200
    [lev2] = await _alertas(eid, TipoAlerta.bloqueo_levantado)
    assert lev2.enviada_at is None and lev2.leida_at is None  # the second lift goes out again


async def test_b3_41_undoing_a_system_merge_takes_the_point_back(
    client, institucion, make_user, mundo
):
    """The survivor learnt the point from the merge; with the point in the audit trail an undo
    can compare it and put the blockade back as it was (no point)."""
    prensa = await _suelto(institucion, mundo["ine"], inicio=datetime(2026, 10, 29, tzinfo=UTC))
    await login(client, (await make_user(Rol.analista)).email)
    b = (await client.post("/api/bloqueos", json=_body(mundo))).json()
    async with SessionLocal() as s:
        p = await s.scalar(
            select(Propuesta).where(
                Propuesta.objeto_tipo == "fusion_bloqueo", Propuesta.objeto_id == prensa
            )
        )
    assert p is not None and p.aprobada_por_sistema and p.estado == EstadoPropuesta.aprobada
    unido = await _vista(prensa)
    assert unido["ubicacion"]["aproximado"] is False  # it has the typed point now
    r = await client.post(f"/api/propuestas/{p.id}/revertir", json={"motivo": "No es el mismo"})
    assert r.status_code == 200, r.text
    async with SessionLocal() as s:
        assert (await s.get(Evento, prensa)).geom is None
        assert (await s.get(Evento, uuid.UUID(b["id"]))).fusionado_en_id is None


# ---- review of the block 3 fixes (orchestrator, 11/11) -------------------------------------


async def test_review_system_reopen_is_not_validated_and_shows_as_the_systems(
    client, institucion, make_user
):
    """(4) Rule 7: what the system reopened was seen by nobody. It is not `validado`, and the
    list tells it apart, with the person's ways to confirm or undo it."""
    eid = await _suelto(
        institucion, estado="levantado", fin=datetime(2026, 11, 4, tzinfo=UTC),
        calidad=Calidad.validado,
    )  # fmt: skip
    async with SessionLocal() as s:
        assert await bloqueos.reabrir(
            s, await s.get(Evento, eid), fuente="https://transitabilidad.abc.gob.bo"
        )
        await s.commit()
    v = await _vista(eid, con_fuentes=True)
    assert v["calidad"] == "original" and v["sin_verificar"] is True
    [x] = v["sistema"]
    assert (x["hecho"], x["fuente"], x["propuesta_id"]) == ("reapertura", "abc", None)
    assert x["confirmada"] is False and x["sin_verificar"] is True
    await login(client, (await make_user(Rol.analista)).email)
    b = (await client.post(f"/api/bloqueos/{eid}/sigue", json={"sigue": True})).json()
    assert b["calidad"] == "validado" and b["sistema"] == [] and b["sin_verificar"] is False


async def test_review_a_persons_reopen_is_not_marked_as_the_systems(client, institucion, make_user):
    eid = await _suelto(institucion, estado="levantado", fin=datetime(2026, 11, 4, tzinfo=UTC))
    await login(client, (await make_user(Rol.analista)).email)
    b = (await client.patch(f"/api/bloqueos/{eid}", json={"estado": "activo"})).json()
    assert b["calidad"] == "validado" and b["sistema"] == []


async def test_review_municipality_must_hold_the_point(client, institucion, make_user, mundo):
    """(5) A typed municipality cannot contradict the point the blockade already has."""
    await login(client, (await make_user(Rol.analista)).email)
    b = (await client.post("/api/bloqueos", json=_body(mundo))).json()
    r = await client.patch(
        f"/api/bloqueos/{b['id']}", json={"estado": "activo", "municipio_ine": mundo["lejos"]}
    )
    assert r.status_code == 422 and b["ubicacion"]["municipio"] in r.json()["detail"]
    r = await client.patch(
        f"/api/bloqueos/{b['id']}", json={"estado": "activo", "municipio_ine": mundo["ine"]}
    )
    assert r.status_code == 200, r.text
    # moving the point and naming its own municipality in the same edit is fine too
    r = await client.patch(
        f"/api/bloqueos/{b['id']}",
        json={"estado": "activo", "municipio_ine": mundo["ine"], **_body(mundo, dx_km=1)},
    )
    assert r.status_code == 200, r.text


async def test_review_pointless_blockade_arriving_later_proposes_the_merge(
    client, institucion, make_user, mundo, sin_aplicacion_automatica
):
    """(6) B3-32 in the other order: the typed blockade (with its point) is already there when
    the one without a point arrives."""
    from app.schemas.seguimiento import EventoIn  # noqa: PLC0415
    from app.services import seguimiento  # noqa: PLC0415

    analista = await make_user(Rol.analista)
    await login(client, analista.email)
    b = (await client.post("/api/bloqueos", json=_body(mundo))).json()
    caso = await _caso(institucion, mundo["ine"])
    cuerpo = {"tipo_evento": "bloqueo", "estado": "activo", "inicio": "2026-10-31T12:00:00Z"}
    assert (await client.post(f"/api/casos/{caso.id}/eventos", json=cuerpo)).status_code == 201
    async with SessionLocal() as s:
        del_caso = await s.scalar(select(Evento.id).where(Evento.caso_id == caso.id))
        [p] = list(
            await s.scalars(
                select(Propuesta).where(
                    Propuesta.objeto_tipo == "fusion_bloqueo",
                    Propuesta.objeto_id == uuid.UUID(b["id"]),
                )
            )
        )
        assert p.contenido["fusionar_id"] == str(del_caso) and p.contenido["distancia_km"] is None
        # The press only gets here past a registered blockade when a person said "es un hecho
        # distinto": proposing the merge would contradict them on the spot.
        prensa = await seguimiento.registrar_evento(
            s, analista, None,
            EventoIn(tipo_evento="bloqueo", estado="activo", municipio_ine=mundo["ine"],
                     inicio=datetime(2026, 10, 31, 12, 0, tzinfo=UTC)),
            origen=Origen.ia, fuentes=["https://medio.test/otro-hecho"],
        )  # fmt: skip
        await s.commit()
        otras = list(
            await s.scalars(
                select(Propuesta).where(
                    Propuesta.objeto_tipo == "fusion_bloqueo",
                    Propuesta.contenido["fusionar_id"].astext == str(prensa.id),
                )
            )
        )
    assert otras == []


async def test_review_activating_an_announced_one_asks_to_fix_the_start_date(
    client, institucion, make_user
):
    """(7) The person is activating an existing blockade: "regístrelo como anunciado" is the
    wrong advice; the start date is what has to change."""
    manana = ahora() + timedelta(days=1)
    eid = await _suelto(institucion, estado="anunciado", inicio=manana)
    await login(client, (await make_user(Rol.analista)).email)
    r = await client.patch(f"/api/bloqueos/{eid}", json={"estado": "activo"})
    assert r.status_code == 422
    assert "fecha de inicio" in r.json()["detail"] and "regístrelo" not in r.json()["detail"]


async def test_review_system_marks_are_read_in_bulk(institucion):
    """The TVs and the list read every blockade: the system marks cost the same number of
    queries for one blockade as for many."""
    from sqlalchemy import event  # noqa: PLC0415

    from app.core.db import engine  # noqa: PLC0415

    ids = [await _suelto(institucion) for _ in range(5)]
    for i in ids[:2]:
        await _aplicada_por_sistema(institucion, i)
    cuenta = []

    def contar(*_):
        cuenta.append(1)

    async with SessionLocal() as s:
        evs = [await s.get(Evento, i) for i in ids]
        event.listen(engine.sync_engine, "before_cursor_execute", contar)
        try:
            uno = await bloqueos.aplicado_por_sistema_lote(s, evs[:1], ahora())
            n1 = len(cuenta)
            todos = await bloqueos.aplicado_por_sistema_lote(s, evs, ahora())
            n5 = len(cuenta) - n1
        finally:
            event.remove(engine.sync_engine, "before_cursor_execute", contar)
    assert n1 == n5 and n1 <= 4
    assert [x["hecho"] for x in uno[ids[0]]] == ["registro"]
    assert [len(todos[i]) for i in ids] == [1, 1, 0, 0, 0]
