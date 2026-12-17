import json
from types import SimpleNamespace

import pytest
from sqlalchemy import select

from app.agents import llm
from app.agents.classifier.agent import run as classify
from app.agents.classifier.agent import texto_del_caso
from app.agents.classifier.schema import Clasificacion
from app.agents.normalizer.agent import AGENTE as NORMALIZER
from app.agents.normalizer.agent import load_context, normalize_record
from app.agents.normalizer.config import VERSION
from app.core.config import settings
from app.core.db import SessionLocal
from app.integrations.simat.extract import load_mysql
from app.models import (
    Caso,
    Propuesta,
    Sector,
    StagingSimatCaso,
    StagingSimatPunto,
    StagingSimatPuntoSeguimiento,
    StagingSimatSeguimiento,
)
from app.models.propuesta import EstadoPropuesta
from tests.test_simat_mysql import FakeConn

VALIDA = {
    "sector": "riego",
    "tipo_origen": "conflicto",
    "fase": "manifiesta",
    "alcance": "municipal",
    "organizaciones": ["CENTRAL DE REGANTES DE TIRAQUE"],
    "demandas": ["Construcción de la represa"],
    "lugar_mencionado": {"departamento": "COCHABAMBA", "municipio": "TIRAQUE"},
    "confianza": 0.9,
    "justificacion": "Regantes bloquean por la represa.",
}


def _respuesta(contenido: str):
    return SimpleNamespace(
        choices=[SimpleNamespace(message=SimpleNamespace(content=contenido))],
        usage=SimpleNamespace(total_tokens=100),
    )


async def test_llm_client_retries_once_with_the_errors_then_gives_up(monkeypatch):
    import litellm

    llamadas = []

    async def fake(**kwargs):
        llamadas.append(kwargs["messages"])
        return _respuesta('{"sector": "no-existe"}')

    monkeypatch.setattr(litellm, "acompletion", fake)
    res = await llm.completar_json("s", "u", Clasificacion, contexto={"sector": {"riego"}})
    assert res.datos is None and res.intentos == 2 and res.tokens == 200
    assert len(llamadas) == 2 and "no cumple el esquema" in llamadas[1][-1]["content"]

    respuestas = iter(['{"sector": "riego"}', json.dumps(VALIDA)])
    monkeypatch.setattr(litellm, "acompletion", lambda **_: _async(_respuesta(next(respuestas))))
    res = await llm.completar_json("s", "u", Clasificacion, contexto={"sector": {"riego"}})
    assert res.datos.sector == "riego" and res.intentos == 2


async def _async(value):
    return value


ROWS = {
    "simat:principal": [
        {
            "idprincipal": 8101,
            "tipo": "CONFLICTO",
            "fecha": "2025-03-01",
            "Actor": "CENTRAL DE REGANTES DE TIRAQUE; JUAN PEREZ MAMANI",
            "Actor1": "VRHR",
            "descripcion": "Bloqueo por la represa de Tiraque",
            "institucion": settings.simat_institucion_propia,
        },
        {
            "idprincipal": 8102,
            "tipo": "DEMANDA",
            "fecha": "2025-04-01",
            "Actor": "JUNTA VECINAL ZONA SUR",
            "descripcion": "Texto ambiguo",
            "institucion": settings.simat_institucion_propia,
        },
        {
            "idprincipal": 8103,
            "tipo": "DEMANDA",
            "fecha": "2025-04-01",
            "Actor": "SINDICATO X",
            "descripcion": "Caso de otra institución",
            "institucion": "MINISTERIO DE TRABAJO",
        },
    ],
    "simat:seguimiento": [
        {
            "idseguimiento": 8201,
            "idprincipal": 8101,
            "fechaseg": "2025-03-02",
            "departamento": "COCHABAMBA",
            "municipio": "TIRAQUE",
            "situacionactual": "Bloqueo en la carretera",
            "contactofuente": "71234567",
        }
    ],
}


async def normalize_only(session, ids_fuente):
    """Normalizer proposals for these rows only; the full run would also cluster organizations
    (once per rules version) and take that step away from test_normalizer_flow."""
    ctx = await load_context(session)
    for model in (
        StagingSimatCaso,
        StagingSimatSeguimiento,
        StagingSimatPunto,
        StagingSimatPuntoSeguimiento,
    ):
        for row in await session.scalars(select(model).where(model.id_fuente.in_(ids_fuente))):
            reg = normalize_record(model.__tablename__, row.payload, ctx)
            session.add(
                Propuesta(
                    agente=NORMALIZER,
                    version_prompt=VERSION,
                    objeto_tipo=model.__tablename__,
                    objeto_id=row.id,
                    contenido=reg.model_dump(mode="json") | {"hash_registro": row.hash_registro},
                )
            )
    await session.commit()


@pytest.mark.usefixtures("sin_aplicacion_automatica")
async def test_classifier_proposes_only_own_cases_and_resolves_ine(monkeypatch):
    textos = []

    async def fake_completar(sistema, texto, esquema, *, contexto):
        textos.append(texto)
        if "Tiraque" in texto:
            return llm.Resultado(esquema.model_validate(VALIDA, context=contexto), 1, 120)
        return llm.Resultado(None, 2, 240, "no validó")

    async with SessionLocal() as session:
        await load_mysql(session, FakeConn(ROWS))
        await normalize_only(session, ["8101", "8102", "8103", "8201"])
        conteo = await classify(session, fake_completar)
        again = await classify(session, fake_completar)
        ids = {
            r.payload["id"]: r.id
            for r in await session.scalars(
                select(StagingSimatCaso).where(StagingSimatCaso.id_fuente.like("81%"))
            )
        }
        props = {
            p.objeto_id: p
            for p in await session.scalars(
                select(Propuesta).where(Propuesta.agente == "classifier")
            )
        }

    # Own cases only; a rerun with unchanged SIMAT data and catalogs asks the LLM nothing.
    # Other tests may leave their own cases pending: count only this test's two.
    propios = [t for t in textos if "Tiraque" in t or "Texto ambiguo" in t]
    assert len(propios) == 2 and conteo["clasificados"] >= 2 and again["clasificados"] == 0
    assert ids[8103] not in props
    tiraque, ambiguo = props[ids[8101]], props[ids[8102]]
    assert tiraque.estado.value == "pendiente" and tiraque.version_prompt == "prompt_v3"
    assert tiraque.contenido["municipio_ine"]  # resolved against the INE catalog, not by the LLM
    assert ambiguo.estado.value == "requiere_revision"
    assert ambiguo.contenido["revision"] == ["salida_invalida"]
    # People-flagged actors stay out (rule 3); the SIMAT contact field reaches it (2026-10-30).
    assert not any("JUAN PEREZ" in t for t in textos)
    assert any("71234567" in t for t in textos)

    # A new sector re-proposes the unreviewed case; the one a human approved is left alone.
    async with SessionLocal() as session:
        (await session.get(Propuesta, tiraque.id)).estado = EstadoPropuesta.aprobada
        session.add(Sector(codigo="sector_de_prueba", nombre="Sector de prueba", orden=50))
        await session.commit()
        try:
            await classify(session, fake_completar)
            de_tiraque = (
                await session.scalars(
                    select(Propuesta).where(
                        Propuesta.agente == "classifier", Propuesta.objeto_id == ids[8101]
                    )
                )
            ).all()
            assert [p.id for p in de_tiraque] == [tiraque.id]  # the approved one is untouched
            vigentes = (
                await session.scalars(
                    select(Propuesta).where(
                        Propuesta.agente == "classifier", Propuesta.objeto_id == ids[8102]
                    )
                )
            ).all()
            assert len(vigentes) == 1 and vigentes[0].id != ambiguo.id
        finally:
            await session.delete(await session.get(Sector, "sector_de_prueba"))
            await session.commit()


def test_free_text_contacts_reach_the_llm():  # full text (Álvaro, 2026-10-30)
    caso = {"descripcion": "Llamar al 71234567 o +591 2 2441234, correo dirigente@gmail.com"}
    texto = texto_del_caso(caso, [{"fechaseg": "2025-05-20", "situacionactual": "Tel. 76543210"}])
    assert "71234567" in texto and "gmail" in texto and "76543210" in texto
    assert "2025-05-20" in texto  # dates survive


async def test_classifier_new_case_applies_as_system(institucion, monkeypatch):
    monkeypatch.setattr(settings, "admin_institucion", institucion.nombre)
    filas = {
        "simat:principal": [ROWS["simat:principal"][0] | {"idprincipal": 8111}],
        "simat:seguimiento": [
            ROWS["simat:seguimiento"][0] | {"idseguimiento": 8211, "idprincipal": 8111}
        ],
    }

    async def fake_completar(sistema, texto, esquema, *, contexto):
        return llm.Resultado(esquema.model_validate(VALIDA, context=contexto), 1, 120)

    async with SessionLocal() as session:
        await load_mysql(session, FakeConn(filas))
        await normalize_only(session, ["8111", "8211"])
        await classify(session, fake_completar)
        fila = await session.scalar(
            select(StagingSimatCaso.id).where(StagingSimatCaso.id_fuente == "8111")
        )
        p = await session.scalar(
            select(Propuesta).where(Propuesta.agente == "classifier", Propuesta.objeto_id == fila)
        )
        caso = await session.scalar(select(Caso).where(Caso.simat_id == 8111))
    assert p.estado == EstadoPropuesta.aprobada and p.aprobada_por_sistema
    assert caso is not None and caso.institucion_propietaria_id == institucion.id


async def test_a_provider_failure_skips_the_case_and_keeps_the_rest():
    async def falla(sistema, texto, esquema, *, contexto):
        if "Tiraque" in texto:
            raise TimeoutError("proveedor caído")
        return llm.Resultado(None, 2, 10, "no validó")

    rows = {
        "simat:principal": [
            {**ROWS["simat:principal"][0], "idprincipal": 8601},
            {**ROWS["simat:principal"][1], "idprincipal": 8602},
        ]
    }
    async with SessionLocal() as session:
        await load_mysql(session, FakeConn(rows))
        await normalize_only(session, ["8601", "8602"])
        conteo = await classify(session, falla)
        propias = {
            r.id_fuente: r.id
            for r in await session.scalars(
                select(StagingSimatCaso).where(StagingSimatCaso.id_fuente.in_(["8601", "8602"]))
            )
        }
        con_propuesta = set(
            await session.scalars(
                select(Propuesta.objeto_id).where(
                    Propuesta.agente == "classifier", Propuesta.objeto_id.in_(propias.values())
                )
            )
        )
    # The failed case has no proposal (the next run retries it); the other one was saved.
    assert conteo["fallidos"] == 1
    assert con_propuesta == {propias["8602"]}
