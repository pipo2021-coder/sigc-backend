"""Derivation of each point (prompt_v2): classifier (SIMAT) and detector (CÓDICE) propose it,
approving applies it to the demands, and prompt_v1 proposals are retired and proposed again."""

import uuid

import pytest
from pydantic import ValidationError
from sqlalchemy import select

from app.agents import llm
from app.agents.classifier.agent import run as classify
from app.agents.classifier.schema import Clasificacion
from app.agents.detector.agent import run as detect
from app.agents.detector.schema import Deteccion
from app.core.db import SessionLocal
from app.integrations.simat.extract import load_mysql
from app.models import (
    Cargo,
    Caso,
    Demanda,
    Entidad,
    Propuesta,
    StagingCodiceDocumento,
    StagingSimatCaso,
)
from app.models.base import Alcance, Origen, Rol
from app.models.propuesta import EstadoPropuesta
from app.services.reproponer import MOTIVO_REEMPLAZO, reproponer, retirar_v1
from app.services.tuicion import clave_sigla
from tests.conftest import login
from tests.test_carga_codice import _propuesta as _propuesta_codice
from tests.test_carga_codice import duena, limpio  # noqa: F401 (fixtures)
from tests.test_classifier import normalize_only
from tests.test_detector import PLIEGO, _doc, _hdr
from tests.test_propuestas import IDS, _desplazar
from tests.test_simat_mysql import FakeConn


@pytest.fixture
async def destinos(duena):  # noqa: F811
    """One active and one inactive dirección, and one entity under tuición."""
    async with SessionLocal() as s:
        activa = Cargo(nombre="Dirección de Riego", nivel="direccion", institucion_id=duena.id)
        inactiva = Cargo(
            nombre="Dirección de Agua", nivel="direccion", institucion_id=duena.id, activo=False
        )
        entidad = Entidad(
            nombre="Instituto de Pruebas", sigla="IPD-PACU", nivel=Alcance.nacional,
            padre_id=duena.id, bajo_tuicion=True, origen=Origen.manual,
        )  # fmt: skip
        s.add_all([activa, inactiva, entidad])
        await s.commit()
        return activa, inactiva, entidad


def _ctx(activa, inactiva=None, numeros=()):
    return {
        "cargos": {activa.id, *([inactiva.id] if inactiva else [])},
        "siglas": {clave_sigla("IPD-PACU")},
        "numeros": set(numeros),
    }


# ---- schema ----------------------------------------------------------------------------------


def _clasificacion(*puntos):
    return {
        "sector": None, "tipo_origen": "pliego", "fase": "latente", "alcance": "nacional",
        "confianza": 0.9, "justificacion": "ok", "puntos": list(puntos),
    }  # fmt: skip


def _punto(numero=1, **destino):
    return {"numero": numero, "que_piden": "Construir el canal", **destino}


async def test_schema_validates_destinations_against_the_closed_lists(destinos):
    activa, inactiva, _ = destinos
    ctx = _ctx(activa, inactiva, [1, 2])
    ok = Clasificacion.model_validate(
        _clasificacion(
            _punto(1, cargo_id=str(inactiva.id)),  # inactive direcciones are valid
            _punto(2, entidad_sigla="ipd pacu"),  # same entity whatever the punctuation
        ),
        context=ctx,
    )
    assert ok.puntos[0].cargo_id == inactiva.id
    malos = (
        _punto(1, cargo_id=str(uuid.uuid4())),  # invented cargo
        _punto(1, entidad_sigla="INVENTADA"),  # sigla outside the catalog
        _punto(9, fuera_de_competencia=True),  # number not in the case
        _punto(1, cargo_id=str(activa.id), fuera_de_competencia=True),  # two destinations
    )
    for malo in malos:
        with pytest.raises(ValidationError):
            Clasificacion.model_validate(_clasificacion(malo), context=ctx)
    with pytest.raises(ValidationError):  # repeated number
        Clasificacion.model_validate(
            _clasificacion(_punto(1, fuera_de_competencia=True), _punto(1)), context=ctx
        )
    sin_destino = Clasificacion.model_validate(_clasificacion(_punto(1)), context=ctx)
    assert sin_destino.puntos[0].cargo_id is None  # not known: left for the competence agent


def test_detector_schema_validates_destinations(destinos):
    activa = Cargo(id=uuid.uuid4(), nombre="X")
    datos = {"tipo": "pliego", "confianza": 0.9, "justificacion": "ok"}
    punto = {"texto": "Canal", "que_piden": "Un canal", "cargo_id": str(activa.id)}
    ctx = {"cargos": {activa.id}, "siglas": {clave_sigla("IPD-PACU")}}
    assert Deteccion.model_validate({**datos, "puntos": [punto]}, context=ctx).puntos[0].cargo_id
    for malo in ({"cargo_id": str(uuid.uuid4())}, {"cargo_id": None, "entidad_sigla": "X"}):
        with pytest.raises(ValidationError):
            Deteccion.model_validate({**datos, "puntos": [{**punto, **malo}]}, context=ctx)


# ---- classifier ------------------------------------------------------------------------------


async def _clasificar(desplazamiento, destino, textos=None):
    """Loads the shifted SIMAT case, classifies it with a fake model and returns its proposal."""

    async def falso(sistema, texto, esquema, *, contexto):
        if str(8321 + desplazamiento) not in texto:
            return llm.Resultado(None, 2, 1, "otro caso")
        if textos is not None:
            textos.append(texto)
        punto = {"numero": 8321 + desplazamiento, "que_piden": "Un canal de riego", **destino}
        datos = _clasificacion(punto) | {"demandas": ["Canal"], "justificacion": "Es riego."}
        try:
            return llm.Resultado(esquema.model_validate(datos, context=contexto), 1, 10)
        except ValidationError:  # what completar_json answers after its retry
            return llm.Resultado(None, 2, 10, "no validó")

    async with SessionLocal() as s:
        await load_mysql(s, FakeConn(_desplazar(desplazamiento)))
        await normalize_only(s, [str(int(i) + desplazamiento) for i in IDS])
        await classify(s, falso)
        staging = await s.scalar(
            select(StagingSimatCaso).where(StagingSimatCaso.id_fuente == str(8301 + desplazamiento))
        )
        return await s.scalar(
            select(Propuesta).where(
                Propuesta.agente == "classifier", Propuesta.objeto_id == staging.id
            )
        )


async def _aprobar(client, make_user, pid, correccion=None):
    analista = await make_user(Rol.analista)
    await login(client, analista.email)
    if correccion is None:
        return await client.post(f"/api/propuestas/{pid}/aprobar")
    return await client.post(
        f"/api/propuestas/{pid}/corregir", json={"correccion": correccion, "motivo": "Se deriva"}
    )


async def _demanda_simat(desplazamiento):
    async with SessionLocal() as s:
        return await s.scalar(
            select(Demanda).where(Demanda.simat_punto_id == 8321 + desplazamiento)
        )


async def test_validators_see_simat_contacts_the_llm_read(client, make_user, destinos):
    activa, _, _ = destinos
    p = await _clasificar(1750, {"cargo_id": str(activa.id)})
    assert "70011122" in p.contenido["telefonos"]  # stored for analysts
    for rol, esperado in (
        (Rol.admin, True),
        (Rol.analista, True),
    ):  # autoridad cannot open proposals
        await login(client, (await make_user(rol)).email)
        respuesta = await client.get(f"/api/propuestas/{p.id}")
        assert respuesta.status_code == 200
        assert ("70011122" in respuesta.text) is esperado
        assert ("70099988" in respuesta.text) is esperado


async def test_classifier_v2_sends_points_and_lists_and_explains_the_derivation(
    client, make_user, destinos
):
    activa, _, _ = destinos
    textos = []
    p = await _clasificar(1000, {"cargo_id": str(activa.id)}, textos)
    assert p.version_prompt == "prompt_v3" and p.estado == EstadoPropuesta.aprobada
    mensaje = textos[0]
    assert f"numero: {8321 + 1000} | Canal" in mensaje  # the point, numbered by its id_fuente
    assert f"id: {activa.id} |" in mensaje  # the cargo id reaches the model intact (not scrubbed)
    assert "IPD-PACU" in mensaje
    assert "70011122" in mensaje and "70099988" in mensaje  # SIMAT contact fields (2026-10-30)
    assert p.contenido["telefonos"] == ["70011122", "70099988"]  # kept for the case contact
    assert p.justificacion.startswith("Qué piden: Un canal de riego\nDerivar a:\n")
    assert "Dirección de Riego" in p.justificacion and p.justificacion.endswith("Es riego.")
    assert p.contenido["clasificacion"]["puntos"][0]["cargo_id"] == str(activa.id)
    # applied as the system on creation: the derivation reaches the demand
    assert (await _demanda_simat(1000)).cargo_competente_id == activa.id


@pytest.mark.usefixtures("sin_aplicacion_automatica")
@pytest.mark.parametrize(
    ("desplazamiento", "destino"),
    [(1100, "cargo"), (1200, "entidad"), (1300, "fuera"), (1400, "ninguno")],
)
async def test_approving_applies_the_derivation_to_the_demand(
    client, make_user, destinos, desplazamiento, destino
):
    activa, _, entidad = destinos
    elegido = {
        "cargo": {"cargo_id": str(activa.id)},
        "entidad": {"entidad_sigla": "IPD-PACU"},
        "fuera": {"fuera_de_competencia": True},
        "ninguno": {},
    }[destino]
    p = await _clasificar(desplazamiento, elegido)
    r = await _aprobar(client, make_user, p.id)
    assert r.status_code == 200, r.text
    d = await _demanda_simat(desplazamiento)
    assert d.cargo_competente_id == (activa.id if destino == "cargo" else None)
    assert d.entidad_responsable_id == (entidad.id if destino == "entidad" else None)
    assert bool(d.fuera_de_competencia) == (destino == "fuera")


@pytest.mark.usefixtures("sin_aplicacion_automatica")
async def test_a_correction_changes_the_derivation_and_a_bad_one_is_refused(
    client, make_user, destinos
):
    activa, _, entidad = destinos
    p = await _clasificar(1500, {"cargo_id": str(activa.id)})
    numero = 8321 + 1500
    mala = {"puntos": [{"numero": numero, "entidad_sigla": "INVENTADA"}]}
    r = await _aprobar(client, make_user, p.id, mala)
    assert r.status_code == 422 and "entidad_sigla" in r.json()["detail"]
    ajena = {"puntos": [{"numero": numero, "cargo_id": str(uuid.uuid4())}]}
    assert (await _aprobar(client, make_user, p.id, ajena)).status_code == 422
    assert await _demanda_simat(1500) is None  # nothing loaded
    buena = {"puntos": [{"numero": numero, "entidad_sigla": "ipd-pacu"}]}
    assert (await _aprobar(client, make_user, p.id, buena)).status_code == 200
    d = await _demanda_simat(1500)
    assert d.entidad_responsable_id == entidad.id and d.cargo_competente_id is None


async def test_an_invented_cargo_goes_to_revision(destinos):
    p = await _clasificar(1600, {"cargo_id": str(uuid.uuid4())})
    assert p.estado == EstadoPropuesta.requiere_revision
    assert p.contenido["revision"] == ["salida_invalida"] and p.confianza is None


# ---- detector --------------------------------------------------------------------------------


def _llm_cargo(cargo_id, textos=None, **destino):
    async def completar(sistema, texto, esquema, *, contexto=None):
        if textos is not None:
            textos.append(texto)
        punto = {"texto": "Construir la represa", "que_piden": "Una represa", **destino}
        if cargo_id:
            punto["cargo_id"] = str(cargo_id)
        datos = PLIEGO | {"puntos": [punto]}
        try:
            return llm.Resultado(esquema.model_validate(datos, context=contexto), 1, 10)
        except ValidationError:
            return llm.Resultado(None, 2, 10, "no validó")

    return completar


async def _detectar(completar, id_=1, nur="N1"):
    async with SessionLocal() as s:
        s.add(_doc(id_, nur, "Pliego petitorio de regantes"))
        await s.commit()
        await detect(s, completar, _hdr())
        return await s.scalar(
            select(Propuesta).where(
                Propuesta.objeto_tipo == "caso_codice", Propuesta.contenido["nur"].astext == nur
            )
        )


async def test_detector_v2_proposes_the_derivation_per_point(destinos, limpio):  # noqa: F811
    activa, _, _ = destinos
    textos = []
    p = await _detectar(_llm_cargo(activa.id, textos))
    assert p.version_prompt == "prompt_v11" and p.estado == EstadoPropuesta.pendiente
    assert f"id: {activa.id} |" in textos[0] and "ENTIDADES BAJO TUICION" in textos[0]
    assert p.contenido["deteccion"]["puntos"][0]["cargo_id"] == str(activa.id)
    assert p.justificacion.startswith("Qué piden: Una represa\nDerivar a:\n- Una represa: ")
    assert "Dirección de Riego" in p.justificacion


async def test_detector_invented_sigla_goes_to_revision(destinos, limpio):  # noqa: F811
    p = await _detectar(_llm_cargo(None, entidad_sigla="INVENTADA"))
    assert p.estado == EstadoPropuesta.requiere_revision
    assert p.contenido["revision"] == ["salida_invalida"]


@pytest.mark.parametrize("destino", ["cargo", "entidad", "fuera", "ninguno"])
async def test_approving_a_codice_case_applies_the_derivation_in_order(
    client, make_user, destinos, destino
):
    activa, _, entidad = destinos
    elegido = {
        "cargo": {"cargo_id": str(activa.id)},
        "entidad": {"entidad_sigla": "IPD-PACU"},
        "fuera": {"fuera_de_competencia": True},
        "ninguno": {},
    }[destino]
    puntos = [{"texto": "Primero", "plazo": None}, {"texto": "Segundo", **elegido}]
    pid, nur = await _propuesta_codice(puntos=puntos)
    analista = await make_user(Rol.analista)
    await login(client, analista.email)
    assert (await client.post(f"/api/propuestas/{pid}/aprobar")).status_code == 200
    async with SessionLocal() as s:
        caso = await s.scalar(select(Caso).where(Caso.codice_expediente == f"codice2:{nur}"))
        primero, segundo = await s.scalars(
            select(Demanda).where(Demanda.caso_id == caso.id).order_by(Demanda.numero)
        )
    assert (primero.cargo_competente_id, primero.entidad_responsable_id) == (None, None)
    assert not primero.fuera_de_competencia
    assert segundo.cargo_competente_id == (activa.id if destino == "cargo" else None)
    assert segundo.entidad_responsable_id == (entidad.id if destino == "entidad" else None)
    assert bool(segundo.fuera_de_competencia) == (destino == "fuera")


async def test_approving_a_codice_case_with_an_unknown_cargo_loads_nothing(
    client, make_user, destinos
):
    pid, nur = await _propuesta_codice(puntos=[{"texto": "Canal", "cargo_id": str(uuid.uuid4())}])
    analista = await make_user(Rol.analista)
    await login(client, analista.email)
    r = await client.post(f"/api/propuestas/{pid}/aprobar")
    assert r.status_code == 422
    async with SessionLocal() as s:
        assert (
            await s.scalar(select(Caso).where(Caso.codice_expediente == f"codice2:{nur}")) is None
        )


# ---- redo what is pending --------------------------------------------------------------------


@pytest.mark.usefixtures("sin_aplicacion_automatica")
async def test_retiring_v1_re_proposes_but_a_human_rejection_stays(
    client,
    make_user,
    destinos,
    limpio,  # noqa: F811
):
    activa, _, _ = destinos
    desp = 1700
    # A v1 classifier proposal waiting, one a human approved, and a v1 detector one waiting.
    async with SessionLocal() as s:
        await load_mysql(s, FakeConn(_desplazar(desp)))
        await normalize_only(s, [str(int(i) + desp) for i in IDS])
        staging = await s.scalar(
            select(StagingSimatCaso).where(StagingSimatCaso.id_fuente == str(8301 + desp))
        )
        v1 = Propuesta(
            agente="classifier", version_prompt="prompt_v1", objeto_tipo="clasificacion_caso",
            objeto_id=staging.id, contenido={"clasificacion": {}}, justificacion="vieja",
        )  # fmt: skip
        s.add(v1)
        await s.commit()
    doc = await _detectar(_llm_cargo(activa.id), id_=70, nur="N70")  # now v2
    async with SessionLocal() as s:
        det_v1 = Propuesta(
            agente="detector", version_prompt="prompt_v1", objeto_tipo="caso_codice",
            contenido={"nur": "N71", "fuente": "codice2"}, justificacion="vieja",
        )  # fmt: skip
        aprobada = Propuesta(
            agente="classifier", version_prompt="prompt_v1", objeto_tipo="clasificacion_caso",
            estado=EstadoPropuesta.aprobada, contenido={}, justificacion="humana",
        )  # fmt: skip
        s.add_all([det_v1, aprobada])
        await s.commit()
        assert await retirar_v1(s) >= 2
        for pid in (v1.id, det_v1.id):
            p = await s.get(Propuesta, pid, populate_existing=True)
            assert p.estado == EstadoPropuesta.rechazada and p.motivo == MOTIVO_REEMPLAZO
            assert p.revisor_id is None
        assert (await s.get(Propuesta, aprobada.id, populate_existing=True)).estado == (
            EstadoPropuesta.aprobada
        )
        assert (await s.get(Propuesta, doc.id, populate_existing=True)).estado == (
            EstadoPropuesta.pendiente
        )  # v2 is not touched

    # The classifier proposes the retired case again (the fake answers only that case).
    p = await _clasificar_ya_cargado(desp, {"cargo_id": str(activa.id)})
    assert p.version_prompt == "prompt_v3" and p.estado == EstadoPropuesta.pendiente

    # A human rejects the v2 one: it is never proposed again.
    analista = await make_user(Rol.analista)
    async with SessionLocal() as s:
        humana = await s.get(Propuesta, p.id)
        humana.estado, humana.revisor_id, humana.motivo = (
            EstadoPropuesta.rechazada, analista.id, "No aplica",
        )  # fmt: skip
        await s.commit()
    assert await _clasificar_ya_cargado(desp, {"cargo_id": str(activa.id)}) is None


async def _clasificar_ya_cargado(desp, destino):
    """Runs the classifier again; returns the case's pending proposal, or None."""

    async def falso(sistema, texto, esquema, *, contexto):
        if str(8321 + desp) not in texto:
            return llm.Resultado(None, 2, 1, "otro caso")
        punto = {"numero": 8321 + desp, "que_piden": "Un canal", **destino}
        datos = _clasificacion(punto) | {"justificacion": "Es riego."}
        return llm.Resultado(esquema.model_validate(datos, context=contexto), 1, 10)

    async with SessionLocal() as s:
        await classify(s, falso)
        staging = await s.scalar(
            select(StagingSimatCaso).where(StagingSimatCaso.id_fuente == str(8301 + desp))
        )
        return await s.scalar(
            select(Propuesta).where(
                Propuesta.agente == "classifier",
                Propuesta.objeto_id == staging.id,
                Propuesta.estado == EstadoPropuesta.pendiente,
            )
        )


async def test_the_detector_proposes_a_retired_hdr_again_but_not_a_human_rejected_one(
    destinos,
    limpio,  # noqa: F811
):
    activa, _, _ = destinos
    async with SessionLocal() as s:
        s.add(_doc(80, "N80", "Pliego petitorio de regantes"))
        s.add(
            Propuesta(
                agente="detector",
                version_prompt="prompt_v1",
                objeto_tipo="caso_codice",
                contenido={"nur": "N80", "fuente": "codice2"},
                justificacion="vieja",
            )  # fmt: skip
        )
        await s.commit()
        assert await retirar_v1(s) >= 1
        await detect(s, _llm_cargo(activa.id), _hdr())
        nuevas = list(
            await s.scalars(
                select(Propuesta).where(
                    Propuesta.objeto_tipo == "caso_codice",
                    Propuesta.version_prompt == "prompt_v11",
                    Propuesta.contenido["nur"].astext == "N80",
                )
            )
        )
        assert len(nuevas) == 1
        # Rejected by a human: the next evaluation of that HDR (edited document) skips it.
        nuevas[0].estado, nuevas[0].motivo = EstadoPropuesta.rechazada, "No es pliego"
        await s.commit()
        (await s.scalar(select(StagingCodiceDocumento))).evaluacion = {}
        await s.commit()
        await detect(s, _llm_cargo(activa.id), _hdr())
        total = await s.scalar(
            select(Propuesta.id).where(
                Propuesta.objeto_tipo == "caso_codice",
                Propuesta.version_prompt == "prompt_v11",
                Propuesta.estado != EstadoPropuesta.rechazada,
                Propuesta.contenido["nur"].astext == "N80",
            )
        )
        assert total is None


async def test_reproponer_retires_and_runs_both_agents(destinos, limpio):  # noqa: F811
    async def nada(sistema, texto, esquema, *, contexto=None):
        return llm.Resultado(None, 2, 1, "no validó")

    async with SessionLocal() as s:
        r = await reproponer(s, nada, _hdr())
    assert set(r) == {"retiradas", "classifier", "detector"}


def test_points_are_ignored_when_the_case_has_no_point_numbers(destinos):
    activa, _, _ = destinos
    datos = _clasificacion(_punto(1, cargo_id=str(activa.id)))
    for ctx in (None, _ctx(activa), _ctx(activa, numeros=[])):
        assert Clasificacion.model_validate(datos, context=ctx).puntos == []


async def test_a_codice_correction_sets_the_derivation_of_a_point(client, make_user, destinos):
    activa, _, entidad = destinos
    pid, nur = await _propuesta_codice(
        puntos=[{"texto": "Uno", "cargo_id": str(activa.id)}, {"texto": "Dos"}]
    )
    analista = await make_user(Rol.analista)
    await login(client, analista.email)
    url = f"/api/propuestas/{pid}/corregir"

    def cuerpo(*puntos):
        return {"correccion": {"puntos": list(puntos)}, "motivo": "Se deriva"}

    for malo in (
        {"numero": 2, "entidad_sigla": "INVENTADA"},
        {"numero": 2, "cargo_id": str(uuid.uuid4())},
        {"numero": 3, "fuera_de_competencia": True},  # no such point
    ):
        r = await client.post(url, json=cuerpo(malo))
        assert r.status_code == 422, malo
    r = await client.post(
        url,
        json=cuerpo(
            {"numero": 1, "fuera_de_competencia": True}, {"numero": 2, "entidad_sigla": "ipd-pacu"}
        ),
    )
    assert r.status_code == 200, r.text
    async with SessionLocal() as s:
        caso = await s.scalar(select(Caso).where(Caso.codice_expediente == f"codice2:{nur}"))
        uno, dos = await s.scalars(
            select(Demanda).where(Demanda.caso_id == caso.id).order_by(Demanda.numero)
        )
    assert uno.fuera_de_competencia and uno.cargo_competente_id is None  # replaced, not merged
    assert dos.entidad_responsable_id == entidad.id


# ---- competent ministry (prompt_v3) ------------------------------------------------------------


def _ctx_min(activa):
    return {**_ctx(activa, numeros=[1]), "ministerios": {"salud_deportes"}}


def test_ministerio_solo_con_fuera(destinos):
    with pytest.raises(ValidationError):
        Clasificacion.model_validate(
            _clasificacion(_punto(1, ministerio="salud_deportes")), context=_ctx_min(destinos[0])
        )


def test_ministerio_fuera_de_catalogo(destinos):
    with pytest.raises(ValidationError, match="catálogo"):
        Clasificacion.model_validate(
            _clasificacion(_punto(1, fuera_de_competencia=True, ministerio="inventado")),
            context=_ctx_min(destinos[0]),
        )
    ok = Clasificacion.model_validate(
        _clasificacion(_punto(1, fuera_de_competencia=True, ministerio="salud_deportes")),
        context=_ctx_min(destinos[0]),
    )
    assert ok.puntos[0].ministerio == "salud_deportes"


def test_aplicar_guarda_ministerio(destinos):
    from app.services.derivacion import Destinos

    d = Demanda(texto="Hospital")
    Destinos([], [], ["salud_deportes"]).aplicar(
        d, {"fuera_de_competencia": True, "ministerio": "salud_deportes"}
    )
    assert d.fuera_de_competencia and d.ministerio_competente == "salud_deportes"
    with pytest.raises(ValueError):
        Destinos([], [], ["salud_deportes"]).aplicar(
            Demanda(texto="x"), {"fuera_de_competencia": True, "ministerio": "inventado"}
        )


def test_correccion_fuera_sin_ministerio():
    from app.services.derivacion import Derivacion

    assert Derivacion(fuera_de_competencia=True).ministerio is None  # "otro ministerio" sin indicar


# ---- Jefatura de Gabinete owns Minister-dialogue points (2026-11-03) ----------------------------


async def test_gabinete_is_offered_last_and_applies(institucion):
    from app.services.derivacion import cargar_destinos

    async with SessionLocal() as s:
        dire = Cargo(nombre="Zeta Dirección", nivel="direccion", institucion_id=institucion.id)
        vice = Cargo(nombre="Vice", nivel="viceministerio", institucion_id=institucion.id)
        jg = Cargo(nombre="Jefatura de Gabinete", nivel="gabinete", por_defecto=True,
                   institucion_id=institucion.id)  # fmt: skip
        s.add_all([dire, vice, jg])
        await s.commit()
        d = await cargar_destinos(s, institucion.id)
        assert [c.id for c in d.cargos] == [dire.id, jg.id]  # last, even if it sorts earlier
        assert "Jefatura de Gabinete: solo diálogo o reunión con el Ministro" in d.texto()
        demanda = Demanda(texto="Reunión con el Ministro")
        d.aplicar(demanda, {"cargo_id": str(jg.id)})
        assert demanda.cargo_competente_id == jg.id
        with pytest.raises(ValueError):  # a viceministerio is still not a destination
            d.aplicar(Demanda(texto="x"), {"cargo_id": str(vice.id)})
        con_vice = await cargar_destinos(s, institucion.id, con_viceministerios=True)
        assert [c.id for c in con_vice.cargos][-1] == jg.id


async def test_gabinete_not_offered_unless_default(institucion):
    from app.services.derivacion import cargar_destinos

    async with SessionLocal() as s:
        s.add(Cargo(nombre="Gab", nivel="gabinete", institucion_id=institucion.id))
        await s.commit()
        assert (await cargar_destinos(s, institucion.id)).cargos == []


def test_prompts_carry_the_gabinete_rule():
    from pathlib import Path

    from app.agents.competencia import agent as competencia
    from app.agents.detector import agent as detector
    from app.agents.detector import enriquecer

    assert detector.PROMPT_VERSION == "prompt_v11"
    assert detector.VERSIONES_VIGENTES == (
        "prompt_v3",
        "prompt_v4",
        "prompt_v5",
        "prompt_v6",
        "prompt_v7",
        "prompt_v8",
        "prompt_v9",
        "prompt_v10",
        "prompt_v11",
    )
    assert enriquecer.PROMPT_PUNTOS == "prompt_puntos_v8"
    assert competencia.PROMPT_VERSION == "prompt_v4"
    for texto in (detector.PROMPT, enriquecer.PROMPT, competencia.PROMPT):
        assert "Jefatura de Gabinete" in texto and "MAE" in texto
    assert "presidencia" in detector.PROMPT and "presidencia" in enriquecer.PROMPT
    plano = " ".join(competencia.PROMPT.split())
    assert "Nunca respondas fuera_de_competencia para un pedido de diálogo con el Ministro" in plano
    for texto in (detector.PROMPT, enriquecer.PROMPT):
        assert "no se registra" in texto and "otro ministerio o la Presidencia" in texto
    assert Path(detector.__file__).with_name("prompt_v4.md").exists()  # old versions stay


def test_dropped_points_say_they_are_not_registered():
    from app.services.derivacion import Destinos

    d = Destinos([], [], ["salud_deportes", "presidencia", "otro_organo"])
    puntos = [
        {"que_piden": f"Pedido {m}", "fuera_de_competencia": True, "ministerio": m}
        for m in ("salud_deportes", "presidencia", "otro_organo")
    ] + [{"que_piden": "Sin ministerio", "fuera_de_competencia": True}]
    txt = d.justificacion(puntos, "porque")
    for m in ("salud_deportes", "presidencia", "otro_organo"):
        assert f"no se registra ({m})" in txt
    assert "otro ministerio: " not in txt
    assert "Sin ministerio: otro ministerio" in txt  # unknown ministry: the analyst decides


def test_dropped_point_names_the_ministry_not_its_code():
    from types import SimpleNamespace

    from app.services.derivacion import Destinos

    d = Destinos([], [], [SimpleNamespace(codigo="salud_deportes", nombre="Ministerio de Salud")])
    p = {"que_piden": "Hospital", "fuera_de_competencia": True, "ministerio": "salud_deportes"}
    assert "no se registra (Ministerio de Salud)" in d.justificacion([p], "x")
    p["ministerio"] = "otro"  # not in the catalog: the code stays as fallback
    assert "no se registra (otro)" in d.justificacion([p], "x")
