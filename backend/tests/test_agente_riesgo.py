import uuid
from datetime import date, datetime

import pytest
from sqlalchemy import select, update

from app.agents import llm
from app.agents.riesgo import agent, rubrica
from app.core.dates import LA_PAZ
from app.core.db import SessionLocal
from app.models import Caso, CasoActor, Demanda, Organizacion, Propuesta, Seguimiento
from app.models.base import Alcance, Origen
from app.models.caso import RolActor, TipoOrigen
from app.models.propuesta import EstadoPropuesta
from tests.conftest import codigo_caso

CITA = "Bloqueo en la ruta"  # appears in the case text sent to the model
AHORA = datetime(2026, 10, 30, 10, 0, tzinfo=LA_PAZ)


def _salida(**puntos):
    f = {k: {"puntos": None, "evidencia": None, "razon": "No hay datos."} for k in rubrica.FACTORES}
    for k, v in puntos.items():
        f[k] = {"puntos": v, "evidencia": CITA, "razon": f"Razón de {k}."}
    return {
        "factores": f,
        "medida_estatal": False,
        "evidencia_medida_estatal": None,
        "confianza": 0.8,
    }


@pytest.fixture
def llm_falso(monkeypatch):
    llamadas = []

    def usar(datos):
        async def fake(sistema, usuario, esquema, *, contexto=None, **_):
            llamadas.append((sistema, usuario))
            if datos is None:
                return llm.Resultado(None, 2, 10, "no validó")
            return llm.Resultado(esquema.model_validate(datos), 1, 10)

        monkeypatch.setattr(llm, "completar_json", fake)
        return llamadas

    return usar


async def _caso(institucion) -> Caso:
    async with SessionLocal() as s:
        caso = Caso(
            id=uuid.uuid4(),
            codigo=codigo_caso(),
            tipo_origen=TipoOrigen.pliego,
            titulo="Bloqueo en la ruta",
            descripcion="Llame al 71234567 o escriba a juan@correo.bo",
            estado="acuerdo",
            alcance=Alcance.departamental,
            institucion_propietaria_id=institucion.id,
            origen=Origen.manual,
        )
        org = Organizacion(nombre_normalizado="Federación de Campesinos", origen=Origen.manual)
        s.add_all([caso, org])
        await s.flush()
        s.add_all(
            [
                CasoActor(caso_id=caso.id, organizacion_id=org.id, rol=RolActor.demandante),
                Demanda(caso_id=caso.id, numero=1, texto="Asfaltado", origen=Origen.manual),
                Seguimiento(
                    caso_id=caso.id,
                    fecha=date(2026, 10, 20),
                    situacion="Contacto: 70012345, representante Pedro",
                    origen=Origen.manual,
                ),
            ]
        )
        await s.commit()
        return caso


async def _evaluar(caso_id):
    async with SessionLocal() as s:
        return await agent.evaluar_riesgo(s, caso_id, AHORA)


async def _hecho_nuevo(caso_id):
    """A new point: an unchanged case is not sent to the model again (B3-21)."""
    async with SessionLocal() as s:
        s.add(Demanda(caso_id=caso_id, numero=99, texto="Puente", origen=Origen.manual))
        await s.commit()


async def _dejar_pendiente(pid):
    """Valid evaluations now apply at once (Task R1); still-pending ones are the replaced kind."""
    async with SessionLocal() as s:
        await s.execute(
            update(Propuesta)
            .where(Propuesta.id == pid)
            .values(estado=EstadoPropuesta.pendiente, aprobada_por_sistema=False)
        )
        await s.commit()


async def test_creates_applied_proposal_with_calculo(institucion, llm_falso):
    """Task R1: a valid evaluation applies at once, as the system user."""
    llm_falso(_salida(medida_presion=3, violencia=3))
    caso = await _caso(institucion)
    p = await _evaluar(caso.id)
    assert p.estado == EstadoPropuesta.aprobada and p.aprobada_por_sistema
    assert (p.agente, p.objeto_tipo, p.objeto_id) == ("riesgo", "riesgo_caso", caso.id)
    assert p.version_prompt == agent.PROMPT_VERSION
    c = p.contenido
    assert c["puntos"]["medida_presion"] == 3
    assert c["evidencias"]["violencia"] == CITA
    assert c["calculo"]["nivel"] == "critico"  # medida 3 + violencia 3 floor
    assert c["numero"] == 0.75
    async with SessionLocal() as s:
        k = await s.get(Caso, caso.id)
        assert (k.riesgo_estado, k.riesgo_nivel, k.riesgo_propuesta_id) == (
            "validado",
            "critico",
            p.id,
        )
        assert k.riesgo_calculado == 0.75


async def test_factor_without_citation_counts_as_sin_dato(institucion, llm_falso):
    datos = _salida(medida_presion=3)
    datos["factores"]["medida_presion"]["evidencia"] = ""  # no quote -> no points
    llm_falso(datos)
    caso = await _caso(institucion)
    p = await _evaluar(caso.id)
    assert p.contenido["puntos"]["medida_presion"] is None
    assert (
        p.contenido["calculo"]["puntaje"] == p.contenido["calculo"]["modificador"]
    )  # only the season


async def test_previous_pending_becomes_reemplazada(institucion, llm_falso):
    llm_falso(_salida(medida_presion=1))
    caso = await _caso(institucion)
    p1 = await _evaluar(caso.id)
    await _dejar_pendiente(p1.id)
    await _hecho_nuevo(caso.id)
    p2 = await _evaluar(caso.id)
    async with SessionLocal() as s:
        assert (await s.get(Propuesta, p1.id)).estado == EstadoPropuesta.reemplazada
        assert (await s.get(Propuesta, p2.id)).estado == EstadoPropuesta.aprobada
        assert (await s.get(Caso, caso.id)).riesgo_propuesta_id == p2.id


async def test_invalid_output_requiere_revision_and_case_unchanged(institucion, llm_falso):
    llm_falso(None)
    caso = await _caso(institucion)
    p = await _evaluar(caso.id)
    assert p.estado == EstadoPropuesta.requiere_revision
    async with SessionLocal() as s:
        k = await s.get(Caso, caso.id)
        assert (k.riesgo_estado, k.riesgo_propuesta_id, k.riesgo_calculado) == (
            "formula",
            None,
            None,
        )


async def test_model_error_requiere_revision(institucion, monkeypatch):
    async def boom(*a, **k):
        raise RuntimeError("down")

    monkeypatch.setattr(llm, "completar_json", boom)
    caso = await _caso(institucion)
    p = await _evaluar(caso.id)
    assert p.estado == EstadoPropuesta.requiere_revision


async def test_text_sent_is_complete_with_contacts(institucion, llm_falso):
    llamadas = llm_falso(_salida())
    caso = await _caso(institucion)
    await _evaluar(caso.id)
    usuario = llamadas[0][1]
    assert "Bloqueo en la ruta" in usuario and "Federación de Campesinos" in usuario
    for dato in ("71234567", "juan@correo.bo", "70012345", "representante Pedro"):
        assert dato in usuario  # the agent reads the full text (Álvaro, 2026-10-30)
    assert "[contacto omitido]" not in usuario


async def test_parecidos_go_in_user_message(institucion, llm_falso):
    llamadas = llm_falso(_salida())
    caso = await _caso(institucion)
    async with SessionLocal() as s:
        await agent.evaluar_riesgo(s, caso.id, AHORA, parecidos=[{"codigo": "SIGC-2020-00001"}])
    assert "SIGC-2020-00001" in llamadas[0][1]
    async with SessionLocal() as s:
        p = (await s.scalars(select(Propuesta).where(Propuesta.objeto_id == caso.id))).one()
        assert p.contenido["parecidos"] == ["SIGC-2020-00001"]


async def test_unknown_case_returns_none(llm_falso):
    llm_falso(_salida())
    assert await _evaluar(uuid.uuid4()) is None


def test_schema_requires_exactly_the_factors():
    from pydantic import ValidationError

    from app.agents.riesgo.schema import EvaluacionRiesgo

    datos = _salida()
    del datos["factores"]["alcance"]
    with pytest.raises(ValidationError):
        EvaluacionRiesgo.model_validate(datos)


async def test_invented_citation_counts_as_sin_dato(institucion, llm_falso):
    datos = _salida(medida_presion=3, violencia=3, alcance=2)
    datos["factores"]["medida_presion"]["evidencia"] = "Hubo un bloqueo total"  # not in the file
    datos["factores"]["violencia"]["evidencia"] = "Ruta"  # too short
    datos["factores"]["alcance"]["evidencia"] = "«BLOQUEO  en la RUTA…»"  # normalizes to a real one
    datos["medida_estatal"] = True
    datos["evidencia_medida_estatal"] = "Decreto inventado"
    llm_falso(datos)
    caso = await _caso(institucion)
    c = (await _evaluar(caso.id)).contenido
    assert c["puntos"]["medida_presion"] is None
    assert c["puntos"]["violencia"] is None
    assert c["puntos"]["alcance"] == 2
    assert c["razones"]["medida_presion"] == "Razón de medida_presion."
    assert c["medida_estatal"] is False and c["calculo"]["modificador"] <= 3


@pytest.mark.parametrize("estado", ["cerrado", "vigilancia"])
async def test_inactive_case_is_not_evaluated(institucion, llm_falso, estado):
    llamadas = llm_falso(_salida(medida_presion=3))
    caso = await _caso(institucion)
    async with SessionLocal() as s:
        await s.execute(update(Caso).where(Caso.id == caso.id).values(estado=estado))
        await s.commit()
    assert await _evaluar(caso.id) is None
    assert llamadas == []
    assert await _propuestas_riesgo([caso.id]) == []


async def _propuestas_riesgo(ids):
    async with SessionLocal() as s:
        return (
            await s.scalars(
                select(Propuesta).where(Propuesta.agente == "riesgo", Propuesta.objeto_id.in_(ids))
            )
        ).all()


async def _correr_cola(cola):
    for i in cola:
        await _evaluar(uuid.UUID(i))


async def test_closing_a_case_creates_no_risk_proposal(
    client, institucion, make_user, llm_falso, cola_riesgo
):
    from app.models.base import Rol
    from tests.conftest import login
    from tests.test_asignacion import _caso as _caso_vigilancia

    llamadas = llm_falso(_salida(medida_presion=3))
    caso, *_ = await _caso_vigilancia(institucion, estado="vigilancia")
    await login(client, (await make_user(Rol.analista)).email)
    r = await client.post(f"/api/casos/{caso.id}/cerrar", json={"motivo": "Todo fue cumplido."})
    assert r.status_code == 200, r.text
    await _correr_cola(cola_riesgo)
    assert llamadas == []
    assert await _propuestas_riesgo([caso.id]) == []


async def test_replaced_proposals_are_audited(institucion, llm_falso):
    from app.models import Auditoria

    llm_falso(_salida(medida_presion=1))
    caso = await _caso(institucion)
    p1 = await _evaluar(caso.id)
    await _dejar_pendiente(p1.id)
    await _hecho_nuevo(caso.id)
    p2 = await _evaluar(caso.id)
    async with SessionLocal() as s:
        filas = (
            await s.scalars(select(Auditoria).where(Auditoria.objeto_tipo == "propuesta"))
        ).all()
    assert any(
        (a.despues or {}).get("por") == str(p2.id)
        and (a.despues or {}).get("reemplazadas") == [str(p1.id)]
        for a in filas
    )


async def test_tokens_logged_with_propuesta_id(institucion, llm_falso):
    import logging

    from app.core.context import propuesta_id_var

    vistos = []

    class Captura(logging.Handler):
        def emit(self, record):
            if record.msg == "riesgo":
                vistos.append((getattr(record, "tokens", None), propuesta_id_var.get()))

    logger = logging.getLogger("sigc.agents.riesgo")
    h = Captura()
    logger.addHandler(h)
    nivel = logger.level
    logger.setLevel(logging.INFO)
    try:
        llm_falso(_salida(medida_presion=1))
        caso = await _caso(institucion)
        p = await _evaluar(caso.id)
    finally:
        logger.removeHandler(h)
        logger.setLevel(nivel)
    assert vistos == [(10, p.id)]


async def test_escalated_case_never_drops_below_medio(institucion, llm_falso):
    llm_falso(_salida(duracion=1))
    caso = await _caso(institucion)
    async with SessionLocal() as s:
        (await s.get(Caso, caso.id)).estado = "escalado"
        await s.commit()
    p = await _evaluar(caso.id)
    assert p.contenido["calculo"]["nivel"] == "medio"
    assert "caso_escalado" in p.contenido["calculo"]["reglas"]


async def test_merged_blockades_are_not_in_the_text(institucion, llm_falso):
    from app.models import Evento

    llamadas = llm_falso(_salida())
    caso = await _caso(institucion)
    async with SessionLocal() as s:
        base = dict(caso_id=caso.id, institucion_id=institucion.id, tipo_evento_id="bloqueo",
                    estado="activo", origen=Origen.manual)  # fmt: skip
        vivo, fusionado = Evento(**base, ruta="RUTA-VIVA"), Evento(**base, ruta="RUTA-FUSIONADA")
        s.add_all([vivo, fusionado])
        await s.flush()
        fusionado.fusionado_en_id = vivo.id
        await s.commit()
    await _evaluar(caso.id)
    assert "RUTA-VIVA" in llamadas[0][1] and "RUTA-FUSIONADA" not in llamadas[0][1]


async def test_an_active_blockade_keeps_the_case_at_alto(institucion, llm_falso):
    from app.models import Evento

    llm_falso(_salida(medida_presion=3, respuesta_estado=1))
    caso = await _caso(institucion)
    p = await _evaluar(caso.id)
    assert p.contenido["calculo"]["nivel"] == "medio"  # no event: the score alone
    async with SessionLocal() as s:
        s.add(
            Evento(
                caso_id=caso.id, institucion_id=institucion.id, tipo_evento_id="bloqueo",
                estado="activo", origen=Origen.manual,
            )
        )  # fmt: skip
        await s.commit()
    p = await _evaluar(caso.id)
    assert p.contenido["calculo"]["nivel"] == "alto"
    assert "medida_en_curso" in p.contenido["calculo"]["reglas"]


async def test_invalid_output_waits_for_a_person(institucion, llm_falso):
    from tests.test_aprobacion_automatica import espera_salida_invalida

    llm_falso(None)
    p = await _evaluar((await _caso(institucion)).id)
    await espera_salida_invalida(p.id)
