import itertools
import uuid
from datetime import date
from decimal import Decimal

import pytest
from sqlalchemy import delete, text

from app.core.config import settings
from app.core.db import SessionLocal
from app.models import Caso, Demanda, Entidad, Proyecto
from app.models.base import Alcance, Calidad, Origen, Rol
from app.models.caso import TipoOrigen
from app.services.panorama import trabas, zona
from tests.conftest import codigo_caso, login

HOY = date(2026, 10, 28)
VENCIDO = date(2026, 1, 1)
_ids = itertools.count(9_500_000)
_zonas = itertools.count(0)


@pytest.fixture(autouse=True)
async def _limpiar():
    """test_prisma_import counts every project: leave none behind."""
    yield
    async with SessionLocal() as session:
        await session.execute(delete(Proyecto).where(Proyecto.prisma_id >= 9_500_000))
        await session.commit()


def _vec(*pares) -> list[float]:
    v = [0.0] * 1024
    for i, x in pares:
        v[i] = x
    return v


async def _zona():
    """Three synthetic municipios on the equator, far from Bolivia: A, B ~11 km east, C ~100 km."""
    k = next(_zonas)
    # The tag starts with the run's own counter, not a random draw: the municipio code only has
    # room for its first four characters, and random ones collided over a whole suite.
    x, tag = 10 + 5 * k, f"{k:04X}{uuid.uuid4().hex[:1].upper()}"
    dep = f"PÓTOSÍ {tag}"
    codigos = {n: f"Z{n}{tag[:4]}" for n in "ABC"}
    async with SessionLocal() as session:
        for n, dx in (("A", 0), ("B", 0.2), ("C", 1.0)):
            x0, x1 = x + dx, x + dx + 0.1
            await session.execute(
                text(
                    "INSERT INTO municipio (codigo_ine, nombre, departamento, geom) VALUES "
                    "(:c, :n, :d, ST_Multi(ST_GeomFromText(:g, 4326)))"
                ),
                {
                    "c": codigos[n],
                    "n": f"Mun {n} {tag}",
                    "d": dep,
                    "g": f"POLYGON(({x0} 0,{x1} 0,{x1} 0.1,{x0} 0.1,{x0} 0))",
                },
            )
        await session.commit()
    return codigos, dep


async def test_two_zones_never_share_a_municipio_code(monkeypatch):
    """The code has room for four characters: drawn at random they collided now and then over a
    whole suite (a few hundred zones against 65,536 values) and failed whichever test drew it."""
    monkeypatch.setattr(uuid, "uuid4", lambda: uuid.UUID(int=0))  # the same draw twice
    a, _ = await _zona()
    b, _ = await _zona()
    assert not set(a.values()) & set(b.values())


async def _proyecto(**campos) -> Proyecto:
    async with SessionLocal() as session:
        p = Proyecto(
            prisma_id=next(_ids),
            origen=Origen.prisma,
            calidad=Calidad.original,
            nombre=campos.pop("nombre", "Obra"),
            **campos,
        )
        session.add(p)
        await session.commit()
        return p


async def _caso(institucion_id, municipio_ine=None, demandas=()) -> Caso:
    async with SessionLocal() as session:
        caso = Caso(
            id=uuid.uuid4(),
            codigo=codigo_caso(),
            tipo_origen=TipoOrigen.conflicto,
            titulo="Caso panorama",
            estado="acuerdo",
            alcance=Alcance.municipal,
            institucion_propietaria_id=institucion_id,
            municipio_ine=municipio_ine,
            origen=Origen.manual,
        )
        session.add(caso)
        await session.flush()
        for n, (texto, emb) in enumerate(demandas, 1):
            session.add(
                Demanda(caso_id=caso.id, numero=n, texto=texto, embedding=emb, origen=Origen.manual)
            )
        await session.commit()
        return caso


async def _ver(client, make_user, caso):
    await login(client, (await make_user(Rol.analista)).email)
    return await client.get(f"/api/casos/{caso.id}/inversion")


def _p(**kw) -> Proyecto:
    return Proyecto(**{"estado": "ejecucion", **kw})


async def test_trabas_rules():
    assert trabas(_p(avance_fisico=Decimal(78), avance_financiero=Decimal(40)), HOY, 20) == [
        "desembolso"
    ]
    assert trabas(_p(avance_fisico=Decimal(78), avance_financiero=Decimal(60)), HOY, 20) == []
    assert trabas(_p(avance_fisico=Decimal(78), avance_financiero=None), HOY, 20) == []
    assert trabas(_p(fecha_conclusion=VENCIDO), HOY, 20) == ["fuera_de_plazo"]
    assert trabas(_p(estado="preinversion", fecha_conclusion=VENCIDO), HOY, 20) == []
    assert trabas(_p(estado="conclusion", fecha_conclusion=VENCIDO), HOY, 20) == []
    assert trabas(_p(estado="licitacion"), HOY, 20) == ["licitacion"]
    assert trabas(_p(estado="paralizado", fecha_conclusion=VENCIDO), HOY, 20) == [
        "paralizado",
        "fuera_de_plazo",
    ]
    # Over-100% values are not clean: they never trigger the disbursement rule.
    sucio = _p(
        avance_fisico=Decimal(150),
        avance_financiero=Decimal(10),
        flags_calidad={"avance_fisico_mayor_100": True},
    )
    assert trabas(sucio, HOY, 20) == []
    sucio = _p(
        avance_fisico=Decimal(60),
        avance_financiero=Decimal(30),
        flags_calidad={"avance_financiero_mayor_100": True},
    )
    assert trabas(sucio, HOY, 20) == []


async def test_zona_by_distance():
    codigos, _ = await _zona()
    async with SessionLocal() as session:
        z = await zona(session, codigos["A"], 25)
    assert [c for c, _, _ in z] == [codigos["A"], codigos["B"]]
    assert z[0][2] == 0
    assert 10 < z[1][2] < 12.5


async def test_panorama_blocks_totals_and_reasons(client, make_user, institucion, monkeypatch):
    monkeypatch.setattr("app.services.panorama.hoy_la_paz", lambda: HOY)
    codigos, dep = await _zona()
    agua = _vec((0, 1.0))
    caso = await _caso(
        institucion.id, codigos["A"], [("Agua potable para la comunidad", agua), ("Camino", None)]
    )
    trabado = await _proyecto(
        nombre="Puente", municipio_ine=codigos["B"], estado="ejecucion", sector="TRANSPORTE",
        avance_fisico=Decimal(78), avance_financiero=Decimal(40), inversion_total=Decimal(100),
    )  # fmt: skip
    afin = await _proyecto(
        nombre="Agua", municipio_ine=codigos["B"], estado="ejecucion", sector="AGUA",
        inversion_total=Decimal(50), embedding=_vec((0, 1.0), (1, 0.1)),
    )  # fmt: skip
    lejano_afin = await _proyecto(
        nombre="Riego", municipio_ine=codigos["A"], estado="ejecucion", sector="AGUA",
        inversion_total=Decimal(10), embedding=_vec((0, 0.4), (2, 0.9)),
    )  # fmt: skip
    hecho = await _proyecto(
        nombre="Escuela", municipio_ine=codigos["A"], estado="conclusion", sector="EDUCACION",
        inversion_total=Decimal(30), beneficiarios=120,
    )  # fmt: skip
    pre = await _proyecto(nombre="Estudio", municipio_ine=codigos["A"], estado="preinversion")
    await _proyecto(nombre="Lejos", municipio_ine=codigos["C"], estado="ejecucion")
    await _proyecto(
        nombre="Ausente", municipio_ine=codigos["A"], estado="ejecucion",
        inversion_total=Decimal(999), flags_calidad={"ausente_en_prisma": True},
    )  # fmt: skip
    await _proyecto(nombre="Depto", departamento=dep, estado="ejecucion", inversion_total=7)
    await _proyecto(nombre="Depto 2", departamento=dep, estado="inicio", inversion_total=3)
    await _proyecto(
        nombre="Depto ausente", departamento=dep, inversion_total=100,
        flags_calidad={"ausente_en_prisma": True},
    )  # fmt: skip

    r = await _ver(client, make_user, caso)
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["sin_panorama"] is None
    assert body["radio_km"] == 25
    assert [z["codigo"] for z in body["zona"]] == [codigos["A"], codigos["B"]]

    en_curso = body["en_curso"]
    # Stuck first, then related to the demands, then by distance.
    assert [p["id"] for p in en_curso] == [str(trabado.id), str(afin.id), str(lejano_afin.id)]
    assert en_curso[0]["trabas"] == ["desembolso"]
    assert [p["sector"] for p in en_curso] == ["TRANSPORTE", "AGUA", "AGUA"]
    assert en_curso[0]["municipio"] == body["zona"][1]["nombre"]
    assert 10 < en_curso[0]["distancia_km"] < 12.5
    assert en_curso[1]["afin"]["demanda_numero"] == 1
    assert en_curso[1]["afin"]["similitud"] > 0.9
    assert en_curso[2]["afin"] is None and en_curso[2]["distancia_km"] == 0
    assert "embedding" not in en_curso[1]

    assert [p["id"] for p in body["concluidos"]] == [str(hecho.id)]
    assert body["concluidos"][0]["beneficiarios"] == 120
    assert [p["id"] for p in body["preinversion"]] == [str(pre.id)]

    totales = body["totales"]
    por_estado = {t["estado"]: (t["n"], float(t["inversion"])) for t in totales["por_estado"]}
    assert por_estado == {
        "ejecucion": (3, 160.0), "conclusion": (1, 30.0), "preinversion": (1, 0.0),
    }  # fmt: skip
    por_sector = {t["sector"]: t["n"] for t in totales["por_sector"]}
    assert por_sector == {"TRANSPORTE": 1, "AGUA": 2, "EDUCACION": 1, None: 1}
    assert body["departamentales"]["n"] == 2
    assert float(body["departamentales"]["inversion"]) == 10.0


async def test_sin_panorama(client, make_user, institucion):
    caso = await _caso(institucion.id)
    body = (await _ver(client, make_user, caso)).json()
    assert body["sin_panorama"] == "El caso no tiene municipio."
    assert body["en_curso"] == [] and body["zona"] == []

    async with SessionLocal() as session:
        await session.execute(
            text(
                "INSERT INTO municipio (codigo_ine, nombre, departamento) "
                "VALUES ('ZSG001', 'Sin geom', 'X') ON CONFLICT DO NOTHING"
            )
        )
        await session.commit()
    caso = await _caso(institucion.id, "ZSG001")
    body = (await _ver(client, make_user, caso)).json()
    assert body["sin_panorama"] == "El municipio no tiene límites cargados en el catálogo."


async def test_foreign_case_is_404(client, make_user):
    async with SessionLocal() as session:
        ajena = Entidad(nombre=f"Ajena {uuid.uuid4().hex[:6]}", nivel=Alcance.nacional,
                        origen=Origen.manual)  # fmt: skip
        session.add(ajena)
        await session.commit()
    caso = await _caso(ajena.id)
    assert (await _ver(client, make_user, caso)).status_code == 404


async def test_sin_estado_block_adds_up(client, make_user, institucion):
    codigos, _ = await _zona()
    caso = await _caso(institucion.id, codigos["A"])
    sin = await _proyecto(municipio_ine=codigos["A"], flags_calidad={"sin_estado": True})
    dos = await _proyecto(municipio_ine=codigos["B"], flags_calidad={"varios_estados": True})
    otros = await _proyecto(municipio_ine=codigos["A"], estado="otros")
    await _proyecto(municipio_ine=codigos["A"], estado="ejecucion")
    body = (await _ver(client, make_user, caso)).json()
    motivos = {p["id"]: p["motivo"] for p in body["sin_estado"]}
    assert motivos == {
        str(sin.id): "Sin estado en PRISMA",
        str(dos.id): "Dos estados marcados en PRISMA",
        str(otros.id): "Estado otros",
    }
    bloques = ("concluidos", "en_curso", "preinversion", "sin_estado")
    assert (
        sum(len(body[b]) for b in bloques)
        == sum(t["n"] for t in body["totales"]["por_estado"])
        == 4
    )


async def test_project_in_zone_by_any_of_its_municipios(client, make_user, institucion):
    codigos, _ = await _zona()
    caso = await _caso(institucion.id, codigos["A"])
    segundo = await _proyecto(
        nombre="Segundo", municipio_ine=codigos["C"], estado="ejecucion",
        flags_calidad={"municipios": [codigos["C"], codigos["B"]]},
    )  # fmt: skip
    ambos = await _proyecto(
        nombre="Ambos", municipio_ine=codigos["B"], estado="ejecucion",
        flags_calidad={"municipios": [codigos["B"], codigos["A"]]},
    )  # fmt: skip
    await _proyecto(
        nombre="Fuera", municipio_ine=codigos["C"], estado="ejecucion",
        flags_calidad={"municipios": [codigos["C"]]},
    )  # fmt: skip
    body = (await _ver(client, make_user, caso)).json()
    items = {p["id"]: p for p in body["en_curso"]}
    assert set(items) == {str(segundo.id), str(ambos.id)}
    nombre_b = body["zona"][1]["nombre"]
    assert items[str(segundo.id)]["municipio"] == nombre_b
    assert 10 < items[str(segundo.id)]["distancia_km"] < 12.5
    assert items[str(ambos.id)]["distancia_km"] == 0
    assert items[str(ambos.id)]["municipio"] == body["zona"][0]["nombre"]


async def test_departamentales_match_raw_department_text(client, make_user, institucion):
    codigos, dep = await _zona()
    caso = await _caso(institucion.id, codigos["A"])
    crudo = f"  potosi {dep.split()[1].lower()} "
    await _proyecto(departamento=crudo, estado="ejecucion", inversion_total=Decimal(5))
    body = (await _ver(client, make_user, caso)).json()
    assert body["departamentales"]["n"] == 1


async def test_afinidad_threshold_default(client, make_user, institucion):
    assert settings.prisma_afinidad_umbral == 0.55
    codigos, _ = await _zona()
    caso = await _caso(institucion.id, codigos["A"], [("Agua", _vec((0, 1.0)))])

    def con_similitud(s: float) -> list[float]:
        return _vec((0, s), (1, (1 - s * s) ** 0.5))

    bajo = await _proyecto(
        nombre="Bajo", municipio_ine=codigos["A"], estado="ejecucion", embedding=con_similitud(0.53)
    )
    alto = await _proyecto(
        nombre="Alto", municipio_ine=codigos["A"], estado="ejecucion", embedding=con_similitud(0.57)
    )
    items = {p["id"]: p for p in (await _ver(client, make_user, caso)).json()["en_curso"]}
    assert items[str(bajo.id)]["afin"] is None
    assert items[str(alto.id)]["afin"]["demanda_numero"] == 1
