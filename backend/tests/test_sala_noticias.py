import uuid
from datetime import UTC, datetime, timedelta

from app.core.db import SessionLocal
from app.models import Municipio, Propuesta
from app.models.base import Rol
from app.models.medios import FuenteMedio, Noticia
from tests.conftest import login
from tests.test_bloqueos import mundo  # noqa: F401
from tests.test_sala_bloqueos import AYER, _medios, _propuesta


async def _fuente() -> tuple[uuid.UUID, str]:
    nombre = f"Medio {uuid.uuid4().hex[:6]}"
    async with SessionLocal() as s:
        f = FuenteMedio(nombre=nombre, url_base="https://x.test", estrategia="rss",
                        url_listado="https://x.test/feed")  # fmt: skip
        s.add(f)
        await s.commit()
        return f.id, nombre


async def _noticia(fuente_id, prop_id=None, cuerpo="Cuerpo de la nota", publicada=None) -> str:
    async with SessionLocal() as s:
        n = Noticia(fuente_id=fuente_id, url=f"https://x.test/{uuid.uuid4().hex}", titulo="T",
                    cuerpo=cuerpo, publicada_at=publicada,
                    evento_propuesta_id=uuid.UUID(prop_id) if prop_id else None)  # fmt: skip
        s.add(n)
        await s.commit()
        return str(n.id)


def _nota(nid, fuente, hora, cita=None):
    return {"noticia_id": nid, "fuente": fuente, "titulo": f"T{hora}", "url": "u",
            "publicada_at": f"{AYER}T{hora:02d}:00:00+00:00", "cita": cita,
            "estado": "activo"}  # fmt: skip


async def _ver(client, make_user, url="/api/sala/noticias", **kw):
    await login(client, (await make_user(Rol.pantalla, **kw)).email)
    return await client.get(url)


async def test_one_card_per_fact_with_latest_note_first(client, institucion, make_user, mundo):  # noqa: F811
    notas = [_nota("a", "A", 8), _nota("b", "B", 12)]
    pid = await _propuesta(institucion, *_medios(mundo["ine"], notas))
    body = (await _ver(client, make_user)).json()
    cards = [c for c in body if c["propuesta_id"] == pid]
    assert len(cards) == 1
    c = cards[0]
    assert [n["noticia_id"] for n in c["notas"]] == ["b", "a"]
    assert c["medio"] == "B" and c["titulo"] == "T12" and c["lugar"] == "Plaza"
    assert c["tipo_evento"] == "bloqueo" and c["estado"] == "activo"
    assert c["fuera_competencia"] is False and c["ministerio"] is None
    assert c["imagen"] is None and c["organizacion"] is None


async def test_card_and_note_carry_image_and_organisation(client, institucion, make_user, mundo):  # noqa: F811
    fid, nombre = await _fuente()
    pid = str(uuid.uuid4())
    nid = await _noticia(fid, pid, publicada=datetime(2026, 11, 5, 9, tzinfo=UTC))
    async with SessionLocal() as s:
        n = await s.get(Noticia, uuid.UUID(nid))
        n.imagen_url = "https://x.test/foto.jpg"
        await s.commit()
    p = _medios(mundo["ine"], [_nota(nid, nombre, 9)], organizacion="Federación X")
    async with SessionLocal() as s:
        s.add(Propuesta(id=uuid.UUID(pid), agente=p[0], objeto_tipo=p[1], estado="pendiente",
                        contenido={"institucion_id": str(institucion.id), **p[2]}))  # fmt: skip
        await s.commit()
    await login(client, (await make_user(Rol.pantalla)).email)
    card = next(
        c for c in (await client.get("/api/sala/noticias")).json() if c["propuesta_id"] == pid
    )
    assert card["imagen"] == "https://x.test/foto.jpg" and card["organizacion"] == "Federación X"
    b = (await client.get(f"/api/sala/noticias/{nid}")).json()
    assert b["imagen"] == "https://x.test/foto.jpg" and b["organizacion"] == "Federación X"


async def test_discarded_notes_do_not_appear(client, institucion, make_user, mundo):  # noqa: F811
    notas = [_nota("a", "A", 8)]
    malos = [
        await _propuesta(institucion, *_medios(mundo["ine"], notas), estado="rechazada"),
        await _propuesta(institucion, *_medios(mundo["ine"], notas), estado="reemplazada"),
        await _propuesta(institucion, "medios", "evento_medios", {"evento": None, "notas": notas}),
    ]
    viejo = await _propuesta(institucion, *_medios(mundo["ine"], notas))
    async with SessionLocal() as s:
        p = await s.get(Propuesta, uuid.UUID(viejo))
        p.created_at = datetime.now(UTC) - timedelta(hours=30)
        await s.commit()
    ids = {c["propuesta_id"] for c in (await _ver(client, make_user)).json()}
    assert not ids & {*malos, viejo}


async def test_en_mapa_true_when_geometry_or_approved(client, institucion, make_user, mundo):  # noqa: F811
    async with SessionLocal() as s:
        s.add(Municipio(codigo_ine="T4SG1", nombre="Sin geom", departamento="X"))
        await s.commit()
    notas = [_nota("a", "A", 8)]
    con = await _propuesta(institucion, *_medios(mundo["ine"], notas))
    sin = await _propuesta(institucion, *_medios("T4SG1", notas))
    apr = await _propuesta(institucion, *_medios("T4SG1", notas), estado="aprobada")
    por = {c["propuesta_id"]: c for c in (await _ver(client, make_user)).json()}
    assert (por[con]["en_mapa"], por[sin]["en_mapa"], por[apr]["en_mapa"]) == (True, False, True)


async def test_nota_returns_body_and_cita(client, institucion, make_user, mundo):  # noqa: F811
    fid, nombre = await _fuente()
    pid = str(uuid.uuid4())
    nid = await _noticia(fid, pid, publicada=datetime(2026, 11, 5, 9, tzinfo=UTC))
    p = _medios(mundo["ine"], [_nota(nid, nombre, 9, cita="la cita")])
    async with SessionLocal() as s:
        s.add(Propuesta(id=uuid.UUID(pid), agente=p[0], objeto_tipo=p[1], estado="pendiente",
                        contenido={"institucion_id": str(institucion.id), **p[2]}))  # fmt: skip
        await s.commit()
    r = await _ver(client, make_user, f"/api/sala/noticias/{nid}")
    assert r.status_code == 200
    b = r.json()
    assert b["cuerpo"] == "Cuerpo de la nota" and b["cita"] == "la cita"
    assert b["medio"] == nombre and b["resumen"] == "Medios: bloqueo" and b["noticia_id"] == nid


async def test_nota_other_institution_404(client, institucion, make_user, mundo):  # noqa: F811
    fid, nombre = await _fuente()
    pid = str(uuid.uuid4())
    nid = await _noticia(fid, pid)
    p = _medios(mundo["ine"], [_nota(nid, nombre, 9)])
    async with SessionLocal() as s:
        s.add(Propuesta(id=uuid.UUID(pid), agente=p[0], objeto_tipo=p[1], estado="pendiente",
                        contenido={"institucion_id": str(uuid.uuid4()), **p[2]}))  # fmt: skip
        await s.commit()
    r = await _ver(client, make_user, f"/api/sala/noticias/{nid}")
    assert r.status_code == 404 and r.json()["detail"] == "Nota no disponible."


async def test_empty_body_is_null_not_missing(client, institucion, make_user, mundo):  # noqa: F811
    fid, nombre = await _fuente()
    pid = str(uuid.uuid4())
    nid = await _noticia(fid, pid, cuerpo="")
    p = _medios(mundo["ine"], [_nota(nid, nombre, 9)])
    async with SessionLocal() as s:
        s.add(Propuesta(id=uuid.UUID(pid), agente=p[0], objeto_tipo=p[1], estado="pendiente",
                        contenido={"institucion_id": str(institucion.id), **p[2]}))  # fmt: skip
        await s.commit()
    b = (await _ver(client, make_user, f"/api/sala/noticias/{nid}")).json()
    assert "cuerpo" in b and b["cuerpo"] is None and b["cita"] is None


async def test_user_without_institution_gets_empty_feed(client, institucion, make_user, mundo):  # noqa: F811
    await _propuesta(institucion, *_medios(mundo["ine"], [_nota("a", "A", 8)]))
    r = await _ver(client, make_user, institucion_id=None)
    assert r.status_code == 200 and r.json() == []
    r = await client.get(f"/api/sala/noticias/{uuid.uuid4()}")
    assert r.status_code == 404


async def test_entidad_gets_no_feed_and_no_note(client, institucion, make_user, mundo):  # noqa: F811
    fuente, nombre = await _fuente()
    pid = await _propuesta(institucion, *_medios(mundo["ine"], [_nota("a", nombre, 8)]))
    nid = await _noticia(fuente, pid)
    await login(client, (await make_user(Rol.entidad, entidad_id=institucion.id)).email)
    assert (await client.get("/api/sala/noticias")).json() == []
    assert (await client.get(f"/api/sala/noticias/{nid}")).status_code == 404


async def test_flagged_card_carries_flag_and_ministry_name(
    client,
    institucion,
    make_user,
    mundo,  # noqa: F811
):
    from sqlalchemy import select  # noqa: PLC0415

    from app.models.catalogs import Ministerio  # noqa: PLC0415

    async with SessionLocal() as s:
        nombre = await s.scalar(select(Ministerio.nombre).where(Ministerio.codigo == "educacion"))
    _, objeto, c = _medios(mundo["ine"], [_nota("a", "A", 9)])
    pid = await _propuesta(institucion, "medios", objeto,
                           {**c, "fuera_competencia": True, "ministerio": "educacion"})  # fmt: skip
    cards = {x["propuesta_id"]: x for x in (await _ver(client, make_user)).json()}
    assert cards[pid]["fuera_competencia"] is True and cards[pid]["ministerio"] == nombre


async def test_card_marks_pending_and_system_applied_not_human_approved(
    client,
    institucion,
    make_user,
    mundo,  # noqa: F811
):
    from tests.test_sala_bloqueos import _aplicada  # noqa: PLC0415

    sistema, _ = await _aplicada(institucion, *_medios(mundo["ine"]))
    pendiente = await _propuesta(institucion, *_medios(mundo["ine"]))
    persona = await _propuesta(institucion, *_medios(mundo["ine"]), estado="aprobada")
    marcas = {c["propuesta_id"]: c["sin_verificar"] for c in (await _ver(client, make_user)).json()}
    assert marcas == {sistema: True, pendiente: True, persona: False}


async def test_confirmed_press_card_is_verified(client, institucion, make_user, mundo):  # noqa: F811
    from app.services import aprobacion_automatica  # noqa: PLC0415
    from tests.test_sala_bloqueos import _aplicada  # noqa: PLC0415

    pid, _ = await _aplicada(institucion, *_medios(mundo["ine"]))
    analista = await make_user(Rol.analista)
    async with SessionLocal() as s:
        await aprobacion_automatica.confirmar(s, await s.get(Propuesta, uuid.UUID(pid)), analista)
        await s.commit()
    [c] = (await _ver(client, make_user)).json()
    assert c["sin_verificar"] is False


# ---- block 4 review (B4-53, B4-54, B4-55) ---------------------------------------------------


def _nota_at(nid, cuando):
    return {"noticia_id": nid, "fuente": "A", "titulo": nid, "url": "u",
            "publicada_at": cuando.isoformat(), "cita": None, "estado": "activo"}  # fmt: skip


async def _creada_hace(pid: str, horas: int) -> None:
    async with SessionLocal() as s:
        p = await s.get(Propuesta, uuid.UUID(pid))
        p.created_at = datetime.now(UTC) - timedelta(hours=horas)
        await s.commit()


async def test_b4_53_press_held_as_old_news_is_not_a_card(client, institucion, make_user, mundo):  # noqa: F811
    vieja = _nota_at("a", datetime.now(UTC) - timedelta(days=5))  # held: its news is old
    agente, objeto, c = _medios(mundo["ine"], [vieja])
    retenida = await _propuesta(
        institucion, agente, objeto, {**c, "retenida_por": "nota_vieja"}, "requiere_revision"
    )
    assert retenida not in {c["propuesta_id"] for c in (await _ver(client, make_user)).json()}


async def test_b4_55_fact_stays_while_notes_keep_coming_and_orders_by_last_note(
    client,
    institucion,
    make_user,
    mundo,  # noqa: F811
):
    ahora = datetime.now(UTC)
    sigue = await _propuesta(
        institucion, *_medios(mundo["ine"], [_nota_at("x", ahora - timedelta(minutes=10))])
    )
    nuevo = await _propuesta(
        institucion, *_medios(mundo["ine"], [_nota_at("y", ahora - timedelta(hours=2))])
    )
    # a blockade of two weeks ago whose last stored note is five minutes old
    fid, nombre = await _fuente()
    largo = str(uuid.uuid4())
    reciente = ahora - timedelta(minutes=5)
    nid = await _noticia(fid, largo, publicada=reciente)
    agente, objeto, c = _medios(mundo["ine"], [_nota_at(nid, reciente)])
    async with SessionLocal() as s:
        s.add(Propuesta(id=uuid.UUID(largo), agente=agente, objeto_tipo=objeto, estado="aprobada",
                        contenido={"institucion_id": str(institucion.id), **c}))  # fmt: skip
        await s.commit()
    await _creada_hace(largo, 14 * 24)
    await _creada_hace(sigue, 25)
    await _creada_hace(nuevo, 3)
    ids = [c["propuesta_id"] for c in (await _ver(client, make_user)).json()]
    assert [i for i in ids if i in (largo, sigue, nuevo)] == [largo, sigue, nuevo]


async def test_b4_54_card_and_note_times_are_la_paz_wall_clock(
    client,
    institucion,
    make_user,
    mundo,  # noqa: F811
):
    fid, nombre = await _fuente()
    pid = str(uuid.uuid4())
    publicada = datetime.fromisoformat(f"{AYER}T12:25:00+00:00")
    nid = await _noticia(fid, pid, publicada=publicada)
    agente, objeto, c = _medios(mundo["ine"], [_nota_at(nid, publicada)])
    async with SessionLocal() as s:
        s.add(Propuesta(id=uuid.UUID(pid), agente=agente, objeto_tipo=objeto, estado="pendiente",
                        contenido={"institucion_id": str(institucion.id), **c}))  # fmt: skip
        await s.commit()
    await login(client, (await make_user(Rol.pantalla)).email)
    card = next(
        c for c in (await client.get("/api/sala/noticias")).json() if c["propuesta_id"] == pid
    )
    la_paz = f"{AYER}T08:25:00-04:00"
    assert card["publicada_at"] == la_paz and card["notas"][0]["publicada_at"] == la_paz
    assert (await client.get(f"/api/sala/noticias/{nid}")).json()["publicada_at"] == la_paz


async def test_b4_64_a_march_is_a_card_but_not_on_the_map(client, institucion, make_user, mundo):  # noqa: F811
    notas = [_nota_at("a", datetime.now(UTC) - timedelta(minutes=5))]
    marcha = await _propuesta(institucion, *_medios(mundo["ine"], notas, tipo_evento="marcha"))
    aplicada = await _propuesta(
        institucion, *_medios(mundo["ine"], notas, tipo_evento="marcha"), estado="aprobada"
    )
    bloqueo = await _propuesta(institucion, *_medios(mundo["ine"], notas))
    por = {c["propuesta_id"]: c for c in (await _ver(client, make_user)).json()}
    assert (por[marcha]["en_mapa"], por[aplicada]["en_mapa"], por[bloqueo]["en_mapa"]) == (
        False, False, True,
    )  # fmt: skip


async def test_rev_cards_are_memoised_per_institution_role_and_unit(
    client,
    institucion,
    make_user,
    mundo,  # noqa: F811
):
    notas = [_nota_at("a", datetime.now(UTC) - timedelta(minutes=5))]
    una = await _propuesta(institucion, *_medios(mundo["ine"], notas))
    await login(client, (await make_user(Rol.pantalla)).email)
    antes = [c["propuesta_id"] for c in (await client.get("/api/sala/noticias")).json()]
    otra = await _propuesta(institucion, *_medios(mundo["ine"], notas))
    despues = [c["propuesta_id"] for c in (await client.get("/api/sala/noticias")).json()]
    assert una in antes and antes == despues and otra not in despues  # same 20 s memo
    await client.post("/api/auth/logout")
    await login(client, (await make_user(Rol.analista)).email)  # another role: its own entry
    assert otra in [c["propuesta_id"] for c in (await client.get("/api/sala/noticias")).json()]
