import copy
import logging
import uuid

import pytest
from sqlalchemy import select

from app.agents import llm
from app.agents.classifier.agent import run as classify
from app.agents.classifier.schema import ClasificacionV3  # noqa: F401
from app.agents.competencia.schema import Competencia
from app.agents.detector.agent import run as detect
from app.core.config import settings
from app.core.db import SessionLocal
from app.integrations.simat.extract import load_mysql
from app.models import Cargo, Caso, Demanda, Entidad, Etiqueta, Propuesta, StagingSimatCaso
from app.models.base import Alcance, Origen
from app.models.caso import TipoOrigen
from app.models.propuesta import EstadoPropuesta
from app.services import ejemplos
from app.services.ejemplos import (
    ENCABEZADO,
    MAX_BLOQUE,
    RUIDO,
    con_ejemplos,
    ejemplos_para,
)
from tests.conftest import codigo_caso
from tests.test_agente_riesgo import CITA, _caso, _evaluar
from tests.test_agente_riesgo import _salida as _salida_riesgo
from tests.test_agente_riesgo import llm_falso as llm_falso_riesgo  # noqa: F401
from tests.test_classifier import VALIDA, normalize_only
from tests.test_competencia import _proponer, _salida, llm_falso  # noqa: F401
from tests.test_detector import PLIEGO, _doc, _hdr
from tests.test_detector import _llm as _llm_detector
from tests.test_detector import limpio as _limpio_detector  # noqa: F401
from tests.test_escalamiento import _escenario
from tests.test_simat_mysql import FakeConn


@pytest.fixture(autouse=True)
def activos(monkeypatch):
    monkeypatch.setattr(settings, "ejemplos_activos", True)


async def _corregida(demanda_id, cargo_id):
    async with SessionLocal() as s:
        p = Propuesta(
            agente="competencia",
            objeto_tipo="competencia_demanda",
            objeto_id=demanda_id,
            contenido={"cargo_id": None},
            estado=EstadoPropuesta.corregida,
            correccion={"cargo_id": str(cargo_id)},
        )
        s.add(p)
        await s.commit()
        return p


async def _ej(institucion, **kw):
    async with SessionLocal() as s:
        return await ejemplos_para(
            s, "competencia", "competencia_demanda", institucion_id=institucion.id, **kw
        )


async def _otro_caso(institucion):
    """A second case of the same institution with its own corrected proposal."""
    async with SessionLocal() as s:
        caso = Caso(
            id=uuid.uuid4(), codigo=codigo_caso(), tipo_origen=TipoOrigen.acuerdo,
            titulo="Otro caso", estado="acuerdo", alcance=Alcance.nacional,
            institucion_propietaria_id=institucion.id, origen=Origen.manual,
        )  # fmt: skip
        s.add(caso)
        await s.flush()
        d2 = Demanda(caso_id=caso.id, numero=1, texto="Asfaltado otro", origen=Origen.manual)
        s.add(d2)
        await s.commit()
    return d2, await _corregida(d2.id, uuid.uuid4())


async def test_examples_appended_after_user_text(institucion, llm_falso):  # noqa: F811
    _, d, dire, *_ = await _escenario(institucion, competente=False)
    _, corr = await _otro_caso(institucion)
    llamadas = llm_falso(_salida(dire.id))
    await _proponer(d.id)
    usuario = llamadas[0][1]
    assert usuario.index("DEMANDA:") < usuario.index(ENCABEZADO)
    assert str(corr.correccion["cargo_id"]) in usuario.split(ENCABEZADO)[1]
    assert "Respuesta correcta" in usuario


async def test_examples_same_institution_only(institucion):
    _, mia = await _otro_caso(institucion)
    async with SessionLocal() as s:
        otra = Entidad(
            nombre=f"Otra {uuid.uuid4().hex[:6]}", nivel=Alcance.nacional, origen=Origen.manual
        )
        s.add(otra)
        await s.commit()
    _, d3, dire3, *_ = await _escenario(otra, competente=False)
    await _corregida(d3.id, dire3.id)
    ej = await _ej(institucion)
    assert [e.propuesta_id for e in ej] == [mia.id]


async def test_own_object_never_an_example(institucion, llm_falso):  # noqa: F811
    caso, d, dire, *_ = await _escenario(institucion, competente=False)
    propia = await _corregida(d.id, dire.id)
    assert (await _ej(institucion))[0].propuesta_id == propia.id  # it is a candidate...
    assert await _ej(institucion, excluir_objeto_id=d.id) == []  # ...but not for itself
    assert await _ej(institucion, excluir_caso_id=caso.id) == []  # nor for its case
    llamadas = llm_falso(_salida(dire.id))
    p = await _proponer(d.id)
    assert ENCABEZADO not in llamadas[0][1] and p.contenido["ejemplos"] == []


async def test_entrada_truncated(institucion):
    d2, _ = await _otro_caso(institucion)
    async with SessionLocal() as s:
        (await s.get(Demanda, d2.id)).texto = "x" * 5_000
        await s.commit()
    assert len((await _ej(institucion))[0].entrada) == 2_000


async def test_proposal_records_example_ids(institucion, llm_falso):  # noqa: F811
    _, d, dire, *_ = await _escenario(institucion, competente=False)
    _, corr = await _otro_caso(institucion)
    llm_falso(_salida(dire.id))
    p = await _proponer(d.id)
    assert p.contenido["ejemplos"] == [str(corr.id)]


async def test_disabled_setting_sends_none(institucion, llm_falso, monkeypatch):  # noqa: F811
    monkeypatch.setattr(settings, "ejemplos_activos", False)
    _, d, dire, *_ = await _escenario(institucion, competente=False)
    await _otro_caso(institucion)
    llamadas = llm_falso(_salida(dire.id))
    p = await _proponer(d.id)
    assert ENCABEZADO not in llamadas[0][1] and p.contenido["ejemplos"] == []


async def _con_etiqueta(demanda_id, correcta, detalle, contenido=None, fuente="codice"):
    async with SessionLocal() as s:
        p = Propuesta(
            agente="competencia",
            objeto_tipo="competencia_demanda",
            objeto_id=demanda_id,
            contenido=contenido or {"cargo_id": "x"},
            estado=EstadoPropuesta.aprobada,
        )
        s.add(p)
        await s.flush()
        s.add(Etiqueta(propuesta_id=p.id, fuente=fuente, correcta=correcta, detalle=detalle))
        await s.commit()
        return p


def _detalle(area, cargo_malo):
    return {
        "area_atendida": area,
        "areas": [area],
        "puntos": [{"cargo_id": str(cargo_malo), "oficina": 5, "correcta": False}],
        "omitidos": [],
    }


async def test_only_wrong_examples_used(institucion):
    d2, _ = await _otro_caso(institucion)
    async with SessionLocal() as s:
        cargo = Cargo(nombre="Dirección de Riego", nivel="direccion", activo=True,
                      institucion_id=institucion.id, codice_oficina_id=77)  # fmt: skip
        s.add(cargo)
        await s.commit()
    await _con_etiqueta(d2.id, True, _detalle(77, uuid.uuid4()))
    mala = await _con_etiqueta(d2.id, False, _detalle(77, uuid.uuid4()))
    # desenlace labels are not examples
    await _con_etiqueta(d2.id, False, {"nivel": "alto"}, fuente="desenlace")
    ids = {e.propuesta_id for e in await _ej(institucion)}
    assert mala.id in ids and len(ids) == 2  # the corrected one and the wrong codice one


async def test_codice_answer_mapped_to_cargo(institucion):
    d2, _ = await _otro_caso(institucion)
    async with SessionLocal() as s:
        cargo = Cargo(nombre="Dirección de Riego", unidad="DGR", nivel="direccion", activo=True,
                      institucion_id=institucion.id, codice_oficina_id=77)  # fmt: skip
        s.add(cargo)
        await s.commit()
    mala = await _con_etiqueta(d2.id, False, _detalle(77, uuid.uuid4()))
    sin_cargo = await _con_etiqueta(d2.id, False, _detalle(999, uuid.uuid4()))
    ej = {e.propuesta_id: e for e in await _ej(institucion)}
    assert ej[mala.id].correcto == {"cargo_id": str(cargo.id), "nombre": "Dirección de Riego (DGR)"}
    assert sin_cargo.id not in ej  # no cargo maps to office 999: skipped


async def test_v2_codice_answer_mapped_by_v2_office(institucion):
    from app.integrations.codice import FUENTE_V2

    d2, _ = await _otro_caso(institucion)
    oficina = 70_000 + uuid.uuid4().int % 10_000
    async with SessionLocal() as s:
        v1 = Cargo(nombre="A v1", nivel="direccion", activo=True,
                   institucion_id=institucion.id, codice_oficina_id=oficina)  # fmt: skip
        v2 = Cargo(nombre="B v2", nivel="direccion", activo=True,
                   institucion_id=institucion.id, codice_v2_oficina_id=oficina)  # fmt: skip
        s.add_all([v1, v2])
        await s.commit()
    mala = await _con_etiqueta(
        d2.id, False, _detalle(oficina, uuid.uuid4()) | {"fuente": FUENTE_V2}
    )
    vieja = await _con_etiqueta(d2.id, False, _detalle(oficina, uuid.uuid4()))  # no fuente: v1
    ej = {e.propuesta_id: e for e in await _ej(institucion)}
    assert ej[mala.id].correcto["cargo_id"] == str(v2.id)
    assert ej[vieja.id].correcto["cargo_id"] == str(v1.id)


async def test_example_block_capped(institucion):
    d2, _ = await _otro_caso(institucion)
    async with SessionLocal() as s:
        (await s.get(Demanda, d2.id)).texto = "x" * 5_000
        await s.commit()
    ps = [await _corregida(d2.id, uuid.uuid4()) for _ in range(6)]
    ej = await _ej(institucion)
    assert 0 < len(ej) < 7
    assert len(con_ejemplos("", ej)) <= MAX_BLOQUE + len(ENCABEZADO) + 4
    assert ej[0].propuesta_id == ps[-1].id  # the oldest are the ones dropped


async def test_oversize_example_skipped_smaller_ones_still_fit():
    def e(n):
        return ejemplos.Ejemplo(uuid.uuid4(), "x" * n, {}, {})

    grande, chico = e(2_000), e(100)
    # three 2,000-char entries overflow; the later small one is still taken (continue, not break)
    assert ejemplos.elegir([grande, grande, grande, chico]) == [grande, grande, chico]


async def test_bookkeeping_keys_stripped(institucion):
    d2, _ = await _otro_caso(institucion)
    sucio = {"cargo_id": "c", "telefonos": ["1"], "tokens": 9, "intentos": 1, "ejemplos": [],
             "hash_registro": "h", "catalogos": "z", "revision": [], "municipio_ine": "1",
             "evidencias": {"a": "q"}, "razones": {}, "calculo": {}, "parecidos": []}  # fmt: skip
    mala = await _con_etiqueta(d2.id, False, _detalle(78, uuid.uuid4()), sucio)
    async with SessionLocal() as s:
        s.add(Cargo(nombre="X", nivel="direccion", activo=True,
                    institucion_id=institucion.id, codice_oficina_id=78))  # fmt: skip
        await s.commit()
    ej = {e.propuesta_id: e for e in await _ej(institucion)}
    assert ej[mala.id].propuesta == {"cargo_id": "c"}


def test_rendering_truncated():
    e = ejemplos.Ejemplo(uuid.uuid4(), "x", {"a": "y" * 5_000}, {"b": "z" * 5_000})
    assert len(ejemplos._bloque(e)) < 2_000


def test_answered_fields_survive_ruido():
    assert not set(Competencia.model_fields) & RUIDO
    for clave in ("clasificacion", "deteccion", "puntos", "medida_estatal", "numero"):
        assert clave not in RUIDO


async def test_bad_row_is_skipped_and_logged(institucion, monkeypatch, caplog):
    d2, _ = await _otro_caso(institucion)
    buena = await _corregida(d2.id, uuid.uuid4())

    real = ejemplos._entrada

    async def falla(session, p):
        if p.id != buena.id:
            raise KeyError("posible_persona")
        return await real(session, p)

    monkeypatch.setattr(ejemplos, "_entrada", falla)
    mala_antes = await _corregida(d2.id, uuid.uuid4())  # older? newer: created after -> fails
    with caplog.at_level(logging.WARNING, logger="sigc.ejemplos"):
        ej = await _ej(institucion)
    assert [e.propuesta_id for e in ej] == [buena.id] and mala_antes.id != buena.id
    assert "no se pudo reconstruir" in caplog.text and "fewer" not in caplog.text
    assert "pedidos" in caplog.text  # fewer than requested because rebuilds failed


async def test_cache_builds_pool_once(institucion, monkeypatch):
    await _otro_caso(institucion)
    llamadas = []
    real = ejemplos._entrada

    async def cuenta(session, p):
        llamadas.append(p.id)
        return await real(session, p)

    monkeypatch.setattr(ejemplos, "_entrada", cuenta)
    cache = {}
    await _ej(institucion, cache=cache)
    await _ej(institucion, cache=cache)
    assert len(llamadas) == 1


# --- riesgo -----------------------------------------------------------------------------------


async def _riesgo_corregida(caso_id, nivel="alto", motivo="Hubo violencia"):
    async with SessionLocal() as s:
        p = Propuesta(
            agente="riesgo",
            objeto_tipo="riesgo_caso",
            objeto_id=caso_id,
            contenido={"puntos": {"violencia": 3}, "numero": 40, "tokens": 5,
                       "razones": {"x": "y"}, "evidencias": {"x": "q"}},
            estado=EstadoPropuesta.corregida,
            correccion={"nivel": nivel},
            motivo=motivo,
        )  # fmt: skip
        s.add(p)
        await s.commit()
        return p


async def test_riesgo_examples_only_analyst_corrections(institucion):
    otro = await _caso(institucion)
    await _riesgo_corregida(otro.id)
    async with SessionLocal() as s:
        s.add(Propuesta(agente="riesgo", objeto_tipo="riesgo_caso", objeto_id=otro.id,
                        contenido={"puntos": {}}, estado=EstadoPropuesta.aprobada))  # fmt: skip
        await s.flush()
        malo = Propuesta(agente="riesgo", objeto_tipo="riesgo_caso", objeto_id=otro.id,
                         contenido={"puntos": {}}, estado=EstadoPropuesta.aprobada)  # fmt: skip
        s.add(malo)
        await s.flush()
        s.add(Etiqueta(propuesta_id=malo.id, fuente="desenlace", correcta=False,
                       detalle={"nivel": "alto", "desenlace": "violento"}))  # fmt: skip
        await s.commit()
        ej = await ejemplos_para(s, "riesgo", "riesgo_caso", institucion_id=institucion.id)
    assert len(ej) == 1
    assert ej[0].correcto == "Nivel correcto según el analista: alto. Motivo: Hubo violencia"
    assert ej[0].propuesta == {"puntos": {"violencia": 3}, "numero": 40}
    assert "Respuesta correcta" not in ejemplos._bloque(ej[0])


async def test_riesgo_wiring_and_example_quotes_not_evidence(institucion, llm_falso_riesgo):  # noqa: F811
    otro = await _caso(institucion)
    async with SessionLocal() as s:
        (await s.get(Caso, otro.id)).titulo = "Quema de llantas en Sacaba"
        await s.commit()
    corr = await _riesgo_corregida(otro.id)
    caso = await _caso(institucion)
    datos = _salida_riesgo(violencia=3)
    datos["factores"]["medida_presion"] = {  # quote that only exists in the example's text
        "puntos": 3, "evidencia": "Quema de llantas en Sacaba", "razon": "r",
    }  # fmt: skip
    llamadas = llm_falso_riesgo(datos)
    p = await _evaluar(caso.id)
    assert ENCABEZADO in llamadas[0][1] and "Quema de llantas en Sacaba" in llamadas[0][1]
    assert p.contenido["ejemplos"] == [str(corr.id)]
    assert p.contenido["puntos"]["violencia"] == 3 and CITA in llamadas[0][1]
    assert p.contenido["puntos"]["medida_presion"] is None  # not credited


async def test_riesgo_off_switch_and_self_exclusion(institucion, llm_falso_riesgo, monkeypatch):  # noqa: F811
    caso = await _caso(institucion)
    await _riesgo_corregida(caso.id)  # its own correction: never shown to itself
    llamadas = llm_falso_riesgo(_salida_riesgo(violencia=3))
    p = await _evaluar(caso.id)
    assert ENCABEZADO not in llamadas[0][1] and p.contenido["ejemplos"] == []
    otro = await _caso(institucion)
    await _riesgo_corregida(otro.id)
    monkeypatch.setattr(settings, "ejemplos_activos", False)
    # A fresh case: an unchanged one is not sent to the model again (B3-21).
    p = await _evaluar((await _caso(institucion)).id)
    assert ENCABEZADO not in llamadas[1][1] and p.contenido["ejemplos"] == []


# --- classifier -------------------------------------------------------------------------------

FILAS = {
    "simat:principal": [
        {
            "idprincipal": 8901, "tipo": "CONFLICTO", "fecha": "2025-03-01",
            "Actor": "CENTRAL ZETA", "descripcion": "Bloqueo zeta unico",
            "institucion": settings.simat_institucion_propia,
        },
        {
            "idprincipal": 8902, "tipo": "CONFLICTO", "fecha": "2025-03-02",
            "Actor": "CENTRAL OMEGA; JUAN PEREZ MAMANI", "descripcion": "Reclamo omega ejemplo",
            "institucion": settings.simat_institucion_propia,
        },
    ],
}  # fmt: skip


async def test_classifier_wiring_and_normalized_input(monkeypatch):
    textos = []

    async def completar(sistema, texto, esquema, *, contexto):
        textos.append(texto)
        return llm.Resultado(esquema.model_validate(VALIDA, context=contexto), 1, 10)

    async with SessionLocal() as s:
        await load_mysql(s, FakeConn(copy.deepcopy(FILAS)))
        await normalize_only(s, ["8901", "8902"])
        filas = {
            r.id_fuente: r
            for r in await s.scalars(
                select(StagingSimatCaso).where(StagingSimatCaso.id_fuente.in_(["8901", "8902"]))
            )
        }
        corr = Propuesta(
            agente="classifier", objeto_tipo="clasificacion_caso", objeto_id=filas["8902"].id,
            contenido={"clasificacion": {"sector": "riego"}, "tokens": 3, "telefonos": ["1"]},
            estado=EstadoPropuesta.corregida, correccion={"sector": "agua"},
        )  # fmt: skip
        s.add(corr)
        await s.commit()
        await classify(s, completar)
        mia = await s.scalar(
            select(Propuesta).where(
                Propuesta.agente == "classifier", Propuesta.objeto_id == filas["8901"].id
            )
        )
    propio = next(t for t in textos if "Bloqueo zeta unico" in t)
    ejemplo = propio.split(ENCABEZADO)[1]
    assert "Reclamo omega ejemplo" in ejemplo and "CENTRAL OMEGA" in ejemplo
    assert "JUAN PEREZ" not in propio  # the example input is the normalized record (rule 3)
    assert mia.contenido["ejemplos"][0] == str(corr.id)  # newest first; others may linger


async def test_classifier_off_switch(monkeypatch):
    monkeypatch.setattr(settings, "ejemplos_activos", False)
    textos = []

    async def completar(sistema, texto, esquema, *, contexto):
        textos.append(texto)
        return llm.Resultado(esquema.model_validate(VALIDA, context=contexto), 1, 10)

    filas = copy.deepcopy(FILAS)
    filas["simat:principal"][0]["idprincipal"] = 8911
    filas["simat:principal"][0]["descripcion"] = "Bloqueo apagado"
    async with SessionLocal() as s:
        await load_mysql(s, FakeConn({"simat:principal": filas["simat:principal"][:1]}))
        await normalize_only(s, ["8911"])
        await classify(s, completar)
        mia = await s.scalar(
            select(Propuesta).where(Propuesta.agente == "classifier",
                                    Propuesta.contenido["hash_registro"].isnot(None),
                                    Propuesta.justificacion.isnot(None),
                                    Propuesta.objeto_id.in_(
                                        select(StagingSimatCaso.id).where(
                                            StagingSimatCaso.id_fuente == "8911")))
        )  # fmt: skip
    propio = next(t for t in textos if "Bloqueo apagado" in t)
    assert ENCABEZADO not in propio and mia.contenido["ejemplos"] == []


# --- detector ---------------------------------------------------------------------------------


async def test_detector_wiring_self_exclusion_and_off_switch(_limpio_detector, monkeypatch):  # noqa: F811
    textos = []
    async with SessionLocal() as s:
        s.add(_doc(1, "N1", "Pliego petitorio alfa"))
        s.add(_doc(2, "N2", "Pliego petitorio omega ejemplo"))
        await s.flush()
        ejemplo_fila = await s.scalar(
            select(ejemplos.StagingCodiceDocumento).where(
                ejemplos.StagingCodiceDocumento.id_fuente == "2"
            )
        )
        corr = Propuesta(
            agente="detector", objeto_tipo="caso_codice", objeto_id=ejemplo_fila.id,
            contenido={"deteccion": {"tipo": "otro"}, "tokens": 1, "nur": "N2"},
            estado=EstadoPropuesta.corregida, correccion={"tipo": "pliego"},
        )  # fmt: skip
        s.add(corr)
        await s.commit()
        await detect(s, _llm_detector(PLIEGO, textos), _hdr())
        propias = list(
            await s.scalars(select(Propuesta).where(Propuesta.contenido["nur"].astext == "N1"))
        )
    alfa = next(t for t in textos if t.startswith("Referencia: Pliego petitorio alfa"))
    omega = next(t for t in textos if t.startswith("Referencia: Pliego petitorio omega"))
    assert "omega ejemplo" in alfa.split(ENCABEZADO)[1]
    assert ENCABEZADO not in omega  # its own correction never shown to itself
    assert propias[0].contenido["ejemplos"] == [str(corr.id)]

    # off switch
    monkeypatch.setattr(settings, "ejemplos_activos", False)
    textos.clear()
    async with SessionLocal() as s:
        s.add(_doc(3, "N3", "Pliego petitorio gamma"))
        await s.commit()
        await detect(s, _llm_detector(PLIEGO, textos), _hdr())
    assert textos and all(ENCABEZADO not in t for t in textos)


async def test_historical_never_an_example(institucion):
    d2, _ = await _otro_caso(institucion)
    async with SessionLocal() as s:
        s.add(Cargo(nombre="Dirección de Riego", nivel="direccion", activo=True,
                    institucion_id=institucion.id, codice_oficina_id=77))  # fmt: skip
        await s.commit()
    mala = await _con_etiqueta(d2.id, False, _detalle(77, uuid.uuid4()))
    assert mala.id in {e.propuesta_id for e in await _ej(institucion)}  # a live one is used
    async with SessionLocal() as s:
        (await s.get(Propuesta, mala.id)).historica = True
        await s.commit()
    assert mala.id not in {e.propuesta_id for e in await _ej(institucion)}


async def test_entrada_of_existing_case_classification_is_the_case_text(institucion):
    async with SessionLocal() as s:
        caso = Caso(
            id=uuid.uuid4(), codigo=codigo_caso(), tipo_origen=TipoOrigen.pliego,
            titulo="Regantes de Tiraque", descripcion="Piden la represa", estado="recibido",
            alcance=Alcance.nacional, origen=Origen.manual,
            institucion_propietaria_id=institucion.id,
        )  # fmt: skip
        s.add(caso)
        await s.flush()
        p = Propuesta(agente="classifier", objeto_tipo="clasificacion_caso_existente",
                      objeto_id=caso.id, contenido={})  # fmt: skip
        texto, caso_id = await ejemplos._entrada(s, p)
        await s.rollback()
    assert "Regantes de Tiraque" in texto and "Piden la represa" in texto
    assert caso_id == caso.id
