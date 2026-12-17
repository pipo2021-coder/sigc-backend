"""Detector prompt_v3 (CÓDICE): implicit requests are points, phase, the other ministry of a
point, the organization's type and its representative as a case contact (phones kept local)."""

import pytest
from pydantic import ValidationError
from sqlalchemy import select

from app.agents.detector.agent import PROMPT_VERSION, mensaje_y_telefonos
from app.agents.detector.schema import DeteccionV3
from app.core.db import SessionLocal
from app.models import Contacto, Propuesta
from app.models.base import Rol
from tests.conftest import login
from tests.test_carga_codice import _caso, _propuesta, duena  # noqa: F401 (fixture)

PACENIDAD = (
    "El alcalde del GAM de La Paz remite el acta de la Asamblea de la Paceñidad; sus puntos se "
    "plantearon en reunión con CNI y se incorporaron al Plan de Acción y al Plan de Reactivación. "
    "Contacto: Juan Pérez 71234567"
)
CTX = {"cargos": set(), "siglas": set(), "ministerios": {"gobierno_municipal"},
       "fase": {"latente", "manifiesta"}, "organizacion_tipo": {"federacion"}}  # fmt: skip


def _det(**extra):
    return {"tipo": "pliego", "confianza": 0.7, "justificacion": "ok", "fase": "latente",
            "faltantes": ["puntos"], **extra}  # fmt: skip


def test_v3_pide_fase_salvo_en_otro_y_valida_ministerio():
    with pytest.raises(ValidationError):
        DeteccionV3.model_validate(_det(fase=None), context=CTX)
    assert DeteccionV3.model_validate(_det(tipo="otro", fase=None), context=CTX).fase is None
    implicitos = [
        {"texto": "Reunión con CNI sobre los puntos de la Asamblea", "que_piden": "Reunión",
         "fuera_de_competencia": True, "ministerio": "gobierno_municipal"},
        {"texto": "Incorporar los puntos al Plan de Reactivación", "que_piden": "Incorporar"},
    ]  # fmt: skip
    ok = DeteccionV3.model_validate(_det(puntos=implicitos), context=CTX)
    assert ok.puntos[0].ministerio == "gobierno_municipal" and len(ok.puntos) == 2


def test_mensaje_completo_y_telefonos_aparte():
    texto, telefonos = mensaje_y_telefonos({"referencia": "Acta"}, PACENIDAD)
    assert "71234567" in texto and "Asamblea de la Paceñidad" in texto  # full text (2026-10-30)
    assert telefonos == ["71234567"]


async def test_aprobar_v3_aplica_fase_y_contacto(client, make_user, duena):  # noqa: F811
    pid, nur = await _propuesta(
        fase="manifiesta", representante={"nombre": "Juan Pérez", "cargo": "Alcalde"}
    )
    async with SessionLocal() as s:
        p = await s.get(Propuesta, pid)
        assert p.version_prompt == PROMPT_VERSION == "prompt_v11"
        p.contenido = {**p.contenido, "telefonos": ["71234567"]}
        await s.commit()
    await login(client, (await make_user(Rol.analista)).email)
    r = await client.post(f"/api/propuestas/{pid}/aprobar")
    assert r.status_code == 200, r.text
    caso = await _caso(nur)
    assert caso.fase == "manifiesta"
    async with SessionLocal() as s:
        c = await s.scalar(select(Contacto).where(Contacto.caso_id == caso.id))
    assert (c.nombre, c.cargo, c.telefonos) == ("Juan Pérez", "Alcalde", ["71234567"])


async def test_enriquecer_suma_representante_del_sello_y_telefonos():
    from app.agents.detector.enriquecer import _escribir

    pid, _ = await _propuesta(leida=False)
    async with SessionLocal() as s:
        p = await s.get(Propuesta, pid)
        p.contenido = {**p.contenido, "telefonos": ["71234567"]}
        await s.commit()
        rep = {"nombre": "Juan Pérez", "cargo": "Ejecutivo"}
        assert await _escribir(s, pid, None, {"documento_ids": []}, representante=rep,
                               telefonos=["71234567", "2-2441234"])  # fmt: skip
        await s.commit()
        p = await s.get(Propuesta, pid, populate_existing=True)
    assert p.contenido["deteccion"]["representante"] == rep
    assert p.contenido["telefonos"] == ["71234567", "2-2441234"]


def test_prompt_v4_institutional_requests_are_otro():
    """Decided 2026-11-01 (GAM Batallas asking to join the camélidos programmes): a public
    institution's request is "otro" unless a social organisation or a pressure measure backs it."""
    from app.agents.detector.agent import PROMPT

    assert "gobierno autónomo municipal" in PROMPT
    assert "no es un pliego aunque enumere pedidos" in PROMPT


def test_prompt_v6_respuesta_needs_no_phase_nor_points():
    from pathlib import Path

    import app.agents.detector.agent as agent

    assert PROMPT_VERSION == "prompt_v11"
    assert (Path(agent.__file__).parent / "prompt_v11.md").exists()
    d = DeteccionV3.model_validate(_det(tipo="respuesta", fase=None, puntos=[]), context=CTX)
    assert d.tipo == "respuesta" and d.puntos == []


def test_respuesta_justification_skips_the_points_header():
    from app.agents.detector.agent import justificar
    from app.services.derivacion import Destinos

    d = DeteccionV3.model_validate(_det(tipo="respuesta", fase=None, puntos=[]), context=CTX)
    assert justificar(Destinos(cargos=[], entidades=[]), d) == d.justificacion


def test_prompt_v7_derives_acta_commitments_too():
    """Álvaro (04/11/2026): each commitment of an acta goes to the unit its text names."""
    from app.agents.detector import enriquecer
    from app.agents.detector.agent import PROMPT

    for texto in (PROMPT, enriquecer.PROMPT):
        plano = " ".join(texto.split())
        assert "no derives" not in plano
        assert "En un acuerdo o acta, cada compromiso" in plano


def test_prompt_v9_a_confirmation_to_an_organization_is_a_response():
    # Simulacro Tarija (05/11/2026): the note confirming the workshop came out "otro" (4 of 4
    # eval runs); with no case chosen, an "otro" is discarded on its own.
    import app.agents.detector.agent as agent

    plano = " ".join(agent.PROMPT.split())
    assert "le confirma, agenda o informa algo para ella" in plano
    assert 'aunque no cite su pedido: no es "otro"' in plano


def test_prompt_v10_urban_neighbourhoods_locate_the_case_in_their_city():
    # Simulacro 05/11/2026: EPSA Monte Cristo Norte (barrios of Tarija's District 6) came out with
    # no municipality, so the case lost its department and became "nacional".
    import app.agents.detector.agent as agent

    plano = " ".join(agent.PROMPT.split())
    assert "barrios, zonas, distritos o urbanizaciones de una ciudad" in plano
    assert "El lugar desde donde se escribe la carta, por sí solo, no es el municipio" in plano


def test_prompt_v11_reads_a_lifted_measure_and_end_of_month():
    # Simulacro 06/11/2026: "levantamos el bloqueo" (Montero) was read as a blockade (E14);
    # "hasta fin de mes" (Tarata) gave no deadline (E18).
    import app.agents.detector.agent as agent

    plano = " ".join(agent.PROMPT.split())
    assert '"levantada" (la organización la levanta, suspende' in plano
    assert '"plazo_fin_de_mes": true' in plano
    m = DeteccionV3.model_validate(
        _det(medidas=[{"codigo": "bloqueo", "situacion": "levantada", "cita": "levantamos"}]),
        context=CTX,
    ).medidas[0]
    assert m.situacion == "levantada"
