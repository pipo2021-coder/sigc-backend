import uuid
from datetime import UTC, datetime

from sqlalchemy import select

from app.core.db import SessionLocal
from app.models import Auditoria, Caso, Evento, Municipio, Seguimiento
from app.models.base import Alcance, Calidad, Origen, Rol
from app.models.caso import TipoOrigen
from tests.conftest import codigo_caso, login


async def _caso(institucion):
    async with SessionLocal() as session:
        caso = Caso(
            id=uuid.uuid4(),
            codigo=codigo_caso(),
            tipo_origen=TipoOrigen.conflicto,
            titulo="Caso",
            estado="en_atencion",
            alcance=Alcance.nacional,
            institucion_propietaria_id=institucion.id,
            origen=Origen.simat,
            calidad=Calidad.original,
        )
        session.add(caso)
        await session.commit()
        return caso


def _seg(**extra):
    base = {"fecha": "2026-10-01", "situacion": "Bloquean la ruta", "fuente_tipo": "prensa"}
    return {**base, **extra}


async def _ine():
    async with SessionLocal() as session:
        return await session.scalar(select(Municipio.codigo_ine).limit(1))


async def test_seguimiento_with_author_audit_and_fase(client, institucion, make_user):
    analista = await make_user(Rol.analista)
    caso = await _caso(institucion)
    await login(client, analista.email)
    r = await client.post(
        f"/api/casos/{caso.id}/seguimientos", json=_seg(fase="confrontacion", tendencia="crece")
    )
    assert r.status_code == 201
    async with SessionLocal() as session:
        s = await session.get(Seguimiento, uuid.UUID(r.json()["id"]))
        assert (s.autor_id, s.origen, s.calidad, s.reactiva) == (
            analista.id, Origen.manual, Calidad.validado, False,
        )  # fmt: skip
        c = await session.get(Caso, caso.id)
        assert (c.fase, c.tendencia, c.calidad) == ("confrontacion", "crece", Calidad.validado)
        acciones = set(
            await session.scalars(
                select(Auditoria.accion).where(
                    Auditoria.objeto_id.in_([str(s.id), str(caso.id)]),
                    Auditoria.usuario_id == analista.id,
                )
            )
        )
    assert {"crear", "actualizar"} <= acciones
    ficha = (await client.get(f"/api/casos/{caso.id}")).json()
    seg = ficha["seguimientos"][0]
    assert seg["autor"] == analista.nombre and seg["fuente_tipo"] == "prensa"
    assert seg["id"] == r.json()["id"] and seg["reactiva"] is False and seg["evento_id"] is None
    assert seg["registrado"].startswith(str(datetime.now(UTC).year))  # orders a day's timeline


async def test_seguimiento_validation(client, institucion, make_user):
    analista = await make_user(Rol.analista)
    caso = await _caso(institucion)
    await login(client, analista.email)
    url = f"/api/casos/{caso.id}/seguimientos"
    assert (await client.post(url, json=_seg(fuente_tipo="rumor"))).status_code == 422
    assert (await client.post(url, json=_seg(fase="inventada"))).status_code == 422
    assert (await client.post(url, json=_seg(situacion="   "))).status_code == 422


async def test_evento_created_and_listed(client, institucion, make_user):
    analista = await make_user(Rol.analista)
    caso = await _caso(institucion)
    ine = await _ine()
    await login(client, analista.email)
    r = await client.post(
        f"/api/casos/{caso.id}/eventos",
        json={"tipo_evento": "enfrentamiento", "estado": "activo", "municipio_ine": ine,
              "inicio": "2026-10-01T10:00:00Z", "ruta": "Ruta 4", "progresiva_km": "12.5"},
    )  # fmt: skip
    assert r.status_code == 201
    async with SessionLocal() as session:
        e = await session.get(Evento, uuid.UUID(r.json()["id"]))
        assert (e.geom, e.origen, e.calidad) == (None, Origen.manual, Calidad.validado)
    ev = (await client.get(f"/api/casos/{caso.id}")).json()["eventos"][0]
    assert ev["tipo_evento"] == "enfrentamiento" and ev["municipio_ine"] == ine
    assert ev["municipio"] and ev["departamento"]
    assert ev["inicio"] == "2026-10-01T06:00:00-04:00"  # La Paz wall clock, not UTC


async def test_evento_validation(client, institucion, make_user):
    analista = await make_user(Rol.analista)
    caso = await _caso(institucion)
    await login(client, analista.email)
    url = f"/api/casos/{caso.id}/eventos"
    base = {"tipo_evento": "bloqueo", "estado": "activo"}
    r = await client.post(url, json={**base, "municipio_ine": "999999"})
    assert r.status_code == 422 and "INE" in r.json()["detail"]
    r = await client.post(
        url, json={**base, "inicio": "2026-10-02T00:00:00Z", "fin": "2026-10-01T00:00:00Z"}
    )
    assert r.status_code == 422
    assert (await client.post(url, json={**base, "tipo_evento": "nada"})).status_code == 422


async def test_patch_evento_state(client, institucion, make_user):
    analista = await make_user(Rol.analista)
    caso = await _caso(institucion)
    await login(client, analista.email)
    e = (
        await client.post(
            f"/api/casos/{caso.id}/eventos", json={"tipo_evento": "bloqueo", "estado": "activo"}
        )
    ).json()
    r = await client.patch(
        f"/api/eventos/{e['id']}", json={"estado": "levantado", "fin": "2026-10-03T00:00:00Z"}
    )
    assert r.status_code == 200
    async with SessionLocal() as session:
        ev = await session.get(Evento, uuid.UUID(e["id"]))
        assert ev.estado == "levantado" and ev.fin == datetime(2026, 10, 3, tzinfo=UTC)


async def test_other_institution_404_and_entity_403(client, institucion, make_user):
    from app.models import Entidad

    caso = await _caso(institucion)
    async with SessionLocal() as session:
        otra = Entidad(nombre="Otra", nivel=Alcance.nacional, origen=Origen.manual)
        session.add(otra)
        await session.commit()
    ajeno = await make_user(Rol.analista, institucion_id=otra.id)
    await login(client, ajeno.email)
    assert (await client.post(f"/api/casos/{caso.id}/seguimientos", json=_seg())).status_code == 404
    enlace = await make_user(Rol.entidad, entidad_id=institucion.id)
    await login(client, enlace.email)
    assert (await client.post(f"/api/casos/{caso.id}/seguimientos", json=_seg())).status_code == 403


async def test_new_catalogs_listed(client, make_user):
    analista = await make_user(Rol.analista)
    await login(client, analista.email)
    c = (await client.get("/api/catalogos")).json()
    assert {x["codigo"] for x in c["fuentes_seguimiento"]} >= {"prensa", "codice", "otra"}
    assert "fuera_de_plazo" in {x["codigo"] for x in c["motivos_incumplimiento"]}


async def _evento(client, caso, **extra):
    r = await client.post(
        f"/api/casos/{caso.id}/eventos",
        json={"tipo_evento": "bloqueo", "estado": "activo", **extra},
    )
    return r.json()["id"]


async def test_patch_evento_validation(client, institucion, make_user):
    analista = await make_user(Rol.analista)
    caso = await _caso(institucion)
    await login(client, analista.email)
    eid = await _evento(client, caso, inicio="2026-10-02T00:00:00Z")
    assert (await client.patch(f"/api/eventos/{eid}", json={"estado": None})).status_code == 422
    r = await client.patch(f"/api/eventos/{eid}", json={"fin": "2026-10-01T00:00:00Z"})
    assert r.status_code == 422
    # naive fin against the stored aware inicio must not raise (naive = La Paz time)
    r = await client.patch(f"/api/eventos/{eid}", json={"fin": "2026-10-01T00:00:00"})
    assert r.status_code == 422
    r = await client.patch(f"/api/eventos/{eid}", json={"fin": "2026-10-05T00:00:00"})
    assert r.status_code == 200
    r = await client.post(
        f"/api/casos/{caso.id}/eventos",
        json={"tipo_evento": "bloqueo", "estado": "activo",
              "inicio": "2026-10-02T00:00:00", "fin": "2026-10-01T00:00:00Z"},
    )  # fmt: skip
    assert r.status_code == 422


async def test_patch_evento_other_institution_404(client, institucion, make_user):
    from app.models import Entidad

    caso = await _caso(institucion)
    analista = await make_user(Rol.analista)
    await login(client, analista.email)
    eid = await _evento(client, caso)
    async with SessionLocal() as session:
        otra = Entidad(nombre="Otra2", nivel=Alcance.nacional, origen=Origen.manual)
        session.add(otra)
        await session.commit()
    ajeno = await make_user(Rol.analista, institucion_id=otra.id)
    await login(client, ajeno.email)
    r = await client.patch(f"/api/eventos/{eid}", json={"estado": "levantado"})
    assert r.status_code == 404


async def test_follow_up_stores_dialogue_type(client, institucion, make_user):
    analista = await make_user(Rol.analista)
    caso = await _caso(institucion)
    await login(client, analista.email)
    r = await client.post(
        f"/api/casos/{caso.id}/seguimientos", json=_seg(tipo_dialogo="mesa_instalada")
    )
    assert r.status_code == 201
    async with SessionLocal() as session:
        s = await session.get(Seguimiento, uuid.UUID(r.json()["id"]))
        assert s.tipo_dialogo.value == "mesa_instalada"
    ficha = (await client.get(f"/api/casos/{caso.id}")).json()
    assert ficha["seguimientos"][0]["tipo_dialogo"] == "mesa_instalada"


async def test_invalid_dialogue_type_422(client, institucion, make_user):
    analista = await make_user(Rol.analista)
    caso = await _caso(institucion)
    await login(client, analista.email)
    r = await client.post(f"/api/casos/{caso.id}/seguimientos", json=_seg(tipo_dialogo="charla"))
    assert r.status_code == 422
