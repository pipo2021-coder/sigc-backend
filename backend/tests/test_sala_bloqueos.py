import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from sqlalchemy import select, text

from app.core.db import SessionLocal
from app.models import Caso, Demanda, Entidad, Evento, Municipio, Propuesta
from app.models.base import Alcance, Calidad, Origen, Rol
from app.models.caso import RolActor, TipoOrigen
from app.services import bloqueos, sala
from tests.conftest import codigo_caso, login
from tests.test_bloqueos import mundo  # noqa: F401

# Yesterday: the room only shows pending press whose newest note is fresh (3 days, B4-53).
AYER = (datetime.now(UTC) - timedelta(days=1)).date().isoformat()


async def _evento(institucion, m, estado="activo", **extra):
    async with SessionLocal() as s:
        e = Evento(
            tipo_evento_id="bloqueo", estado=estado, institucion_id=institucion.id,
            municipio_ine=m["ine"],
            inicio=datetime.now(UTC) - timedelta(hours=5), **{"origen": Origen.manual, **extra},
        )  # fmt: skip
        s.add(e)
        await s.flush()
        await bloqueos.ubicar_evento(s, e, m["lon"], m["lat"])
        await s.commit()
        return str(e.id)


async def _propuesta(institucion, agente, objeto, contenido, estado="pendiente"):
    async with SessionLocal() as s:
        p = Propuesta(
            agente=agente, objeto_tipo=objeto, estado=estado,
            contenido={"institucion_id": str(institucion.id), **contenido},
        )  # fmt: skip
        s.add(p)
        await s.commit()
        return str(p.id)


def _abc(lat=-17.0, lon=-66.0, objeto="bloqueo_abc"):
    ev = {"tipo_evento": "bloqueo", "estado": "activo", "inicio": "2026-11-05T10:00:00+00:00",
          "municipio_ine": None, "ruta": "4", "lat": lat, "lon": lon}  # fmt: skip
    return "abc", objeto, {"evento": ev, "resumen": "ABC reporta bloqueo", "tramo": "X"}


def _medios(ine, notas=None, **ev):
    evento = {"tipo_evento": "bloqueo", "estado": "activo", "inicio": None,
              "municipio_ine": ine, "lugar_texto": "Plaza", "resumen": "Medios: bloqueo",
              "cita": "c", "organizacion": None, **ev}  # fmt: skip
    return "medios", "evento_medios", {"evento": evento, "notas": notas or []}


NOTAS = [
    {"noticia_id": "n-vieja", "fuente": "Medio A", "publicada_at": f"{AYER}T08:00:00+00:00"},
    {"noticia_id": "n-nueva", "fuente": "Medio B", "publicada_at": f"{AYER}T12:00:00+00:00"},
]


async def _ver(client, make_user):
    await login(client, (await make_user(Rol.pantalla)).email)
    return (await client.get("/api/sala/bloqueos")).json()


async def test_three_origins_and_shapes(client, institucion, make_user, mundo):  # noqa: F811
    ev_id = await _evento(institucion, mundo)
    abc_id = await _propuesta(institucion, *_abc())
    med_id = await _propuesta(institucion, *_medios(mundo["ine"], NOTAS))
    body = await _ver(client, make_user)
    por = {b["origen"]: b for b in body}
    assert set(por) == {"registrado", "abc", "medios"} and len(body) == 3
    assert [por[o]["id"] for o in ("registrado", "abc", "medios")] == [ev_id, abc_id, med_id]
    assert por["medios"]["aproximado"] is True and por["abc"]["aproximado"] is False
    assert all("fuentes" not in b for b in body)
    assert por["medios"]["fuente"]["notas"] == 2
    assert por["medios"]["fuente"]["noticia_id"] == "n-nueva"
    assert por["medios"]["fuente"]["medio"] == "Medio B"
    assert por["abc"]["titulo"] == "ABC reporta bloqueo" and por["abc"]["impacto"] is None
    assert (por["abc"]["lat"], por["abc"]["lon"]) == (-17.0, -66.0)
    assert por["registrado"]["fuente"]["tipo"] == "manual"
    assert por["registrado"]["titulo"].startswith("Ruta")
    assert por["abc"]["tramo"] == "X" and por["medios"]["tramo"] is None
    assert (
        por["registrado"]["tramo"] == "Alfa – Beta (Oruro)"
    )  # snapped segment, without the road prefix


def test_tramo_de_strips_road_prefix():
    from app.services.sala import tramo_de  # noqa: PLC0415

    assert tramo_de("Ruta 4 · tramo KM 13 – GUABIRA (SANTA CRUZ)") == "KM 13 – GUABIRA (SANTA CRUZ)"
    assert tramo_de(None) is None
    assert tramo_de("otro texto") == "otro texto"


async def test_medios_without_geometry_and_abc_lifting_are_excluded(
    client,
    institucion,
    make_user,
    mundo,  # noqa: F811
):
    async with SessionLocal() as s:
        s.add(Municipio(codigo_ine="T3SG1", nombre="Sin geom", departamento="X"))
        await s.commit()
    await _propuesta(institucion, *_medios("T3SG1", NOTAS))
    await _propuesta(institucion, *_medios(None, NOTAS))
    await _propuesta(institucion, "medios", "evento_medios", {"evento": None, "notas": []})
    await _propuesta(institucion, *_abc(objeto="levantamiento_abc"))
    await _propuesta(institucion, *_abc(), estado="aprobada")
    assert await _ver(client, make_user) == []


async def test_two_medios_same_municipio_get_distinct_points(
    client,
    institucion,
    make_user,
    mundo,  # noqa: F811
):
    for _ in range(2):
        await _propuesta(institucion, *_medios(mundo["ine"], NOTAS))
    pts = {(b["lat"], b["lon"]) for b in await _ver(client, make_user)}
    assert len(pts) == 2


async def test_lifted_more_than_24h_ago_is_excluded_recent_is_included(
    client,
    institucion,
    make_user,
    mundo,  # noqa: F811
):
    ahora = datetime.now(UTC)
    kw = {"estado": "levantado"}
    reciente = await _evento(institucion, mundo, fin=ahora - timedelta(hours=2), **kw)
    await _evento(institucion, mundo, fin=ahora - timedelta(hours=30), **kw)
    assert [b["id"] for b in await _ver(client, make_user)] == [reciente]


async def test_other_institution_and_no_institution_get_empty(
    client,
    institucion,
    make_user,
    mundo,  # noqa: F811
):
    await _evento(institucion, mundo)
    await _propuesta(institucion, *_abc())
    async with SessionLocal() as s:
        otra = Entidad(
            nombre=f"O {uuid.uuid4().hex[:6]}", nivel=Alcance.nacional, origen=Origen.manual
        )
        s.add(otra)
        await s.commit()
        otra_id = otra.id
    await login(client, (await make_user(Rol.pantalla, institucion_id=otra_id)).email)
    assert (await client.get("/api/sala/bloqueos")).json() == []
    await client.post("/api/auth/logout")
    await login(client, (await make_user(Rol.analista, institucion_id=None)).email)
    assert (await client.get("/api/sala/bloqueos")).json() == []


async def test_cache_returns_same_list_within_window(
    monkeypatch,
    client,
    institucion,
    make_user,
    mundo,  # noqa: F811
):
    t = [1000.0]
    monkeypatch.setattr(sala, "time", SimpleNamespace(monotonic=lambda: t[0]))
    await login(client, (await make_user(Rol.pantalla)).email)
    assert (await client.get("/api/sala/bloqueos")).json() == []
    await _propuesta(institucion, *_abc())
    t[0] += 19
    assert (await client.get("/api/sala/bloqueos")).json() == []
    t[0] += 2
    assert len((await client.get("/api/sala/bloqueos")).json()) == 1


async def test_cache_is_per_role_and_entidad_sees_no_proposal_points(
    client,
    institucion,
    make_user,
    mundo,  # noqa: F811
):
    await _evento(institucion, mundo)  # no case: out of the entidad's scope
    await _propuesta(institucion, *_abc())
    await _propuesta(institucion, *_medios(mundo["ine"], NOTAS))
    pantalla, entidad = (
        await make_user(Rol.pantalla),
        await make_user(Rol.entidad, entidad_id=institucion.id),
    )
    await login(client, pantalla.email)
    assert len((await client.get("/api/sala/bloqueos")).json()) == 3
    await client.post("/api/auth/logout")
    await login(client, entidad.email)
    assert (await client.get("/api/sala/bloqueos")).json() == []
    await client.post("/api/auth/logout")
    await login(client, pantalla.email)
    assert len((await client.get("/api/sala/bloqueos")).json()) == 3


async def test_malformed_proposal_is_skipped(client, institucion, make_user, mundo):  # noqa: F811
    await _propuesta(institucion, "abc", "bloqueo_abc", {"evento": "roto"})
    await _propuesta(
        institucion,
        "medios",
        "evento_medios",
        {"evento": {"municipio_ine": mundo["ine"]}, "notas": 5},
    )
    ok = await _propuesta(institucion, *_abc())
    assert [b["id"] for b in await _ver(client, make_user)] == [ok]


async def test_cache_is_per_unit_for_entidad(client, institucion, make_user, mundo):  # noqa: F811
    async with SessionLocal() as s:
        u1, u2 = (
            Entidad(nombre=f"U {uuid.uuid4().hex[:6]}", nivel=Alcance.nacional,
                    origen=Origen.manual)
            for _ in range(2)
        )  # fmt: skip
        caso = Caso(
            id=uuid.uuid4(), codigo=codigo_caso(), tipo_origen=TipoOrigen.conflicto,
            titulo="Caso", estado="en_atencion", alcance=Alcance.nacional,
            institucion_propietaria_id=institucion.id, origen=Origen.simat,
            calidad=Calidad.original,
        )  # fmt: skip
        s.add_all([u1, u2, caso])
        await s.flush()
        s.add(Demanda(caso_id=caso.id, numero=1, texto="x", origen=Origen.manual,
                      entidad_responsable_id=u1.id))  # fmt: skip
        await s.commit()
        u1_id, u2_id, caso_id = u1.id, u2.id, caso.id
    ev_id = await _evento(institucion, mundo, caso_id=caso_id)
    primero = await make_user(Rol.entidad, entidad_id=u1_id)
    segundo = await make_user(Rol.entidad, entidad_id=u2_id)
    await login(client, primero.email)
    assert [b["id"] for b in (await client.get("/api/sala/bloqueos")).json()] == [ev_id]
    await client.post("/api/auth/logout")
    await login(client, segundo.email)
    assert (await client.get("/api/sala/bloqueos")).json() == []


async def _ministerio():
    from sqlalchemy import select  # noqa: PLC0415

    from app.models.catalogs import Ministerio  # noqa: PLC0415

    async with SessionLocal() as s:
        return (await s.execute(
            select(Ministerio.codigo, Ministerio.nombre).where(Ministerio.codigo == "educacion")
        )).one()  # fmt: skip


def _notas(*horas):
    ahora = datetime.now(UTC)
    return [{"noticia_id": f"n{h}", "fuente": "M",
             "publicada_at": h and (ahora - timedelta(hours=h)).isoformat()}
            for h in horas]  # fmt: skip


async def test_flagged_medios_item_carries_flag_and_ministry_name(
    client,
    institucion,
    make_user,
    mundo,  # noqa: F811
):
    cod, nombre = await _ministerio()
    assert nombre == "Ministerio de Educación"
    _, objeto, c = _medios(mundo["ine"], _notas(10))
    fuera = await _propuesta(institucion, "medios", objeto,
                             {**c, "fuera_competencia": True, "ministerio": cod})  # fmt: skip
    propia = await _propuesta(institucion, "medios", objeto, c)
    por = {b["id"]: b for b in await _ver(client, make_user)}
    assert por[fuera]["fuera_competencia"] is True and por[fuera]["ministerio"] == nombre
    assert por[propia]["fuera_competencia"] is False and por[propia]["ministerio"] is None


async def test_flagged_medios_expires_72h_after_latest_note_competent_does_not(
    client,
    institucion,
    make_user,
    mundo,  # noqa: F811
):
    _, objeto, c = _medios(mundo["ine"])
    marca = {"fuera_competencia": True, "ministerio": None}
    vieja = await _propuesta(institucion, "medios", objeto,
                             {**c, **marca, "notas": _notas(96, 100)})  # fmt: skip
    fresca = await _propuesta(institucion, "medios", objeto,
                              {**c, **marca, "notas": _notas(96, 5)})  # fmt: skip
    sin_fecha = await _propuesta(institucion, "medios", objeto,
                                 {**c, **marca, "notas": _notas(0)})  # fmt: skip
    propia = await _propuesta(institucion, "medios", objeto, {**c, "notas": _notas(96, 5)})
    # review of B4-53: old news is old news whoever it belongs to and whatever marked it
    propia_vieja = await _propuesta(institucion, "medios", objeto, {**c, "notas": _notas(96)})
    ids = {b["id"] for b in await _ver(client, make_user)}
    assert not ids & {vieja, propia_vieja}
    assert {fresca, sin_fecha, propia} <= ids  # no dates: falls back to created_at (fresh)


async def test_detail_keys_medios_registrado_and_abc(client, institucion, make_user, mundo):  # noqa: F811
    from app.models import CasoActor, Organizacion  # noqa: PLC0415
    from app.models.catalogs import Sector  # noqa: PLC0415
    from app.models.medios import FuenteMedio, Noticia  # noqa: PLC0415

    async with SessionLocal() as s:
        f = FuenteMedio(nombre="M", url_base="https://x.test", estrategia="rss",
                        url_listado="https://x.test/f")  # fmt: skip
        s.add(f)
        await s.flush()
        vieja, nueva = (
            Noticia(fuente_id=f.id, url=f"https://x.test/{uuid.uuid4().hex}", imagen_url=img)
            for img in ("https://x.test/v.jpg", "https://x.test/n.jpg")
        )
        s.add_all([vieja, nueva])
        await s.commit()
    notas = [
        {"noticia_id": str(vieja.id), "fuente": "A", "titulo": "Tv", "url": "u1",
         "publicada_at": f"{AYER}T08:00:00+00:00", "cita": "vieja"},
        {"noticia_id": str(nueva.id), "fuente": "B", "titulo": "Tn", "url": "u2",
         "publicada_at": f"{AYER}T12:00:00+00:00", "cita": "nueva"},
    ]  # fmt: skip
    await _propuesta(institucion, *_medios(mundo["ine"], notas, organizacion="Los Comunarios"))
    await _propuesta(institucion, *_abc())
    async with SessionLocal() as s:
        sector = (await s.scalars(select(Sector))).first()
        caso = Caso(id=uuid.uuid4(), codigo=codigo_caso(), tipo_origen=TipoOrigen.conflicto,
                    titulo="C", estado="en_atencion", alcance=Alcance.nacional,
                    descripcion="d" * 400, institucion_propietaria_id=institucion.id,
                    sector_id=sector.codigo, origen=Origen.manual,
                    calidad=Calidad.original)  # fmt: skip
        org = Organizacion(nombre_normalizado=f"Org {uuid.uuid4().hex[:6]}", origen=Origen.manual)
        s.add_all([caso, org])
        await s.flush()
        s.add(CasoActor(caso_id=caso.id, organizacion_id=org.id, rol=RolActor.demandante))
        await s.commit()
        caso_id, org_nombre, sector_nombre = caso.id, org.nombre_normalizado, sector.nombre
    await _evento(institucion, mundo, caso_id=caso_id)
    por = {b["origen"]: b for b in await _ver(client, make_user)}
    m = por["medios"]
    assert m["organizacion"] == "Los Comunarios" and m["cita"] == "nueva"
    assert m["imagen"] == "https://x.test/n.jpg"
    assert [n["noticia_id"] for n in m["notas"]] == [str(nueva.id), str(vieja.id)]
    assert set(m["notas"][0]) == {"noticia_id", "medio", "titulo", "url", "publicada_at"}
    r = por["registrado"]
    assert r["organizacion"] == org_nombre and r["notas"] == [] and r["imagen"] is None
    assert r["caso"]["organizacion"] == org_nombre and r["caso"]["sector"] == sector_nombre
    assert r["caso"]["descripcion"] == "d" * 300
    a = por["abc"]
    assert (a["organizacion"], a["cita"], a["imagen"], a["notas"]) == (None, None, None, [])


async def test_registered_blockade_born_from_the_press_keeps_its_notes(
    client,
    institucion,
    make_user,
    mundo,  # noqa: F811
):
    from app.models.medios import FuenteMedio, Noticia  # noqa: PLC0415

    async with SessionLocal() as s:
        f = FuenteMedio(nombre=f"M {uuid.uuid4().hex[:6]}", url_base="https://x.test",
                        estrategia="rss", url_listado="https://x.test/f")  # fmt: skip
        s.add(f)
        await s.flush()
        n = Noticia(fuente_id=f.id, url=f"https://x.test/{uuid.uuid4().hex}", titulo="Cierran",
                    publicada_at=datetime.now(UTC), imagen_url="https://x.test/p.jpg")  # fmt: skip
        s.add(n)
        await s.flush()
        prop = Propuesta(agente="medios", objeto_tipo="evento_medios", contenido={
            "institucion_id": str(institucion.id),
            "evento": {"resumen": "Vecinos cierran la ruta", "organizacion": "Junta Vecinal"},
            "notas": [{"noticia_id": str(n.id), "cita": "No pasa nadie"}],
        })  # fmt: skip
        s.add(prop)
        await s.flush()
        n.evento_propuesta_id = prop.id
        await s.commit()
        url, medio = n.url, f.nombre
    eid = await _evento(institucion, mundo, fuentes=[url])
    r = next(b for b in await _ver(client, make_user) if b["id"] == eid)
    assert r["origen"] == "registrado" and r["fuente"]["tipo"] == "manual"
    assert r["fuente"]["medio"] == medio and r["fuente"]["notas"] == 1
    assert r["organizacion"] == "Junta Vecinal" and r["cita"] == "No pasa nadie"
    assert r["imagen"] == "https://x.test/p.jpg" and r["sinopsis"] == "Vecinos cierran la ruta"
    assert [x["titulo"] for x in r["notas"]] == ["Cierran"]
    assert set(r["notas"][0]) == {"noticia_id", "medio", "titulo", "url", "publicada_at"}


async def _aplicada(institucion, agente, objeto, contenido) -> tuple[str, str]:
    """A fact the system applied with the real `intentar`: (proposal id, created event id)."""
    from app.services import aprobacion_automatica, reversion  # noqa: PLC0415
    from tests.test_aprobacion_automatica import _NoMuestra  # noqa: PLC0415

    pid = await _propuesta(institucion, agente, objeto, contenido)
    async with SessionLocal() as s:
        p = await s.get(Propuesta, uuid.UUID(pid))
        assert await aprobacion_automatica.intentar(s, p, _NoMuestra())
        await s.commit()
        filas = await reversion.filas_de(s, p)
    [eid] = [f.objeto_id for f in filas if (f.objeto_tipo, f.accion) == ("evento", "crear")]
    return pid, eid


async def test_applied_press_event_unverified_until_24h(
    monkeypatch,
    client,
    institucion,
    make_user,
    mundo,  # noqa: F811
):
    from app.api import sala as api_sala  # noqa: PLC0415

    _, eid = await _aplicada(institucion, *_medios(mundo["ine"]))
    manual = await _evento(institucion, mundo)
    pend = await _propuesta(institucion, *_abc())
    await login(client, (await make_user(Rol.pantalla)).email)
    base = datetime.now(UTC)
    vistos = {}
    for horas in (23, 25):
        monkeypatch.setattr(api_sala, "ahora", lambda h=horas: base + timedelta(hours=h))
        sala._CACHE.clear()
        body = (await client.get("/api/sala/bloqueos")).json()
        vistos[horas] = {b["id"]: b["sin_verificar"] for b in body}
    assert vistos[23] == {eid: True, manual: False, pend: True}
    assert vistos[25] == {eid: False, manual: False, pend: True}


async def test_confirmed_press_event_is_verified(client, institucion, make_user, mundo):  # noqa: F811
    from app.services import aprobacion_automatica  # noqa: PLC0415

    pid, eid = await _aplicada(institucion, *_medios(mundo["ine"]))
    analista = await make_user(Rol.analista)
    async with SessionLocal() as s:
        await aprobacion_automatica.confirmar(s, await s.get(Propuesta, uuid.UUID(pid)), analista)
        await s.commit()
    [b] = [b for b in await _ver(client, make_user) if b["id"] == eid]
    assert b["sin_verificar"] is False


# ---- block 3 review (B3-31, B3-65) ---------------------------------------------------------


async def test_b3_31_applied_press_blockade_has_a_point_on_the_tv(
    client,
    institucion,
    make_user,
    mundo,  # noqa: F811
):
    async with SessionLocal() as s:
        con = Evento(tipo_evento_id="bloqueo", estado="activo", institucion_id=institucion.id,
                     municipio_ine=mundo["ine"], origen=Origen.ia,
                     inicio=datetime.now(UTC) - timedelta(hours=5))  # fmt: skip
        sin = Evento(tipo_evento_id="bloqueo", estado="activo", institucion_id=institucion.id,
                     origen=Origen.ia, inicio=datetime.now(UTC) - timedelta(hours=5))  # fmt: skip
        s.add_all([con, sin])
        await s.commit()
    por = {b["id"]: b for b in await _ver(client, make_user)}
    b = por[str(con.id)]
    assert b["lat"] is not None and b["lon"] is not None and b["aproximado"] is True
    assert b["titulo"].endswith("sin punto en el mapa")
    # without point and municipality it is listed (the figures count it) but has nowhere to go
    assert (
        por[str(sin.id)]["lat"] is None
        and por[str(sin.id)]["titulo"] == "Bloqueo sin lugar registrado"
    )


async def test_b3_65_pending_press_fact_sits_inside_its_municipality(
    client, institucion, make_user
):
    async with SessionLocal() as s:
        ine = await s.scalar(
            text(
                "SELECT codigo_ine FROM municipio WHERE geom IS NOT NULL "
                "AND NOT ST_Contains(geom, ST_Centroid(geom)) ORDER BY codigo_ine LIMIT 1"
            )
        )
    if ine is None:
        pytest.skip("every municipality of the catalogue holds its own centroid")
    await _propuesta(institucion, *_medios(ine, NOTAS))
    [b] = [x for x in await _ver(client, make_user) if x["origen"] == "medios"]
    async with SessionLocal() as s:
        dentro = await s.scalar(
            text(
                "SELECT ST_Contains(geom, ST_SetSRID(ST_MakePoint(:x, :y), 4326)) "
                "FROM municipio WHERE codigo_ine = :ine"
            ),
            {"x": b["lon"], "y": b["lat"], "ine": ine},
        )
    assert dentro is True


# ---- block 4 review (B4-53, B4-54, B4-66) ---------------------------------------------------


async def _envejecer(pid: str, horas: int) -> None:
    async with SessionLocal() as s:
        p = await s.get(Propuesta, uuid.UUID(pid))
        p.created_at = datetime.now(UTC) - timedelta(hours=horas)
        await s.commit()


async def test_b4_53_press_held_as_old_or_pending_over_72h_leaves_the_wall(
    client,
    institucion,
    make_user,
    mundo,  # noqa: F811
):
    fresca = await _propuesta(institucion, *_medios(mundo["ine"], NOTAS))
    agente, objeto, c = _medios(mundo["ine"], _notas(100))  # held: its news is 4 days old
    retenida = await _propuesta(
        institucion, agente, objeto, {**c, "retenida_por": "nota_vieja"}, "requiere_revision"
    )
    # announced four days ago and nobody answered: its news is not "old" yet (7 days for an
    # announcement), but it has waited more than 72 h
    vieja = await _propuesta(institucion, *_medios(mundo["ine"], _notas(96), estado="anunciado"))
    await _envejecer(vieja, 97)
    ids = {b["id"] for b in await _ver(client, make_user)}
    assert fresca in ids
    assert not ids & {retenida, vieja}


async def test_b4_53_old_pending_fact_stays_while_notes_keep_coming(
    client,
    institucion,
    make_user,
    mundo,  # noqa: F811
):
    reciente = (datetime.now(UTC) - timedelta(hours=1)).isoformat()
    notas = [{"noticia_id": "n1", "fuente": "Medio A", "publicada_at": reciente}]
    pid = await _propuesta(institucion, *_medios(mundo["ine"], notas))
    await _envejecer(pid, 100)
    assert pid in {b["id"] for b in await _ver(client, make_user)}


async def test_b4_54_press_note_times_leave_in_la_paz_time(
    client,
    institucion,
    make_user,
    mundo,  # noqa: F811
):
    notas = [{"noticia_id": "n1", "fuente": "Medio A", "titulo": "T", "url": "u",
              "publicada_at": f"{AYER}T12:25:00+00:00"}]  # fmt: skip
    pid = await _propuesta(institucion, *_medios(mundo["ine"], notas))
    [b] = [b for b in await _ver(client, make_user) if b["id"] == pid]
    assert b["notas"][0]["publicada_at"] == f"{AYER}T08:25:00-04:00"


async def test_b4_66_blockade_the_system_registered_keeps_its_mark_after_24h(
    monkeypatch,
    client,
    institucion,
    make_user,
    mundo,  # noqa: F811
):
    from app.api import sala as api_sala  # noqa: PLC0415
    from app.services import aprobacion_automatica  # noqa: PLC0415

    _, del_sistema = await _aplicada(institucion, *_medios(mundo["ine"]))
    pid, confirmado = await _aplicada(institucion, *_medios(mundo["lejos"]))  # not merged
    manual = await _evento(institucion, mundo, calidad=Calidad.validado)  # as a person's is born
    async with SessionLocal() as s:
        analista = await make_user(Rol.analista)
        await aprobacion_automatica.confirmar(s, await s.get(Propuesta, uuid.UUID(pid)), analista)
        await s.commit()
    await login(client, (await make_user(Rol.pantalla)).email)
    monkeypatch.setattr(api_sala, "ahora", lambda: datetime.now(UTC) + timedelta(hours=30))
    sala._CACHE.clear()
    por = {b["id"]: b for b in (await client.get("/api/sala/bloqueos")).json()}
    assert por[del_sistema]["sin_verificar"] is False  # the 24 h mark is over...
    assert por[del_sistema]["por_sistema"] is True  # ...but nobody of the ministry approved it
    assert por[confirmado]["por_sistema"] is False
    assert por[manual]["por_sistema"] is False


# ---- block 4, shared definitions (B4-01, B4-10, B4-56, B4-64) -------------------------------


async def _caso(institucion, estado="en_atencion") -> Caso:
    async with SessionLocal() as s:
        c = Caso(
            id=uuid.uuid4(), codigo=codigo_caso(), tipo_origen=TipoOrigen.conflicto,
            titulo=f"Caso {estado}", estado=estado, alcance=Alcance.nacional,
            institucion_propietaria_id=institucion.id, origen=Origen.manual,
        )  # fmt: skip
        s.add(c)
        await s.commit()
        return c


async def test_b4_01_blockade_of_a_closed_case_leaves_the_wall_and_vigilancia_stays(
    client,
    institucion,
    make_user,
    mundo,  # noqa: F811
):
    cerrado, vigilancia = (
        await _caso(institucion, "cerrado"),
        await _caso(institucion, "vigilancia"),
    )
    del_cerrado = await _evento(institucion, mundo, caso_id=cerrado.id)
    del_vigilado = await _evento(institucion, mundo, caso_id=vigilancia.id)
    por = {b["id"]: b for b in await _ver(client, make_user)}
    assert del_cerrado not in por
    # the TV words the label from this: a case under watch is not an "active case"
    assert por[del_vigilado]["caso"]["estado"] == "vigilancia"


async def test_b4_10_cifras_is_the_shared_active_blockade_figure(
    client,
    institucion,
    make_user,
    mundo,  # noqa: F811
):
    from app.services import consultas  # noqa: PLC0415

    cerrado = await _caso(institucion, "cerrado")
    await _evento(institucion, mundo)  # road blockade in course
    await _evento(institucion, mundo, estado="intermitente")
    await _evento(institucion, mundo, estado="anunciado")  # announced: not active
    await _evento(institucion, mundo, caso_id=cerrado.id)  # closed case: not active
    async with SessionLocal() as s:  # a building takeover counts too (ruling 2)
        s.add(Evento(tipo_evento_id="toma_instalaciones", estado="activo", origen=Origen.manual,
                     institucion_id=institucion.id, municipio_ine=mundo["ine"],
                     inicio=datetime.now(UTC) - timedelta(hours=3)))  # fmt: skip
        await s.commit()
    await _propuesta(institucion, *_abc())  # a pending report is not a registered measure
    pantalla = await make_user(Rol.pantalla)
    await login(client, pantalla.email)
    r = await client.get("/api/sala/cifras")
    assert r.status_code == 200
    assert r.json()["bloqueos_activos"] == 3
    async with SessionLocal() as s:
        assert r.json()["bloqueos_activos"] == await consultas.bloqueos_activos(s, pantalla)


async def test_b4_56_cifras_overdue_commitments_is_the_dashboard_figure(
    client,
    institucion,
    make_user,
    mundo,  # noqa: F811
):
    from app.models import Acuerdo, Compromiso  # noqa: PLC0415
    from app.models.demanda import EstadoCompromiso  # noqa: PLC0415

    con_bloqueos, sin_bloqueo = await _caso(institucion), await _caso(institucion)
    ayer = datetime.now(UTC).date() - timedelta(days=3)
    async with SessionLocal() as s:
        for caso in (con_bloqueos, sin_bloqueo):
            ac = Acuerdo(caso_id=caso.id, origen=Origen.manual)
            s.add(ac)
            await s.flush()
            s.add(Compromiso(acuerdo_id=ac.id, texto="vencido", fecha_limite=ayer,
                             estado=EstadoCompromiso.pendiente, origen=Origen.manual))  # fmt: skip
        await s.commit()
    for _ in range(2):  # two blockades of one case: its commitment is still one
        await _evento(institucion, mundo, caso_id=con_bloqueos.id)
    await login(client, (await make_user(Rol.pantalla)).email)
    cifras = (await client.get("/api/sala/cifras")).json()
    assert cifras["compromisos_vencidos"] == 2  # one per case, with or without a blockade
    await client.post("/api/auth/logout")
    await login(client, (await make_user(Rol.analista)).email)
    tablero = (await client.get("/api/tablero")).json()
    assert cifras["compromisos_vencidos"] == tablero["indicadores"]["compromisos_vencidos"]


async def test_b4_64_pending_press_march_is_not_drawn_as_a_blockade(
    client,
    institucion,
    make_user,
    mundo,  # noqa: F811
):
    marcha = await _propuesta(institucion, *_medios(mundo["ine"], NOTAS, tipo_evento="marcha"))
    bloqueo = await _propuesta(institucion, *_medios(mundo["ine"], NOTAS))
    ids = {b["id"] for b in await _ver(client, make_user)}
    assert bloqueo in ids and marcha not in ids


async def test_b4_57_blockade_overdue_figures_use_the_shared_sets_like_the_tv3_sheet(
    client,
    institucion,
    make_user,
    mundo,  # noqa: F811
):
    from app.models import Acuerdo, Compromiso  # noqa: PLC0415
    from app.models.demanda import EstadoCompromiso, EstadoDemanda  # noqa: PLC0415

    caso = await _caso(institucion)
    antes = datetime.now(UTC).date() - timedelta(days=4)
    async with SessionLocal() as s:
        ac = Acuerdo(caso_id=caso.id, origen=Origen.manual)
        s.add(ac)
        await s.flush()
        for estado in (EstadoCompromiso.pendiente, EstadoCompromiso.incumplido,
                       EstadoCompromiso.cumplido):  # fmt: skip
            s.add(Compromiso(acuerdo_id=ac.id, texto=estado.value, fecha_limite=antes,
                             estado=estado, origen=Origen.manual))  # fmt: skip
        for n, estado in enumerate((EstadoDemanda.pendiente, EstadoDemanda.incumplida), 1):
            s.add(Demanda(caso_id=caso.id, numero=n, texto=estado.value, plazo=antes,
                          estado=estado, origen=Origen.manual))  # fmt: skip
        await s.commit()
    eid = await _evento(institucion, mundo, caso_id=caso.id)
    await login(client, (await make_user(Rol.pantalla)).email)
    [b] = [b for b in (await client.get("/api/sala/bloqueos")).json() if b["id"] == eid]
    ficha = (await client.get(f"/api/sala/caso/{caso.id}")).json()
    # the broken one counts too: TV 1 and TV 2 said 1 where TV 3's sheet listed 2
    assert b["impacto"]["compromisos_vencidos"] == len(ficha["compromisos_vencidos"]) == 2
    assert b["impacto"]["puntos_vencidos"] == 2


async def _con_vencidos(institucion, estado_caso="en_atencion") -> Caso:
    """A case with two overdue points (one broken) and two overdue commitments (one broken),
    plus a fulfilled one that never counts."""
    from app.models import Acuerdo, Compromiso  # noqa: PLC0415
    from app.models.demanda import EstadoCompromiso, EstadoDemanda  # noqa: PLC0415

    caso = await _caso(institucion, estado_caso)
    antes = datetime.now(UTC).date() - timedelta(days=4)
    async with SessionLocal() as s:
        ac = Acuerdo(caso_id=caso.id, origen=Origen.manual)
        s.add(ac)
        await s.flush()
        for estado in (EstadoCompromiso.pendiente, EstadoCompromiso.incumplido,
                       EstadoCompromiso.cumplido):  # fmt: skip
            s.add(Compromiso(acuerdo_id=ac.id, texto=estado.value, fecha_limite=antes,
                             estado=estado, origen=Origen.manual))  # fmt: skip
        for n, estado in enumerate((EstadoDemanda.pendiente, EstadoDemanda.incumplida), 1):
            s.add(Demanda(caso_id=caso.id, numero=n, texto=estado.value, plazo=antes,
                          estado=estado, origen=Origen.manual))  # fmt: skip
        await s.commit()
    return caso


async def test_b4_57_one_overdue_figure_in_bloqueos_its_detail_and_the_tvs(
    client,
    institucion,
    make_user,
    mundo,  # noqa: F811
):
    caso = await _con_vencidos(institucion)
    eid = await _evento(institucion, mundo, caso_id=caso.id)
    await login(client, (await make_user(Rol.analista)).email)
    [lista] = [b for b in (await client.get("/api/bloqueos")).json() if b["id"] == eid]
    uno = (await client.get(f"/api/bloqueos/{eid}")).json()  # the case sheet reads this one
    detalle = (await client.get(f"/api/bloqueos/{eid}/impacto")).json()
    [tv] = [b for b in (await client.get("/api/sala/bloqueos")).json() if b["id"] == eid]
    ficha_tv3 = (await client.get(f"/api/sala/caso/{caso.id}")).json()
    cifras = [(x["impacto"]["puntos_vencidos"], x["impacto"]["compromisos_vencidos"])
              for x in (lista, uno, tv)]  # fmt: skip
    assert cifras == [(2, 2)] * 3  # the broken point and the broken commitment count
    assert (len(detalle["puntos_vencidos"]), len(detalle["compromisos_vencidos"])) == (2, 2)
    assert len(ficha_tv3["compromisos_vencidos"]) == 2


async def test_b4_57_overdue_items_of_a_closed_case_do_not_count_on_its_blockade(
    client,
    institucion,
    make_user,
    mundo,  # noqa: F811
):
    cerrado = await _con_vencidos(institucion, "cerrado")
    eid = await _evento(institucion, mundo, caso_id=cerrado.id)
    await login(client, (await make_user(Rol.analista)).email)
    b = (await client.get(f"/api/bloqueos/{eid}")).json()
    assert (b["impacto"]["puntos_vencidos"], b["impacto"]["compromisos_vencidos"]) == (0, 0)


async def test_b4_10_cifras_brings_nothing_of_another_institution(
    client,
    institucion,
    make_user,
    mundo,  # noqa: F811
):
    caso = await _con_vencidos(institucion)
    await _evento(institucion, mundo, caso_id=caso.id)
    async with SessionLocal() as s:
        otra = Entidad(nombre=f"Otra {uuid.uuid4().hex[:6]}", nivel=Alcance.nacional,
                       origen=Origen.manual)  # fmt: skip
        s.add(otra)
        await s.commit()
    await login(client, (await make_user(Rol.pantalla, institucion_id=otra.id)).email)
    assert (await client.get("/api/sala/cifras")).json() == {
        "bloqueos_activos": 0, "compromisos_vencidos": 0,
    }  # fmt: skip
    await client.post("/api/auth/logout")
    await login(client, (await make_user(Rol.pantalla)).email)
    propia = (await client.get("/api/sala/cifras")).json()
    assert propia == {"bloqueos_activos": 1, "compromisos_vencidos": 2}


# ---- block 4, review round (rule 6, B4-53, minors) -------------------------------------------


async def test_rev_blockade_the_system_made_from_a_codice_document_carries_the_mark(
    client,
    institucion,
    make_user,
    mundo,  # noqa: F811
):
    """No press or ABC proposal behind it: the system registered it from a document (origen ia,
    `original` until a person validates). It must not read «Registrado por el ministerio»."""
    del_sistema = await _evento(institucion, mundo, origen=Origen.ia, calidad=Calidad.original)
    de_persona = await _evento(institucion, mundo, calidad=Calidad.validado)
    por = {b["id"]: b for b in await _ver(client, make_user)}
    assert por[del_sistema]["por_sistema"] is True
    assert por[de_persona]["por_sistema"] is False


async def test_rev_old_news_without_retention_mark_is_not_on_the_wall(
    client,
    institucion,
    make_user,
    mundo,  # noqa: F811
):
    """Detected now, never run through `intentar` (no `retenida_por`), its only note 40 days old."""
    vieja = (datetime.now(UTC) - timedelta(days=40)).isoformat()
    notas = [{"noticia_id": "n1", "fuente": "Medio A", "titulo": "T", "publicada_at": vieja}]
    pid = await _propuesta(institucion, *_medios(mundo["ine"], notas))
    agente, objeto, c = _medios(mundo["ine"], notas)
    ajena = await _propuesta(
        institucion, agente, objeto, {**c, "fuera_competencia": True, "ministerio": None}
    )
    await login(client, (await make_user(Rol.pantalla)).email)
    mapa = {b["id"] for b in (await client.get("/api/sala/bloqueos")).json()}
    tarjetas = {t["propuesta_id"] for t in (await client.get("/api/sala/noticias")).json()}
    assert not {pid, ajena} & mapa
    assert not {pid, ajena} & tarjetas


async def test_rev_blockade_notice_counts_the_broken_point_and_commitment_too(institucion, mundo):  # noqa: F811
    """`bloqueos._vencidos` also feeds the blockade notice (aviso_bloqueos.texto): same figure
    as the room. Written after the fix: it guards the change, it never failed."""
    from app.core.dates import hoy_la_paz  # noqa: PLC0415
    from app.models.alerta import TipoAlerta  # noqa: PLC0415
    from app.services import aviso_bloqueos  # noqa: PLC0415

    caso = await _con_vencidos(institucion)
    eid = await _evento(institucion, mundo, caso_id=caso.id)
    async with SessionLocal() as s:
        txt = await aviso_bloqueos.texto(
            s, await s.get(Evento, uuid.UUID(eid)), TipoAlerta.bloqueo_diario, hoy_la_paz()
        )
    assert "2 puntos vencidos" in txt and "2 compromisos vencidos" in txt


async def test_follow_up_pending_press_start_is_la_paz_wall_clock(
    client,
    institucion,
    make_user,
    mundo,  # noqa: F811
):
    """A pending press fact without a start of its own takes its detection time: the TV 1 card
    prints the hour as written, so it must leave in La Paz time like the rest (B4-54)."""
    pid = await _propuesta(institucion, *_medios(mundo["ine"], NOTAS))
    [b] = [b for b in await _ver(client, make_user) if b["id"] == pid]
    assert b["desde"].endswith("-04:00")
