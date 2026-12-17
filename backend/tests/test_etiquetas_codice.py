from datetime import datetime
from uuid import uuid4

from sqlalchemy import select

from app.core.db import SessionLocal
from app.integrations.codice import recorrido, verificar_sql
from app.integrations.codice.recorrido import Paso
from app.models import Cargo, Caso, CasoHdr, Entidad, Etiqueta, Propuesta
from app.models.base import Alcance, Origen
from app.models.cargo import NivelCargo
from app.models.caso import TipoOrigen
from app.services.cargo_oficina import vincular
from app.services.etiquetas import _necesita_codice
from app.services.etiquetas_codice import etiquetar_derivacion
from tests.conftest import codigo_caso

AHORA = datetime(2026, 10, 1)


def paso(i, de, a, estado=1, accion=1, texto=""):
    return Paso(i, de, a, estado, accion, AHORA, texto)


class FakeConn:
    def __init__(self, filas, fuente="codice2"):
        self.filas, self.fuente = filas, fuente

    def cursor(self):
        return self

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        pass

    def execute(self, sql, args=None):
        verificar_sql(sql)
        assert sql.count("%s") == 1 and args == ("N1",)

    def fetchall(self):
        return self.filas


def fila(i, de, a, estado=1, accion=1, obs="", prov=""):
    return {
        "id": i, "id_de_oficina": de, "id_a_oficina": a, "estado": estado, "accion": accion,
        "fecha_emision": AHORA, "observacion": obs, "proveido": prov,
    }  # fmt: skip


def test_area_atendida_skips_devolved_office():
    pasos = [paso(1, 1, 10), paso(2, 10, 1, estado=9), paso(3, 1, 20)]
    assert recorrido.area_atendida(pasos) == 20


def test_complementar_devolution_is_not_a_miss():
    pasos = [paso(1, 1, 10), paso(2, 10, 1, accion=9, texto="Falta adjuntar anexos")]
    assert recorrido.es_complementar(pasos[1])
    assert recorrido.area_atendida(pasos) == 10


def test_pending_receipt_step_is_a_kept_derivation():
    """Estado 3 is "sent, not yet received", not a return; a later return still drops it."""
    assert recorrido.areas_atendidas([paso(1, 1, 10, estado=3)]) == {10}
    devuelto = [paso(1, 1, 10, estado=3), paso(2, 10, 1, estado=9)]
    assert recorrido.areas_atendidas(devuelto) == set()
    devuelto = [paso(1, 1, 10, estado=3), paso(2, 10, 1, accion=9)]
    assert recorrido.areas_atendidas(devuelto) == set()


def test_ingreso_office_is_skipped(monkeypatch):
    monkeypatch.setattr("app.core.config.settings.codice_oficinas_ingreso", "5")
    assert recorrido.area_atendida([paso(1, 1, 10), paso(2, 10, 5)]) == 10


async def _cargo(inst, oficina):
    async with SessionLocal() as s:
        c = Cargo(
            nombre="Director", unidad=None, nivel=NivelCargo.direccion,
            institucion_id=inst.id, codice_oficina_id=oficina,
        )  # fmt: skip
        s.add(c)
        await s.commit()
        return c


async def _propuesta(cargo_ids, nur="N1", **extra):
    async with SessionLocal() as s:
        puntos = [{"cargo_id": str(c)} for c in cargo_ids]
        contenido = ({"nur": nur} if nur else {}) | {"puntos": puntos}
        p = Propuesta(agente="x", objeto_tipo="y", contenido=contenido, **extra)
        s.add(p)
        await s.commit()
        return p


async def test_correct_derivation_labelled_true(institucion):
    c = await _cargo(institucion, 20)
    p = await _propuesta([c.id])
    conn = FakeConn([fila(1, 1, 10), fila(2, 10, 1, estado=9), fila(3, 1, 20)])
    async with SessionLocal() as s:
        e = await etiquetar_derivacion(s, conn, p)
    assert e.correcta is True and e.fuente == "codice"
    assert e.detalle["puntos"][0]["oficina"] == 20


async def test_wrong_point_makes_proposal_false(institucion):
    bien, mal = await _cargo(institucion, 20), await _cargo(institucion, 30)
    p = await _propuesta([bien.id, mal.id])
    async with SessionLocal() as s:
        e = await etiquetar_derivacion(s, FakeConn([fila(1, 1, 20)]), p)
    assert e.correcta is False


async def test_unmapped_office_gives_no_label(institucion):
    c = await _cargo(institucion, None)
    p = await _propuesta([c.id])
    async with SessionLocal() as s:
        assert await etiquetar_derivacion(s, FakeConn([fila(1, 1, 20)]), p) is None
        assert await etiquetar_derivacion(s, FakeConn([]), p) is None


async def test_vincular_exact_names_only(institucion):
    async with SessionLocal() as s:
        ofis = [(1, "DIRECCIÓN DE RIEGO"), (2, "Dirección de Agua"), (3, "dirección de agua")]
        for oid, nombre in ofis:
            s.add(
                Entidad(
                    nombre=nombre,
                    nivel=Alcance.nacional,
                    origen=Origen.codice,
                    padre_id=institucion.id,
                    codice_oficina_id=oid,
                )  # fmt: skip
            )
        for u in ["Dirección de Riego", "Dirección de Riego y más", "Dirección de Agua"]:
            s.add(
                Cargo(nombre=u, unidad=u, nivel=NivelCargo.direccion, institucion_id=institucion.id)
            )
        await s.commit()
        assert await vincular(s) == 1
        await s.commit()
        got = {
            c.unidad: c.codice_oficina_id
            for c in await s.scalars(select(Cargo).where(Cargo.institucion_id == institucion.id))
        }
    assert got == {
        "Dirección de Riego": 1,
        "Dirección de Riego y más": None,
        "Dirección de Agua": None,
    }


async def test_codice_replaces_analyst_label(institucion):
    c = await _cargo(institucion, 20)
    p = await _propuesta([c.id])
    async with SessionLocal() as s:
        s.add(Etiqueta(propuesta_id=p.id, fuente="analista", correcta=False, detalle={}))
        await s.commit()
        e = await etiquetar_derivacion(s, FakeConn([fila(1, 1, 20)]), p)
        await s.commit()
        assert e.fuente == "codice" and e.correcta is True
        n = len((await s.scalars(select(Etiqueta).where(Etiqueta.propuesta_id == p.id))).all())
        assert n == 1
        # a codice label is never touched again
        otra = FakeConn([fila(1, 1, 99)])
        assert (await etiquetar_derivacion(s, otra, p)).correcta is True


async def test_nur_from_case_when_missing_in_contenido(institucion, sin_aplicacion_automatica):
    c = await _cargo(institucion, 20)
    async with SessionLocal() as s:
        caso = Caso(
            codigo=codigo_caso(), tipo_origen=TipoOrigen.pliego, titulo="Caso nur",
            estado="recibido", alcance=Alcance.nacional,
            institucion_propietaria_id=institucion.id, origen=Origen.manual,
        )  # fmt: skip
        s.add(caso)
        await s.flush()
        s.add(CasoHdr(caso_id=caso.id, fuente="codice2", nur="N1", origen="manual"))
        await s.commit()
    p = await _propuesta([c.id], nur=None, objeto_id=caso.id)
    async with SessionLocal() as s:
        e = await etiquetar_derivacion(s, FakeConn([fila(1, 1, 20)]), p)
    assert e is not None and e.correcta is True


def test_falta_de_competencia_is_not_complementar():
    for t in ["Falta de competencia, se devuelve", "No corresponde a esta unidad", "adjunto nota"]:
        assert not recorrido.es_complementar(paso(1, 1, 2, texto=t))
    assert recorrido.es_complementar(paso(1, 1, 2, texto="Faltan documentos de respaldo"))
    assert recorrido.es_complementar(paso(1, 1, 2, texto="Favor subsanar y complementar"))


def test_devolution_back_to_sender_gives_no_area():
    pasos = [paso(1, 1, 10), paso(2, 10, 1, estado=9)]
    assert recorrido.area_atendida(pasos) is None
    assert recorrido.areas_atendidas(pasos) == set()


async def test_multi_area_pliego_each_point_in_kept_set(institucion):
    a, b = await _cargo(institucion, 20), await _cargo(institucion, 30)
    p = await _propuesta([a.id, b.id])
    conn = FakeConn([fila(1, 1, 20), fila(2, 1, 30)])
    async with SessionLocal() as s:
        e = await etiquetar_derivacion(s, conn, p)
    assert e.correcta is True and e.detalle["area_atendida"] == 30


async def test_forward_to_sub_office_counts_as_right(institucion):
    async with SessionLocal() as s:
        padre = Entidad(
            nombre="Dir X", nivel=Alcance.nacional, origen=Origen.codice, codice_oficina_id=7020
        )
        s.add(padre)
        await s.flush()
        s.add(
            Entidad(
                nombre="Unidad X1",
                nivel=Alcance.nacional,
                origen=Origen.codice,
                padre_id=padre.id,
                codice_oficina_id=7021,
            )  # fmt: skip
        )
        await s.commit()
    c = await _cargo(institucion, 7020)
    p = await _propuesta([c.id])
    async with SessionLocal() as s:
        e = await etiquetar_derivacion(s, FakeConn([fila(1, 1, 7021)]), p)
    assert e.correcta is True


async def test_skipped_points_recorded(institucion):
    ok, sin = await _cargo(institucion, 20), await _cargo(institucion, None)
    p = await _propuesta([ok.id, sin.id])
    async with SessionLocal() as s:
        e = await etiquetar_derivacion(s, FakeConn([fila(1, 1, 20)]), p)
    assert e.detalle["omitidos"] == [str(sin.id)]


async def test_complementar_devolution_through_etiquetar(institucion):
    c = await _cargo(institucion, 20)
    p = await _propuesta([c.id])
    conn = FakeConn([fila(1, 1, 20), fila(2, 20, 1, estado=9, obs="Falta firma en el documento")])
    async with SessionLocal() as s:
        e = await etiquetar_derivacion(s, conn, p)
    assert e.correcta is True


async def test_several_hdr_first_wins(institucion):
    c = await _cargo(institucion, 20)
    async with SessionLocal() as s:
        caso = Caso(
            codigo=codigo_caso(), tipo_origen=TipoOrigen.pliego, titulo="Caso nur2",
            estado="recibido", alcance=Alcance.nacional,
            institucion_propietaria_id=institucion.id, origen=Origen.manual,
        )  # fmt: skip
        s.add(caso)
        await s.flush()
        for nur in ("N1", "N2"):  # FakeConn only answers N1
            s.add(
                CasoHdr(
                    id=uuid4(), caso_id=caso.id, fuente=uuid4().hex[:8], nur=nur, origen="manual"
                )
            )
            await s.flush()
        await s.commit()
    p = await _propuesta([c.id], nur=None, objeto_id=caso.id)
    async with SessionLocal() as s:
        from app.services.etiquetas_codice import _nur

        got = await _nur(s, p)
        hdrs = (
            await s.scalars(select(CasoHdr).where(CasoHdr.caso_id == caso.id).order_by(CasoHdr.id))
        ).all()
    assert got == hdrs[0].nur


async def test_vincular_skips_blank_names(institucion):
    async with SessionLocal() as s:
        s.add(
            Entidad(
                nombre="  ",
                nivel=Alcance.nacional,
                origen=Origen.codice,
                padre_id=institucion.id,
                codice_oficina_id=7050,
            )  # fmt: skip
        )
        s.add(
            Cargo(
                nombre="X", unidad="  ", nivel=NivelCargo.direccion, institucion_id=institucion.id
            )
        )
        await s.commit()
        assert await vincular(s) == 0


async def test_competencia_proposal_gets_codice_label(institucion):
    """competencia_demanda keeps one derivation at the top level of its content: one point."""
    c = await _cargo(institucion, 20)
    async with SessionLocal() as s:
        p = Propuesta(
            agente="competencia", objeto_tipo="competencia_demanda",
            contenido={"nur": "N1", "cargo_id": str(c.id), "fuera_de_competencia": False,
                       "justificacion": "Es suyo.", "confianza": 0.9},
        )  # fmt: skip
        s.add(p)
        await s.commit()
    assert _necesita_codice(p)
    async with SessionLocal() as s:
        e = await etiquetar_derivacion(s, FakeConn([fila(1, 1, 20)]), p)
    assert e.fuente == "codice" and e.correcta is True
    assert e.detalle["puntos"][0]["cargo_id"] == str(c.id)


OFICINA_COCA = (
    "DIRECCIÓN GENERAL DE DESARROLLO INTEGRAL DE LAS COMUNIDADES PRODUCTORAS DE LA HOJA DE COCA"
)
UNIDAD_COCA = (
    "DIRECCIÓN GENERAL DE DESARROLLO INTEGRAL DE COMUNIDADES PRODUCTORAS DE LA HOJA DE COCA"
)


async def test_vincular_ignores_articles_and_prepositions(institucion):
    """A cargo's unit name and the CÓDICE office may differ only by "las"/"de" etc. (real
    mismatch found on 2026-11-01: "DE COMUNIDADES" vs "DE LAS COMUNIDADES")."""
    async with SessionLocal() as s:
        s.add(
            Entidad(
                nombre=OFICINA_COCA,
                nivel=Alcance.nacional,
                origen=Origen.codice,
                padre_id=institucion.id,
                codice_oficina_id=402,
            )  # fmt: skip
        )
        s.add(
            Cargo(
                nombre="Director(a) General de Desarrollo Integral",
                unidad=UNIDAD_COCA,
                nivel=NivelCargo.direccion,
                institucion_id=institucion.id,
            )  # fmt: skip
        )
        await s.commit()
        assert await vincular(s) == 1
        await s.commit()
        c = await s.scalar(select(Cargo).where(Cargo.unidad == UNIDAD_COCA))
        assert c.codice_oficina_id == 402


async def test_vincular_ignores_punctuation(institucion):
    """Second real mismatch (2026-11-01): "SERVICIOS, CALIDAD" vs "SERVICIOS Y CALIDAD"."""
    async with SessionLocal() as s:
        s.add(
            Entidad(
                nombre="DIRECCIÓN GENERAL DE SERVICIOS, CALIDAD INDUSTRIAL Y MANUFACTURA",
                nivel=Alcance.nacional,
                origen=Origen.codice,
                padre_id=institucion.id,
                codice_oficina_id=19,
            )  # fmt: skip
        )
        s.add(
            Cargo(
                nombre="Director(a) General de Servicios y Calidad Industrial y Manufactura",
                unidad="DIRECCIÓN GENERAL DE SERVICIOS Y CALIDAD INDUSTRIAL Y MANUFACTURA",
                nivel=NivelCargo.direccion,
                institucion_id=institucion.id,
            )  # fmt: skip
        )
        await s.commit()
        assert await vincular(s) == 1


async def test_codice_label_judges_entity_points(institucion):
    sigla, sin_oficina, ajena = (f"E{uuid4().hex[:6]}" for _ in range(3))
    async with SessionLocal() as s:
        for sg, oficina in ((sigla, 615), (sin_oficina, None), (ajena, 616)):
            s.add(
                Entidad(
                    nombre=sg,
                    sigla=sg,
                    nivel=Alcance.nacional,
                    origen=Origen.codice,
                    bajo_tuicion=True,
                    codice_oficina_id=oficina,
                    codice_fuente=f"t{uuid4().hex[:6]}",
                )  # fmt: skip
            )
        await s.commit()
    c = await _cargo(institucion, 20)
    async with SessionLocal() as s:
        puntos = [{"cargo_id": str(c.id)}, {"entidad_sigla": sigla}, {"entidad_sigla": sin_oficina}]
        p = Propuesta(agente="x", objeto_tipo="y", contenido={"nur": "N1", "puntos": puntos})
        s.add(p)
        await s.commit()
        e = await etiquetar_derivacion(s, FakeConn([fila(1, 1, 20), fila(2, 1, 615)]), p)
        assert e.correcta is True
        assert {"entidad_sigla": sigla, "oficina": 615, "correcta": True} in e.detalle["puntos"]
        assert e.detalle["omitidos"] == [sin_oficina]
        contenido = {"nur": "N1", "puntos": [{"entidad_sigla": ajena}]}
        p2 = Propuesta(agente="x", objeto_tipo="y", contenido=contenido)
        s.add(p2)
        await s.commit()
        e2 = await etiquetar_derivacion(s, FakeConn([fila(1, 1, 615)]), p2)
        assert e2.correcta is False


async def test_v2_proposal_uses_v2_office_ids(institucion, monkeypatch):
    from app.integrations.codice import FUENTE_V2

    async with SessionLocal() as s:
        padre = Entidad(
            nombre="Dir V2", nivel=Alcance.nacional, origen=Origen.codice,
            codice_v2_oficina_id=9020,
        )  # fmt: skip
        s.add(padre)
        await s.flush()
        s.add(
            Entidad(
                nombre="Unidad V2",
                nivel=Alcance.nacional,
                origen=Origen.codice,
                padre_id=padre.id,
                codice_v2_oficina_id=9021,
            )  # fmt: skip
        )
        c = Cargo(
            nombre="Director", nivel=NivelCargo.direccion, institucion_id=institucion.id,
            codice_v2_oficina_id=9020,
        )  # fmt: skip
        s.add(c)
        await s.commit()
    async with SessionLocal() as s:
        p = Propuesta(
            agente="x", objeto_tipo="y",
            contenido={"nur": "N1", "fuente": FUENTE_V2, "puntos": [{"cargo_id": str(c.id)}]},
        )  # fmt: skip
        s.add(p)
        await s.commit()
    async with SessionLocal() as s:  # a v1 connection does not label a v2 proposal
        assert await etiquetar_derivacion(s, FakeConn([fila(1, 1, 9021)]), p) is None
    monkeypatch.setattr(
        "app.integrations.codice.v2.leer_recorrido", lambda conn, nur: [paso(1, 1, 9021)]
    )
    async with SessionLocal() as s:
        e = await etiquetar_derivacion(s, FakeConn([], fuente=FUENTE_V2), p)
    assert e.correcta is True and e.detalle["puntos"][0]["oficina"] == 9020
    assert e.detalle["fuente"] == FUENTE_V2
