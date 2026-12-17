import uuid
from datetime import date, timedelta

import pytest
from pydantic import ValidationError
from sqlalchemy import select

from app.agents import llm
from app.agents.competencia import agent
from app.agents.competencia.schema import Competencia
from app.core.db import SessionLocal
from app.models import Auditoria, Cargo, Demanda
from app.models.propuesta import EstadoPropuesta
from app.services import aprobacion_automatica
from app.services.propuestas import RevisionError, revisar, validar_correccion
from tests.test_escalamiento import T0, _avisos, _esc, _escenario, _run

INTENTAR = aprobacion_automatica.intentar  # the real one, before the marker switches it off

pytestmark = pytest.mark.usefixtures("sin_aplicacion_automatica")  # the analyst's review


@pytest.fixture
def llm_falso(monkeypatch):
    llamadas = []

    def usar(datos):
        async def fake(sistema, usuario, esquema, *, contexto=None):
            llamadas.append((sistema, usuario, contexto))
            try:
                return llm.Resultado(esquema.model_validate(datos, context=contexto), 1, 10)
            except ValidationError:
                return llm.Resultado(None, 2, 10, "no validó")

        monkeypatch.setattr(llm, "completar_json", fake)
        return llamadas

    return usar


def _salida(cargo_id=None, fuera=False, confianza=0.9, sigla=None):
    return {
        "cargo_id": str(cargo_id) if cargo_id else None,
        "entidad_sigla": sigla,
        "fuera_de_competencia": fuera,
        "justificacion": "porque sí",
        "confianza": confianza,
    }


async def _proponer(demanda_id):
    async with SessionLocal() as s:
        return await agent.proponer_competencia(s, demanda_id)


async def _demanda(d):
    async with SessionLocal() as s:
        return await s.get(Demanda, d.id, populate_existing=True)


async def test_propone_direccion(institucion, llm_falso):
    caso, d, dire, vice, _ = await _escenario(institucion, competente=False)
    llamadas = llm_falso(_salida(dire.id))
    p = await _proponer(d.id)
    assert p.objeto_tipo == "competencia_demanda" and p.agente == "competencia"
    assert p.version_prompt == "prompt_v4" and p.estado == EstadoPropuesta.pendiente
    assert p.contenido["cargo_id"] == str(dire.id) and p.contenido["caso_id"] == str(caso.id)
    assert str(dire.id) in llamadas[0][1] and llamadas[0][2]["cargos"] == {dire.id, vice.id}
    assert (await _demanda(d)).cargo_competente_id is None  # nothing applied
    assert await _proponer(d.id) is None  # one pending proposal per demand


async def test_sin_direcciones_no_llama_al_modelo(institucion, llm_falso):
    caso, d, dire, vice, _ = await _escenario(institucion, competente=False)
    async with SessionLocal() as s:
        (await s.get(Cargo, dire.id)).nivel = "gabinete"
        (await s.get(Cargo, vice.id)).nivel = "gabinete"
        (await s.get(Cargo, vice.id)).por_defecto = False  # the default Gabinete is offered
        await s.commit()
    llamadas = llm_falso(_salida(dire.id))
    assert await _proponer(d.id) is None and llamadas == []


async def test_direccion_inactiva_tambien_es_candidata(institucion, llm_falso):
    """Imported cargos stay inactive until they have contact data; competence does not wait."""
    caso, d, dire, *_ = await _escenario(institucion, competente=False)
    async with SessionLocal() as s:
        (await s.get(Cargo, dire.id)).activo = False
        await s.commit()
    llm_falso(_salida(dire.id))
    p = await _proponer(d.id)
    assert p is not None and p.contenido["cargo_id"] == str(dire.id)


def test_cargo_inventado_no_valida():
    bueno = uuid.uuid4()
    Competencia.model_validate(_salida(bueno), context={"cargos": {bueno}})
    with pytest.raises(ValidationError):
        Competencia.model_validate(_salida(uuid.uuid4()), context={"cargos": {bueno}})
    with pytest.raises(ValidationError):  # both, or neither
        Competencia.model_validate(_salida(bueno, fuera=True), context={"cargos": {bueno}})
    with pytest.raises(ValidationError):
        Competencia.model_validate(_salida(), context={"cargos": {bueno}})


async def test_cargo_inventado_va_a_revision(institucion, llm_falso):
    caso, d, *_ = await _escenario(institucion, competente=False)
    llm_falso(_salida(uuid.uuid4()))
    p = await _proponer(d.id)
    assert p.estado == EstadoPropuesta.requiere_revision and p.confianza is None


async def test_fuera_de_competencia(institucion, llm_falso):
    caso, d, *_ = await _escenario(institucion, competente=False)
    llm_falso(_salida(fuera=True))
    p = await _proponer(d.id)
    assert p.contenido["fuera_de_competencia"] is True and p.contenido["cargo_id"] is None


async def test_baja_confianza_requiere_revision(institucion, llm_falso):
    caso, d, dire, *_ = await _escenario(institucion, competente=False)
    llm_falso(_salida(dire.id, confianza=0.3))
    p = await _proponer(d.id)
    assert p.estado == EstadoPropuesta.requiere_revision


async def test_aplicar_fija_competencia(institucion, llm_falso, make_user):
    caso, d, dire, *_ = await _escenario(institucion, competente=False)
    llm_falso(_salida(dire.id))
    p = await _proponer(d.id)
    user = await make_user()
    async with SessionLocal() as s:
        await revisar(s, p.id, user, EstadoPropuesta.aprobada)
    got = await _demanda(d)
    assert got.cargo_competente_id == dire.id and not got.fuera_de_competencia
    async with SessionLocal() as s:
        assert await s.scalar(select(Auditoria.id).where(Auditoria.objeto_id == str(d.id)).limit(1))


async def test_aplicar_con_direccion_inactiva(institucion, llm_falso, make_user):
    caso, d, dire, *_ = await _escenario(institucion, competente=False)
    async with SessionLocal() as s:
        (await s.get(Cargo, dire.id)).activo = False
        await s.commit()
    llm_falso(_salida(dire.id))
    p = await _proponer(d.id)
    async with SessionLocal() as s:
        await revisar(s, p.id, await make_user(), EstadoPropuesta.aprobada)
    assert (await _demanda(d)).cargo_competente_id == dire.id


async def test_aprobar_fuera_cierra_escalamiento(institucion, llm_falso, make_user):
    caso, d, *_ = await _escenario(institucion, competente=False)
    await _run(T0)
    assert [e.resuelto_at for e in await _esc(d.id)] == [None]
    llm_falso(_salida(fuera=True))
    p = await _proponer(d.id)
    async with SessionLocal() as s:
        await revisar(s, p.id, await make_user(), EstadoPropuesta.aprobada)
    assert (await _demanda(d)).fuera_de_competencia
    assert all(e.resuelto_at for e in await _esc(d.id))


async def test_correccion(institucion, llm_falso, make_user):
    caso, d, dire, *_ = await _escenario(institucion, competente=False)
    llm_falso(_salida(fuera=True, confianza=0.4))
    p = await _proponer(d.id)
    with pytest.raises(RevisionError):
        validar_correccion("competencia_demanda", {})
    with pytest.raises(RevisionError):
        validar_correccion(
            "competencia_demanda", {"cargo_id": str(dire.id), "fuera_de_competencia": True}
        )
    user = await make_user()
    async with SessionLocal() as s:  # a cargo that is not a dirección of the institution
        with pytest.raises(RevisionError):
            await revisar(
                s, p.id, user, EstadoPropuesta.corregida,
                {"cargo_id": str(uuid.uuid4())}, "x",
            )  # fmt: skip
    async with SessionLocal() as s:
        await revisar(s, p.id, user, EstadoPropuesta.corregida, {"cargo_id": str(dire.id)}, "x")
    assert (await _demanda(d)).cargo_competente_id == dire.id


async def test_cargo_funciones_con_contactos(institucion, llm_falso):
    caso, d, dire, *_ = await _escenario(institucion, competente=False)
    async with SessionLocal() as s:
        (await s.get(Cargo, dire.id)).funciones = "Agua. Consultas al 71234567 o a x@y.bo"
        await s.commit()
    llamadas = llm_falso(_salida(dire.id))
    await _proponer(d.id)
    assert "71234567" in llamadas[0][1] and "x@y.bo" in llamadas[0][1]  # full text (2026-10-30)


def test_id_del_cargo_llega_intacto():
    cargo_id = uuid.UUID("64373c1e-6057-4701-b7e0-523ffd925fa8")
    c = Cargo(id=cargo_id, nombre="Dir", unidad=None, funciones="Llamar al 71234567")
    usuario = agent.armar_usuario([c], "Asfaltado, ver 76543210")
    assert str(cargo_id) in usuario
    assert "71234567" in usuario and "76543210" in usuario


def test_tarea_registrada_en_celery():
    from app.workers.celery_app import celery_app

    assert "app.agents.competencia.tasks" in celery_app.conf.include


async def test_asignar_encola_tras_commit(institucion, monkeypatch):
    from app.agents.competencia import tasks
    from app.services import asignacion
    from tests.test_asignacion import _caso

    cola = []
    monkeypatch.setattr(tasks.proponer_competencia, "delay", lambda i: cola.append(i))
    caso, demanda, _ = await _caso(institucion)
    async with SessionLocal() as s:
        await s.get(Demanda, demanda.id)  # opens the transaction
        s.info["competencia"] = {demanda.id}
        await s.rollback()
        await s.commit()
    assert cola == []  # a rollback forgets it
    async with SessionLocal() as s:
        s.info["competencia"] = {demanda.id}
        await s.commit()
    assert cola == [str(demanda.id)]
    assert asignacion  # the listener lives in services.asignacion


async def test_fuera_de_competencia_marcada_cierra_en_silencio(institucion):
    _, d, dire, vice, _ = await _escenario(institucion)
    await _run(T0)
    antes = await _avisos(dire.id)
    async with SessionLocal() as s:
        (await s.get(Demanda, d.id)).fuera_de_competencia = True
        await s.commit()
    await _run(T0 + timedelta(hours=1))
    (esc,) = await _esc(d.id)
    assert esc.resuelto_at is not None
    assert await _avisos(dire.id, "SIGC - ") == antes  # no cierre aviso


async def test_proposes_and_applies_an_entity_under_tutelage(institucion, llm_falso, make_user):
    from tests.test_asignacion import _unidad

    senasag = await _unidad(institucion.id, sigla="SENASAG", bajo_tuicion=True)
    caso, d, *_ = await _escenario(institucion, competente=False)
    llamadas = llm_falso(_salida(sigla="SENASAG"))
    p = await _proponer(d.id)
    assert "ENTIDADES BAJO TUICION" in llamadas[0][1] and "SENASAG" in llamadas[0][1]
    assert p.contenido["entidad_sigla"] == "SENASAG" and p.estado == EstadoPropuesta.pendiente
    async with SessionLocal() as s:
        await revisar(s, p.id, await make_user(), EstadoPropuesta.aprobada)
    got = await _demanda(d)
    assert got.entidad_responsable_id == senasag.id and got.cargo_competente_id is None
    assert got.asignacion_origen == "competencia" and got.asignado_at is not None


def test_invented_entity_does_not_validate():
    ctx = {"cargos": set(), "siglas": {"SENASAG"}}
    with pytest.raises(ValidationError):
        Competencia.model_validate(_salida(sigla="INVENTADA"), context=ctx)
    with pytest.raises(ValidationError):  # only one destination
        Competencia.model_validate(_salida(fuera=True, sigla="SENASAG"), context=ctx)
    assert Competencia.model_validate(_salida(sigla="senasag"), context=ctx).entidad_sigla


# --- Sprint 12c task 4: viceministerios, unit functions, CÓDICE hint, suggested deadline ---

HOY = date(2026, 11, 2)


@pytest.fixture
def hoy_fijo(monkeypatch):
    monkeypatch.setattr(agent, "hoy_la_paz", lambda: HOY)


async def test_viceministerio_is_a_valid_destination(institucion, llm_falso, make_user, hoy_fijo):
    caso, d, dire, vice, _ = await _escenario(institucion, competente=False)
    await _vice_con_unidad(institucion, vice.id)
    llamadas = llm_falso(_salida(vice.id))
    p = await _proponer(d.id)
    assert p.contenido["cargo_id"] == str(vice.id) and p.estado == EstadoPropuesta.pendiente
    assert f"{vice.id} | Vice | viceministerio" in llamadas[0][1]
    async with SessionLocal() as s:
        await revisar(s, p.id, await make_user(), EstadoPropuesta.aprobada)
    assert (await _demanda(d)).cargo_competente_id == vice.id


async def test_entity_functions_reach_the_prompt(institucion, llm_falso, hoy_fijo):
    from tests.test_asignacion import _unidad

    await _unidad(
        institucion.id, sigla="SENARI", bajo_tuicion=True, competencias="Registro de riego XYZ"
    )
    caso, d, *_ = await _escenario(institucion, competente=False)
    llamadas = llm_falso(_salida(sigla="SENARI"))
    await _proponer(d.id)
    assert "Registro de riego XYZ" in llamadas[0][1]


async def _con_hoja(caso_id, institucion):
    from app.models import CasoHdr
    from tests.test_asignacion import _unidad
    from tests.test_respuestas import FUENTE, _of

    oficina = _of()
    unidad = await _unidad(institucion.id, codice_fuente=FUENTE, codice_oficina_id=oficina)
    async with SessionLocal() as s:
        nur = f"NUR-{uuid.uuid4().hex[:8]}"
        s.add(CasoHdr(caso_id=caso_id, fuente=FUENTE, nur=nur, origen="manual"))
        await s.commit()
    return oficina, unidad


async def test_codice_hint_listed_when_case_has_route_sheets(
    institucion, llm_falso, monkeypatch, hoy_fijo
):
    from app.services import asignacion

    caso, d, *_ = await _escenario(institucion, competente=False)
    oficina, unidad = await _con_hoja(caso.id, institucion)
    monkeypatch.setattr(asignacion, "_destinos_codice", lambda fuente, nur: [oficina])
    llamadas = llm_falso(_salida(fuera=True))
    await _proponer(d.id)
    usuario = llamadas[0][1]
    assert "UNIDADES QUE YA TRAMITARON LAS HOJAS DE RUTA DEL CASO" in usuario
    assert unidad.nombre in usuario


async def test_codice_down_omits_the_hint_and_does_not_fail(
    institucion, llm_falso, monkeypatch, hoy_fijo
):
    from app.services import asignacion

    caso, d, *_ = await _escenario(institucion, competente=False)
    await _con_hoja(caso.id, institucion)

    def roto(fuente, nur):
        raise ConnectionError("codice caído")

    monkeypatch.setattr(asignacion, "_destinos_codice", roto)
    llamadas = llm_falso(_salida(fuera=True))
    p = await _proponer(d.id)
    assert p is not None and "UNIDADES QUE YA TRAMITARON" not in llamadas[0][1]


async def test_no_hint_without_route_sheets(institucion, llm_falso, hoy_fijo):
    caso, d, *_ = await _escenario(institucion, competente=False)
    llamadas = llm_falso(_salida(fuera=True))
    await _proponer(d.id)
    assert "UNIDADES QUE YA TRAMITARON" not in llamadas[0][1]


async def test_plazo_computed_by_code_and_applied_only_if_demand_has_none(
    institucion, llm_falso, make_user, hoy_fijo
):
    caso, d, dire, *_ = await _escenario(institucion, competente=False, plazo=None)
    llm_falso(_salida(dire.id))
    p = await _proponer(d.id)
    plazo = date.fromisoformat(p.contenido["plazo_interno"])
    assert plazo > HOY and p.contenido["regla_plazo"].startswith("riesgo_")
    async with SessionLocal() as s:
        await revisar(s, p.id, await make_user(), EstadoPropuesta.aprobada)
    assert (await _demanda(d)).plazo_interno == plazo


async def test_plazo_not_applied_when_demand_already_has_one(
    institucion, llm_falso, make_user, hoy_fijo
):
    caso, d, dire, *_ = await _escenario(institucion, competente=False, plazo=None)
    async with SessionLocal() as s:
        (await s.get(Demanda, d.id)).plazo_interno = date(2027, 1, 15)
        await s.commit()
    llm_falso(_salida(dire.id))
    p = await _proponer(d.id)
    assert "plazo_interno" in p.contenido
    async with SessionLocal() as s:
        await revisar(s, p.id, await make_user(), EstadoPropuesta.aprobada)
    assert (await _demanda(d)).plazo_interno == date(2027, 1, 15)


async def test_plazo_follows_external_deadline(institucion, llm_falso, hoy_fijo):
    caso, d, dire, *_ = await _escenario(institucion, competente=False, plazo=date(2026, 12, 15))
    llm_falso(_salida(dire.id))
    p = await _proponer(d.id)
    assert p.contenido["regla_plazo"] == "antes_del_externo"
    assert date.fromisoformat(p.contenido["plazo_interno"]) < date(2026, 12, 15)


async def test_correction_overrides_the_suggested_plazo(
    institucion, llm_falso, make_user, hoy_fijo
):
    caso, d, dire, *_ = await _escenario(institucion, competente=False, plazo=None)
    llm_falso(_salida(dire.id))
    p = await _proponer(d.id)
    async with SessionLocal() as s:
        await revisar(
            s, p.id, await make_user(), EstadoPropuesta.corregida,
            {"cargo_id": str(dire.id), "plazo_interno": "2026-12-30"}, "x",
        )  # fmt: skip
    assert (await _demanda(d)).plazo_interno == date(2026, 12, 30)


async def test_fuera_de_competencia_sets_no_plazo(institucion, llm_falso, make_user, hoy_fijo):
    caso, d, *_ = await _escenario(institucion, competente=False, plazo=None)
    llm_falso(_salida(fuera=True))
    p = await _proponer(d.id)
    assert "plazo_interno" not in p.contenido and "regla_plazo" not in p.contenido
    async with SessionLocal() as s:
        await revisar(s, p.id, await make_user(), EstadoPropuesta.aprobada)
    assert (await _demanda(d)).plazo_interno is None


# --- fix round 1 ---


async def _vice_con_unidad(institucion, vice_id):
    from tests.test_asignacion import _unidad

    unidad = await _unidad(institucion.id)
    async with SessionLocal() as s:
        (await s.get(Cargo, vice_id)).unidad = unidad.nombre
        await s.commit()
    return unidad


async def test_vice_with_unit_assigns_it_and_ladder_starts_at_the_vice(
    institucion, llm_falso, make_user, hoy_fijo
):
    caso, d, dire, vice, _ = await _escenario(institucion, competente=False)
    unidad = await _vice_con_unidad(institucion, vice.id)
    llm_falso(_salida(vice.id))
    p = await _proponer(d.id)
    async with SessionLocal() as s:
        await revisar(s, p.id, await make_user(), EstadoPropuesta.aprobada)
    got = await _demanda(d)
    assert got.cargo_competente_id == vice.id and got.entidad_responsable_id == unidad.id
    async with SessionLocal() as s:  # let the internal deadline run out
        (await s.get(Demanda, d.id)).plazo_interno = date(2026, 10, 20)
        await s.commit()
    await _run(T0)
    (esc,) = await _esc(d.id)
    assert esc.escalon == 0 and esc.cargo_id == vice.id  # the ladder starts at the vice
    assert await _avisos(vice.id) >= 1


async def test_vice_without_unit_refuses_approval(institucion, llm_falso, make_user, hoy_fijo):
    caso, d, dire, vice, _ = await _escenario(institucion, competente=False)
    llm_falso(_salida(vice.id))
    p = await _proponer(d.id)
    async with SessionLocal() as s:
        with pytest.raises(RevisionError) as e:
            await revisar(s, p.id, await make_user(), EstadoPropuesta.aprobada)
    assert (
        e.value.status_code == 409 and "Vice" in str(e.value) and "unidad vinculada" in str(e.value)
    )
    got = await _demanda(d)
    assert got.cargo_competente_id is None and got.entidad_responsable_id is None
    async with SessionLocal() as s:
        assert (await s.get(type(p), p.id)).estado == EstadoPropuesta.pendiente


async def test_analyst_date_in_the_past_is_refused(institucion, llm_falso, make_user, hoy_fijo):
    caso, d, dire, *_ = await _escenario(institucion, competente=False, plazo=None)
    llm_falso(_salida(dire.id))
    p = await _proponer(d.id)
    async with SessionLocal() as s:
        with pytest.raises(RevisionError) as e:
            await revisar(
                s, p.id, await make_user(), EstadoPropuesta.corregida,
                {"cargo_id": str(dire.id), "plazo_interno": "2026-10-01"}, "x",
            )  # fmt: skip
    assert e.value.status_code == 422 and "anterior a hoy" in str(e.value)
    assert (await _demanda(d)).cargo_competente_id is None


async def test_stale_suggested_date_is_recomputed_at_approval(
    institucion, llm_falso, make_user, hoy_fijo
):
    caso, d, dire, *_ = await _escenario(institucion, competente=False, plazo=None)
    llm_falso(_salida(dire.id))
    p = await _proponer(d.id)
    async with SessionLocal() as s:
        (await s.get(type(p), p.id)).contenido = {**p.contenido, "plazo_interno": "2026-10-01"}
        await s.commit()
    async with SessionLocal() as s:
        await revisar(s, p.id, await make_user(), EstadoPropuesta.aprobada)
    got = await _demanda(d)
    assert got.plazo_interno is not None and got.plazo_interno > HOY
    assert got.cargo_competente_id == dire.id


async def test_auto_approved_proposal_applies_the_suggested_date(
    institucion, llm_falso, hoy_fijo, monkeypatch
):
    monkeypatch.setattr(aprobacion_automatica, "intentar", INTENTAR)  # on by default
    caso, d, dire, *_ = await _escenario(institucion, competente=False, plazo=None)
    llm_falso(_salida(dire.id))
    p = await _proponer(d.id)
    assert p.aprobada_por_sistema is True
    assert (await _demanda(d)).plazo_interno == date.fromisoformat(p.contenido["plazo_interno"])


async def test_correction_without_date_keeps_the_demands_own(
    institucion, llm_falso, make_user, hoy_fijo
):
    caso, d, dire, *_ = await _escenario(institucion, competente=False, plazo=None)
    async with SessionLocal() as s:
        (await s.get(Demanda, d.id)).plazo_interno = date(2027, 1, 15)
        await s.commit()
    llm_falso(_salida(fuera=True, confianza=0.4))
    p = await _proponer(d.id)
    async with SessionLocal() as s:
        await revisar(
            s, p.id, await make_user(), EstadoPropuesta.corregida, {"cargo_id": str(dire.id)}, "x"
        )
    assert (await _demanda(d)).plazo_interno == date(2027, 1, 15)


async def test_date_only_correction_on_an_entity_proposal(
    institucion, llm_falso, make_user, hoy_fijo
):
    from tests.test_asignacion import _unidad

    senasag = await _unidad(institucion.id, sigla="SENASAG", bajo_tuicion=True)
    caso, d, *_ = await _escenario(institucion, competente=False, plazo=None)
    llm_falso(_salida(sigla="SENASAG"))
    p = await _proponer(d.id)
    async with SessionLocal() as s:
        await revisar(
            s, p.id, await make_user(), EstadoPropuesta.corregida,
            {"entidad_sigla": "SENASAG", "plazo_interno": "2026-12-30"}, "x",
        )  # fmt: skip
    got = await _demanda(d)
    assert got.entidad_responsable_id == senasag.id and got.plazo_interno == date(2026, 12, 30)


async def test_hint_is_capped_at_the_five_most_recent_sheets(
    institucion, llm_falso, monkeypatch, hoy_fijo
):
    from app.models import CasoHdr
    from app.services import asignacion
    from tests.test_asignacion import _unidad
    from tests.test_respuestas import FUENTE, _of

    caso, d, *_ = await _escenario(institucion, competente=False)
    vistos = []
    por_nur = {}
    async with SessionLocal() as s:
        for _ in range(7):
            nur = f"NUR-{uuid.uuid4().hex[:8]}"
            por_nur[nur] = _of()
            s.add(CasoHdr(caso_id=caso.id, fuente=FUENTE, nur=nur, origen="manual"))
            await s.flush()
            await s.commit()
    for oficina in por_nur.values():
        await _unidad(institucion.id, codice_fuente=FUENTE, codice_oficina_id=oficina)

    def leer(fuente, nur):
        vistos.append(nur)
        return [por_nur[nur]]

    monkeypatch.setattr(asignacion, "_destinos_codice", leer)
    llm_falso(_salida(fuera=True))
    await _proponer(d.id)
    assert len(vistos) == 5


async def test_unidades_tramitadas_asked_once_per_case_with_a_cache(institucion, monkeypatch):
    caso, d, *_ = await _escenario(institucion, competente=False, plazo=None)
    llamadas = []

    async def contada(session, c, inst, destinos=None):
        llamadas.append(c.id)
        return []

    monkeypatch.setattr(agent.asignacion, "unidades_tramitadas", contada)
    cache: dict = {}
    async with SessionLocal() as s:
        for _ in range(2):  # two demands of the same case
            assert await agent.preparar(s, d, await s.get(type(caso), caso.id), cache)
    assert llamadas == [caso.id]


async def _gabinete(institucion, vice_id):
    async with SessionLocal() as s:
        (await s.get(Cargo, vice_id)).por_defecto = False
        jg = Cargo(nombre="Jefatura de Gabinete", nivel="gabinete", por_defecto=True,
                   institucion_id=institucion.id, activo=True)  # fmt: skip
        s.add(jg)
        await s.commit()
        return jg


async def test_gabinete_is_a_valid_destination(institucion, llm_falso, make_user, hoy_fijo):
    """A Minister-dialogue point: competencia (or an analyst's correction) picks the Jefatura de
    Gabinete, which has no unit; a ministro-level cargo is still refused."""
    caso, d, dire, vice, mini = await _escenario(institucion, competente=False)
    jg = await _gabinete(institucion, vice.id)
    llamadas = llm_falso(_salida(jg.id))
    p = await _proponer(d.id)
    assert p.contenido["cargo_id"] == str(jg.id) and p.estado == EstadoPropuesta.pendiente
    assert f"{jg.id} | Jefatura de Gabinete | gabinete" in llamadas[0][1]
    async with SessionLocal() as s:
        await revisar(s, p.id, await make_user(), EstadoPropuesta.aprobada)
    got = await _demanda(d)
    assert got.cargo_competente_id == jg.id and not got.fuera_de_competencia


async def test_ministro_cargo_is_still_refused(institucion, llm_falso, make_user, hoy_fijo):
    caso, d, dire, vice, mini = await _escenario(institucion, competente=False)
    await _gabinete(institucion, vice.id)
    llm_falso(_salida(dire.id))
    p = await _proponer(d.id)
    async with SessionLocal() as s:
        with pytest.raises(RevisionError) as e:
            await revisar(
                s, p.id, await make_user(), EstadoPropuesta.aprobada,
                correccion={"cargo_id": str(mini.id)},
            )  # fmt: skip
    assert e.value.status_code == 422


async def test_invalid_output_waits_for_a_person(institucion, llm_falso):
    from tests.test_aprobacion_automatica import espera_salida_invalida

    _, d, *_ = await _escenario(institucion, competente=False)
    llm_falso(_salida(uuid.uuid4()))  # an invented cargo does not validate
    await espera_salida_invalida((await _proponer(d.id)).id)
