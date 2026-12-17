import uuid
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import select

from app.core.db import SessionLocal
from app.models import Auditoria, Entidad, Evento, Propuesta
from app.models.base import Origen, Rol
from app.models.medios import EstadoNoticia, FuenteMedio, Noticia
from app.workers import medios_tasks
from tests.conftest import login
from tests.test_bloqueos import mundo  # noqa: F401
from tests.test_medios_aprobacion import duena  # noqa: F401  (B3-51: notes are the owner's)


@pytest.fixture
def cola(monkeypatch):
    llamadas: list = []
    monkeypatch.setattr(medios_tasks.detectar, "delay", lambda: llamadas.append(1))
    return llamadas


def _u() -> str:
    return uuid.uuid4().hex[:8]


async def _noticia(estado=EstadoNoticia.detectada, titulo=None, imagen=None, **kw) -> Noticia:
    async with SessionLocal() as s:
        f = FuenteMedio(
            nombre=f"Medio {_u()}", url_base=f"https://{_u()}.test", estrategia="rss",
            url_listado="https://x.test/rss",
        )  # fmt: skip
        s.add(f)
        await s.flush()
        n = Noticia(
            fuente_id=f.id, url=f"https://{_u()}.test/n", titulo=titulo or f"Nota {_u()}",
            estado=estado, imagen_url=imagen, publicada_at=datetime.now(UTC), **kw,
        )  # fmt: skip
        s.add(n)
        await s.commit()
        return n


def _nota(n: Noticia, medio="M", cita=None) -> dict:
    return {
        "noticia_id": str(n.id), "fuente": medio, "titulo": n.titulo, "url": n.url,
        "publicada_at": n.publicada_at.isoformat(), "cita": cita, "estado": "activo",
    }  # fmt: skip


async def _propuesta(
    institucion, notas, estado="pendiente", ine=None, correccion=None, **extra
) -> str:
    ev = {"tipo_evento": "bloqueo", "estado": "activo", "inicio": "2026-11-05",
          "municipio_ine": ine, "lugar_texto": "Plaza", "resumen": "Bloqueo",
          "organizacion": None}  # fmt: skip
    async with SessionLocal() as s:
        p = Propuesta(
            agente="medios", objeto_tipo="evento_medios", estado=estado, correccion=correccion,
            contenido={"institucion_id": str(institucion.id), "evento": ev, "notas": notas,
                       "cobertura": 1, "caso_sugerido": None, **extra},
        )  # fmt: skip
        s.add(p)
        await s.commit()
        return str(p.id)


async def _como(client, make_user, rol=Rol.analista):
    await login(client, (await make_user(rol)).email)


async def test_detecciones_default_filters_and_shape(client, institucion, make_user, mundo):  # noqa: F811
    n1 = await _noticia(imagen="https://img.test/a.jpg")
    n2 = await _noticia()
    n3 = await _noticia()
    otra = Entidad(nombre=f"Otra {_u()}", nivel=institucion.nivel, origen=Origen.manual)
    async with SessionLocal() as s:
        s.add(otra)
        await s.commit()
    ok = await _propuesta(institucion, [_nota(n1, "A", "cita-1"), _nota(n2, "B")], ine=mundo["ine"])
    fuera = await _propuesta(
        institucion, [_nota(n3)], fuera_competencia=True, ministerio="educacion"
    )
    aprob = await _propuesta(institucion, [_nota(n3)], estado="aprobada")
    ajena = await _propuesta(otra, [_nota(n3)])
    async with SessionLocal() as s:
        ev = Evento(
            tipo_evento_id="bloqueo", estado="activo", institucion_id=institucion.id,
            municipio_ine=mundo["ine"], origen=Origen.manual, fuentes=[n2.url],
            inicio=datetime.now(UTC) - timedelta(days=1),
        )  # fmt: skip
        s.add(ev)
        await s.commit()
        ev_id = str(ev.id)
    await _como(client, make_user)

    r = await client.get("/api/medios/detecciones?limit=200")
    ids = {i["id"]: i for i in r.json()["items"]}
    # Álvaro, 09/11/2026: another ministry's march is in the inbox by default, like on the map.
    assert ok in ids and fuera in ids and aprob not in ids and ajena not in ids
    d = ids[ok]
    assert d["estado"] == "pendiente" and d["fuera_competencia"] is False
    assert d["imagen"] == "https://img.test/a.jpg"
    imgs = {n["medio"]: n["imagen"] for n in d["notas"]}
    assert imgs == {"A": "https://img.test/a.jpg", "B": None}
    assert d["cita"] == "cita-1" and d["evento"]["tipo_nombre"] and d["evento"]["municipio"]
    assert d["evento"]["inicio"] == "2026-11-05"
    assert d["bloqueo"]["id"] == ev_id and d["bloqueo"]["dias"].startswith("día")
    assert d["bloqueo"]["caso"] is None

    r = await client.get("/api/medios/detecciones?estado=todas&competencia=todas&limit=200")
    ids = {i["id"]: i for i in r.json()["items"]}
    assert {ok, fuera, aprob} <= set(ids) and ajena not in ids
    assert ids[fuera]["fuera_competencia"] and ids[fuera]["ministerio"]["codigo"] == "educacion"
    assert ids[fuera]["ministerio"]["nombre"]

    r = await client.get("/api/medios/detecciones?competencia=otro&limit=200")
    assert fuera in {i["id"] for i in r.json()["items"]} and ok not in {
        i["id"] for i in r.json()["items"]
    }
    r = await client.get("/api/medios/detecciones?estado=aprobada&limit=200")
    assert aprob in {i["id"] for i in r.json()["items"]}


async def test_detecciones_dias_window(client, institucion, make_user):
    n = await _noticia()
    pid = await _propuesta(institucion, [_nota(n)])
    async with SessionLocal() as s:
        p = await s.get(Propuesta, uuid.UUID(pid))
        p.created_at = datetime.now(UTC) - timedelta(days=10)
        await s.commit()
    await _como(client, make_user)
    r = await client.get("/api/medios/detecciones?dias=5&limit=200")
    assert pid not in {i["id"] for i in r.json()["items"]}
    r = await client.get("/api/medios/detecciones?dias=30&limit=200")
    assert pid in {i["id"] for i in r.json()["items"]}


async def test_noticias_filters(client, make_user, duena):  # noqa: F811
    marca = _u()
    a = await _noticia(EstadoNoticia.sin_conflicto, titulo=f"Zeta {marca} uno")
    b = await _noticia(EstadoNoticia.otro_ministerio, titulo=f"Zeta {marca} dos",
                       ministerio_competente="educacion")  # fmt: skip
    await _como(client, make_user)
    r = await client.get(f"/api/medios/noticias?q={marca}")
    assert {i["id"] for i in r.json()["items"]} == {str(a.id), str(b.id)}
    r = await client.get(f"/api/medios/noticias?q={marca}&estado=otro_ministerio")
    items = r.json()["items"]
    assert [i["id"] for i in items] == [str(b.id)]
    assert items[0]["ministerio"]["codigo"] == "educacion"
    assert items[0]["medio"].startswith("Medio ") and r.json()["total"] == 1
    assert (await client.get("/api/medios/noticias?estado=nada")).status_code == 422


async def test_reprocesar(client, make_user, cola, duena):  # noqa: F811
    n = await _noticia(
        EstadoNoticia.sin_conflicto, evento_propuesta_id=uuid.uuid4(), cuerpo="Texto de la nota"
    )  # with its text: nothing to download again
    det = await _noticia(EstadoNoticia.detectada)
    await _como(client, make_user)
    r = await client.post(f"/api/medios/noticias/{n.id}/reprocesar")
    assert r.status_code == 202 and r.json() == {"estado": "nueva"} and cola == [1]
    async with SessionLocal() as s:
        fila = await s.get(Noticia, n.id)
        assert fila.estado == EstadoNoticia.nueva and fila.evento_propuesta_id is None
        assert fila.en_cola_desde is not None  # B3-48: its wait starts over
        assert await s.scalar(select(Auditoria.id).where(Auditoria.accion == "reprocesar").limit(1))
    r = await client.post(f"/api/medios/noticias/{det.id}/reprocesar")
    assert r.status_code == 409 and cola == [1]
    assert (await client.post(f"/api/medios/noticias/{uuid.uuid4()}/reprocesar")).status_code == 404


@pytest.mark.parametrize("urls", [[], [f"https://a.test/{i}" for i in range(6)]])
async def test_ingestar_validation(client, make_user, urls, duena):  # noqa: F811
    await _como(client, make_user)
    assert (await client.post("/api/medios/ingestar", json={"urls": urls})).status_code == 422


async def test_ingestar_happy_path(client, make_user, cola, monkeypatch, duena):  # noqa: F811
    n = await _noticia(EstadoNoticia.nueva)
    desconocida = f"https://{_u()}.invalid/x"
    llamado = {}

    class Cliente:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return None

    async def falso(session, client, urls, fallos=None):
        llamado["urls"] = urls
        return [n.id]

    monkeypatch.setattr("app.api.medios.crear_cliente", Cliente)
    monkeypatch.setattr("app.api.medios.ingestar", falso)
    await _como(client, make_user)
    r = await client.post("/api/medios/ingestar", json={"urls": [n.url, desconocida]})
    assert r.status_code == 202
    assert r.json() == {"nuevas": 1, "omitidas": [desconocida], "fallidas": []} and cola == [1]
    assert llamado["urls"] == [n.url, desconocida]


async def test_consulta_is_forbidden(client, make_user):
    await _como(client, make_user, Rol.consulta)
    for m, u, kw in [
        ("get", "/api/medios/detecciones", {}),
        ("get", "/api/medios/noticias", {}),
        ("post", f"/api/medios/noticias/{uuid.uuid4()}/reprocesar", {}),
        ("post", "/api/medios/ingestar", {"json": {"urls": ["https://a.test/x"]}}),
    ]:
        assert (await getattr(client, m)(u, **kw)).status_code == 403


async def test_detecciones_show_the_analyst_correction(client, institucion, make_user, mundo):  # noqa: F811
    from app.models import Municipio  # noqa: PLC0415

    async with SessionLocal() as s:
        otro = await s.scalar(
            select(Municipio)
            .where(Municipio.codigo_ine != mundo["ine"])
            .order_by(Municipio.codigo_ine)
        )
    n = await _noticia(titulo="Corregida")
    pid = await _propuesta(
        institucion, [_nota(n)], estado="corregida", ine=mundo["ine"],
        correccion={"municipio_ine": otro.codigo_ine, "estado": "intermitente", "caso_id": None},
    )  # fmt: skip
    await login(client, (await make_user(Rol.analista)).email)
    r = await client.get(
        "/api/medios/detecciones", params={"estado": "todas", "competencia": "todas"}
    )
    d = next(x for x in r.json()["items"] if x["id"] == pid)
    assert d["evento"]["municipio_ine"] == otro.codigo_ine
    assert d["evento"]["municipio"] == otro.nombre and d["evento"]["estado"] == "intermitente"
    assert d["evento"]["tipo_evento"] == "bloqueo"  # untouched fields keep the detector's reading


async def test_detections_list_flags_system_applied(client, institucion, make_user, mundo):  # noqa: F811
    from tests.test_sala_bloqueos import _aplicada, _medios  # noqa: PLC0415

    sistema, _ = await _aplicada(institucion, *_medios(mundo["ine"]))
    pendiente = await _propuesta(institucion, [_nota(await _noticia())])
    persona = await _propuesta(institucion, [_nota(await _noticia())], estado="aprobada")
    await _como(client, make_user)
    r = await client.get("/api/medios/detecciones?estado=todas&competencia=todas&limit=200")
    marcas = {
        i["id"]: (i["aplicada_por_sistema"], i["sin_verificar"])
        for i in r.json()["items"]
        if i["id"] in (sistema, pendiente, persona)
    }
    assert marcas == {sistema: (True, True), pendiente: (False, True), persona: (False, False)}
    # Spec decision 4: what the system applied and nobody confirmed waits in "Por revisar" too
    r = await client.get("/api/medios/detecciones?estado=por_revisar&competencia=todas&limit=200")
    ids = {i["id"] for i in r.json()["items"]}
    assert {sistema, pendiente} <= ids and persona not in ids
