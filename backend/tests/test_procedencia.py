import uuid

from app.core.db import SessionLocal
from app.models import Caso, CasoDocumento, CasoHdr, Documento, Evento, Propuesta
from app.models.base import Alcance, Calidad, Origen, Rol
from app.models.caso import TipoOrigen
from app.models.medios import FuenteMedio, Noticia
from app.services.procedencia import prensa_de_caso, procedencia_casos
from tests.conftest import codigo_caso, login
from tests.test_bloqueos import mundo  # noqa: F401


async def _caso(institucion, origen=Origen.manual, **extra) -> Caso:
    async with SessionLocal() as s:
        c = Caso(id=uuid.uuid4(), codigo=codigo_caso(), tipo_origen=TipoOrigen.pliego,
                 titulo="Caso", estado="en_atencion", alcance=Alcance.nacional,
                 institucion_propietaria_id=institucion.id, origen=origen,
                 calidad=Calidad.original, **extra)  # fmt: skip
        s.add(c)
        await s.commit()
        return c


async def test_procedencia_rules_and_press_note(client, institucion, make_user, mundo):  # noqa: F811
    simat = await _caso(institucion, Origen.simat, simat_id=9_900_000 + uuid.uuid4().int % 90_000)
    codice = await _caso(institucion, Origen.codice)
    manual = await _caso(institucion, Origen.ia)
    mano = await _caso(institucion, Origen.manual)
    subido = await _caso(institucion, Origen.manual)
    prensa = await _caso(institucion, Origen.ia)
    viejo = await _caso(institucion, Origen.manual)  # a press blockade linked later
    async with SessionLocal() as s:
        s.add(CasoHdr(caso_id=codice.id, fuente="codice2", nur="E-1/1", origen="codice"))
        s.add(CasoHdr(caso_id=manual.id, fuente="manual", nur="HR-77", origen="manual"))
        f = FuenteMedio(nombre=f"M {uuid.uuid4().hex[:6]}", url_base="https://x.test",
                        estrategia="rss", url_listado="https://x.test/f")  # fmt: skip
        s.add(f)
        await s.flush()
        n = Noticia(fuente_id=f.id, url=f"https://x.test/{uuid.uuid4().hex}", titulo="Cierran",
                    imagen_url="https://x.test/p.jpg")  # fmt: skip
        s.add(n)
        await s.flush()
        prop = Propuesta(agente="medios", objeto_tipo="evento_medios", contenido={
            "institucion_id": str(institucion.id),
            "evento": {"resumen": "Vecinos cierran la ruta"},
            "notas": [{"noticia_id": str(n.id), "cita": "No pasa nadie"}],
        })  # fmt: skip
        s.add(prop)
        await s.flush()
        n.evento_propuesta_id = prop.id
        for caso_id in (prensa.id, viejo.id):
            s.add(Evento(tipo_evento_id="bloqueo", estado="activo", institucion_id=institucion.id,
                         caso_id=caso_id, municipio_ine=mundo["ine"], origen=Origen.ia,
                         fuentes=[n.url]))  # fmt: skip
        doc = Documento(tipo="pliego", archivo_path="/tmp/x.pdf", sha256=uuid.uuid4().hex * 2)
        s.add(doc)
        await s.flush()
        s.add(CasoDocumento(caso_id=subido.id, documento_id=doc.id, origen="manual"))
        await s.commit()
        medio = f.nombre
        casos = [simat, codice, manual, mano, subido, prensa, viejo]
        por = await procedencia_casos(s, casos)
    assert por[simat.id]["codigo"] == "simat" and por[simat.id]["etiqueta"] == "SIMAT"
    assert por[codice.id] == {"codigo": "codice", "etiqueta": "CÓDICE", "referencia": "HR E-1/1"}
    assert por[manual.id] == {
        "codigo": "manual",
        "etiqueta": "Carga manual",
        "referencia": "HR HR-77",
    }
    assert por[mano.id]["codigo"] == "registro"
    assert por[subido.id] == {
        "codigo": "manual",
        "etiqueta": "Carga manual",
        "referencia": "Documento subido",
    }
    assert por[prensa.id] == {"codigo": "prensa", "etiqueta": "Prensa", "referencia": medio}
    assert por[viejo.id]["codigo"] == "registro"  # the linked press blockade does not rename it
    async with SessionLocal() as s:
        assert await prensa_de_caso(s, mano.id) is None
        p = await prensa_de_caso(s, prensa.id)
    assert p["sinopsis"] == "Vecinos cierran la ruta" and p["imagen"] == "https://x.test/p.jpg"
    assert p["nacio"] and p["bloqueo_id"] and [x["cita"] for x in p["notas"]] == ["No pasa nadie"]
    async with SessionLocal() as s:
        assert (await prensa_de_caso(s, viejo.id))["nacio"] is False
    # and the API carries both
    await login(client, (await make_user(Rol.analista)).email)
    lista = {
        i["id"]: i for i in (await client.get("/api/casos", params={"limit": 200})).json()["items"]
    }
    assert lista[str(prensa.id)]["procedencia"]["etiqueta"] == "Prensa"
    assert lista[str(codice.id)]["procedencia"]["referencia"] == "HR E-1/1"
    ficha = (await client.get(f"/api/casos/{prensa.id}")).json()
    assert (
        ficha["procedencia"]["codigo"] == "prensa"
        and ficha["prensa"]["notas"][0]["titulo"] == "Cierran"
    )
    assert (await client.get(f"/api/casos/{mano.id}")).json()["prensa"] is None
