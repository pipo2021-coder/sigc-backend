import uuid

import httpx
from sqlalchemy import select

from app.core.db import SessionLocal
from app.integrations.medios.ingestar import ingestar, ingestar_notas
from app.models.medios import EstadoNoticia, FuenteMedio, Noticia
from tests.test_medios_lector import ARTICULO


async def test_ingests_known_hosts_reopens_closed_notes_and_skips_the_rest():
    host = f"https://www.m{uuid.uuid4().hex[:8]}.test"
    async with SessionLocal() as s:
        f = FuenteMedio(nombre=f"M {host[12:20]}", url_base=host, estrategia="html",
                        url_listado=f"{host}/l")  # fmt: skip
        s.add(f)
        await s.flush()
        cerrada = Noticia(fuente_id=f.id, url=f"{host}/vieja", titulo="v", cuerpo="c" * 500,
                          estado=EstadoNoticia.sin_conflicto)  # fmt: skip
        propuesta = Noticia(fuente_id=f.id, url=f"{host}/propuesta", titulo="p",
                            cuerpo="c" * 500, estado=EstadoNoticia.detectada,
                            evento_propuesta_id=uuid.uuid4())  # fmt: skip
        s.add_all([cerrada, propuesta])
        await s.commit()
        ids_previos = (cerrada.id, propuesta.id)

    def responder(req: httpx.Request) -> httpx.Response:
        return (
            httpx.Response(404) if req.url.path == "/caida" else httpx.Response(200, text=ARTICULO)
        )

    urls = [f"{host}/nota-1", f"{host}/vieja", f"{host}/propuesta", f"{host}/caida",
            "https://otro-medio.test/x"]  # fmt: skip
    async with (
        SessionLocal() as s,
        httpx.AsyncClient(transport=httpx.MockTransport(responder)) as c,
    ):
        ids = await ingestar(s, c, urls)
    async with SessionLocal() as s:
        nueva = await s.scalar(select(Noticia).where(Noticia.url == f"{host}/nota-1"))
        assert nueva.estado == EstadoNoticia.nueva and nueva.titulo and nueva.cuerpo
        assert nueva.imagen_url  # the fixture article carries its og:image
        assert set(ids) == {
            nueva.id,
            ids_previos[0],
        }  # the closed one is reopened, not the proposed
        reabierta = await s.get(Noticia, ids_previos[0])
        assert reabierta.estado == EstadoNoticia.nueva and reabierta.evento_propuesta_id is None
        assert (await s.get(Noticia, ids_previos[1])).estado == EstadoNoticia.detectada
        assert await s.scalar(select(Noticia).where(Noticia.url == f"{host}/caida")) is None


async def test_ingests_notes_written_out_in_a_file():
    nombre = f"M {uuid.uuid4().hex[:8]}"
    async with SessionLocal() as s:
        s.add(FuenteMedio(nombre=nombre, url_base="https://x.test", estrategia="html",
                          url_listado="https://x.test/l"))  # fmt: skip
        await s.commit()
    url = f"https://x.test/{uuid.uuid4().hex}"
    notas = [
        {"fuente": nombre, "url": url, "titulo": "Cierran la ruta", "cuerpo": "c" * 300,
         "publicada_at": "2026-03-04T10:00:00-04:00", "imagen_url": "https://x.test/f.jpg"},
        {"fuente": "Medio que no existe", "url": "https://y.test/1", "titulo": "t", "cuerpo": "c"},
    ]  # fmt: skip
    async with SessionLocal() as s:
        ids = await ingestar_notas(s, notas)
        otra_vez = await ingestar_notas(s, notas)  # same file twice: no duplicate, same id
    async with SessionLocal() as s:
        n = await s.scalar(select(Noticia).where(Noticia.url == url))
    assert ids == [n.id] and otra_vez == [n.id]
    assert n.estado == EstadoNoticia.nueva and n.titulo == "Cierran la ruta"
    assert n.publicada_at.isoformat() == "2026-03-04T14:00:00+00:00"
    assert n.imagen_url == "https://x.test/f.jpg"
