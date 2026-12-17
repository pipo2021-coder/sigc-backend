"""Classifier prompt_v3: phase always, anchored confidence with what was missing, the other
ministry of a point, the organization's type/scope and its representative as a case contact."""

import pytest
from pydantic import ValidationError
from sqlalchemy import select

from app.agents import llm
from app.agents.classifier.agent import PROMPT_VERSION, texto_y_telefonos
from app.agents.classifier.agent import run as classify
from app.agents.classifier.schema import ClasificacionV3
from app.core.db import SessionLocal
from app.integrations.simat.extract import load_mysql
from app.models import Caso, Contacto, Organizacion, Propuesta, StagingSimatCaso
from app.models.base import Origen
from tests.test_carga_codice import duena  # noqa: F401 (fixture)
from tests.test_classifier import normalize_only
from tests.test_derivacion import _aprobar
from tests.test_propuestas import IDS, _desplazar
from tests.test_simat_mysql import FakeConn

CTX = {
    "fase": {"latente", "manifiesta"}, "sector": set(), "organizacion_tipo": {"federacion"},
    "ministerios": {"salud_deportes"}, "cargos": set(), "siglas": set(), "numeros": {1},
}  # fmt: skip


def _v3(**extra):
    return {
        "sector": None, "tipo_origen": "pliego", "fase": "manifiesta", "alcance": "nacional",
        "confianza": 0.9, "justificacion": "ok", "faltantes": [], **extra,
    }  # fmt: skip


def test_v3_pide_fase_y_faltantes_del_catalogo():
    assert (
        ClasificacionV3.model_validate(_v3(faltantes=["lugar"]), context=CTX).fase == "manifiesta"
    )
    for malo in (_v3(fase=None), _v3(faltantes=["otra"]), _v3(organizacion_tipo="inventado")):
        with pytest.raises(ValidationError):
            ClasificacionV3.model_validate(malo, context=CTX)
    ok = ClasificacionV3.model_validate(
        _v3(
            representante={"nombre": "Juana Mamani", "cargo": "Ejecutiva"},
            organizacion_tipo="federacion",
        ),
        context=CTX,
    )  # fmt: skip
    assert ok.representante.nombre == "Juana Mamani"


def test_texto_completo_y_telefonos_aparte():
    caso = {"descripcion": "Pliego de la federación, contacto Juana Mamani 71234567", "actores": []}
    texto, telefonos = texto_y_telefonos(caso, [])
    assert "71234567" in texto and "Juana Mamani" in texto  # full text (2026-10-30)
    assert telefonos == ["71234567"]


async def _clasificar_v3(desplazamiento):
    async def falso(sistema, texto, esquema, *, contexto):
        if str(8321 + desplazamiento) not in texto:
            return llm.Resultado(None, 2, 1, "otro caso")
        assert "MINISTERIOS:" in texto and "salud_deportes" in texto
        datos = _v3(
            organizaciones=["CENTRAL AGRARIA DE COLOMI"], organizacion_tipo="federacion",
            organizacion_alcance="municipal",
            representante={"nombre": "Juana Mamani", "cargo": "Secretaria Ejecutiva"},
            puntos=[{"numero": 8321 + desplazamiento, "que_piden": "Hospital",
                     "fuera_de_competencia": True, "ministerio": "salud_deportes"}],
        )  # fmt: skip
        return llm.Resultado(esquema.model_validate(datos, context=contexto), 1, 10)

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


@pytest.mark.usefixtures("sin_aplicacion_automatica")
async def test_aprobar_v3_aplica_fase_ministerio_organizacion_y_contacto(client, make_user, duena):  # noqa: F811
    async with SessionLocal() as s:
        org = Organizacion(
            nombre_normalizado="CENTRAL AGRARIA DE COLOMI", alias=[], origen=Origen.manual
        )
        s.add(org)
        await s.commit()
    p = await _clasificar_v3(2100)
    assert p.version_prompt == PROMPT_VERSION == "prompt_v3"
    r = await _aprobar(client, make_user, p.id)
    assert r.status_code == 200, r.text
    async with SessionLocal() as s:
        caso = await s.scalar(select(Caso).where(Caso.simat_id == 8301 + 2100))
        assert caso.fase == "manifiesta"
        assert (await s.get(Organizacion, org.id)).tipo == "federacion"
        contacto = await s.scalar(select(Contacto).where(Contacto.caso_id == caso.id))
        assert contacto.nombre == "Juana Mamani" and contacto.cargo == "Secretaria Ejecutiva"
