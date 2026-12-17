import json

import pytest
from sqlalchemy import delete, func, select

from app.agents.normalizer import config
from app.agents.normalizer.agent import run
from app.core.config import settings
from app.core.db import SessionLocal
from app.integrations.simat.extract import load_mysql
from app.models import (
    Caso,
    Organizacion,
    Propuesta,
    StagingSimatCaso,
    StagingSimatSeguimiento,
)
from app.models.base import Rol
from app.models.propuesta import EstadoPropuesta
from app.services.calidad import contar, resumen
from tests.conftest import login
from tests.test_normalizer_rules import mojibake
from tests.test_simat_mysql import FakeConn

# SPEC §6 cases, shaped as the SIMAT MySQL tables `principal` and `seguimiento`.
PROPIA = settings.simat_institucion_propia  # B5-26: what the Histórico (and Calidad) count
CASOS = [
    {
        "idprincipal": 1,
        "tipo": "CONFLICTO DE RIEGO",
        "fecha": "2024-05-10",
        "Actor": mojibake("COMITÉ DE REGANTES DE PUNATA"),
        "Actor1": "VDADI",
        "descripcion": mojibake("Demanda de construcción de represa"),
        "institucion": PROPIA,
    },
    {
        "idprincipal": 2,
        "tipo": "PLIEGO",
        "fecha": "0000-00-00",
        "Actor": "JUAN PEREZ MAMANI; FEDERACION DE REGANTES",
        "Actor1": "V.D.A.D.I.",
        "descripcion": "Pliego sobre agua potable",
        "institucion": PROPIA,
    },
    {
        "idprincipal": 3,
        "tipo": "PRUEBA",
        "fecha": "2024-01-01",
        "Actor": "ASFD",
        "Actor1": "SDFA",
        "descripcion": "FASDFASDFASD",
        "institucion": PROPIA,
    },
    {
        "idprincipal": 4,
        "tipo": "ACUERDO",
        "fecha": "2023-02-01",
        "Actor": "VICEMINISTERIO DE DESARROLLO AGROPECUARIO Y DESARROLLO INTEGRAL",
        "Actor1": "GOBERNACION DE POTOSI",
        "descripcion": "Seguimiento de acuerdo",
        "institucion": PROPIA,
    },
]
SEGUIMIENTOS = [
    {
        "idseguimiento": 11,
        "idprincipal": 1,
        "tipo": "CONFLICTO DE RIEGO",
        "fechatipo": "2024-05-10",
        "fechaseg": "2024-04-01",
        "departamento": "COCHABAMBA",
        "municipio": "PUNATA",
        "fase": "LATENTE",
        "tendencia": "CRECE",
        "medidaspresion": "0",
        "situacionactual": "Reunión convocada",
        "fuente": "Prensa",
        "contactofuente": "77712345",
    },
    {
        "idseguimiento": 12,
        "idprincipal": 4,
        "tipo": "ACUERDO",
        "fechatipo": "2023-02-01",
        "fechaseg": "1998-07-01",
        "departamento": "POTOSI",
        "municipio": "TODOS",
        "fase": "CONFRONTACIÓN",
        "tendencia": "SE MANTIENE",
        "medidaspresion": "BLOQUEO",
        "situacionactual": mojibake("Bloqueo en la carretera Potosí–Oruro"),
    },
    {
        "idseguimiento": 13,
        "idprincipal": 2,
        "tipo": "PLIEGO",
        "fechatipo": "0000-00-00",
        "fechaseg": "2024-06-01",
        "departamento": "TODOS",
        "municipio": "TODOS",
        "fase": "MANIFIESTA",
        "situacionactual": "Ampliado nacional",
    },
]
SIMAT = {"simat:principal": CASOS, "simat:seguimiento": SEGUIMIENTOS}


@pytest.fixture(autouse=True)
async def _sin_rastro():
    """What this test loads leaves with it: its cases are the ministry's own (B5-26), and other
    tests count the staging or ask for a SIMAT id that must not exist (test_simat_historico)."""
    yield
    async with SessionLocal() as session:
        for model, propias in _propias().items():  # only its own rows: others keep theirs
            ids = list(await session.scalars(select(model.id).where(propias)))
            await session.execute(delete(Propuesta).where(Propuesta.objeto_id.in_(ids)))
            await session.execute(delete(model).where(model.id.in_(ids)))
        await session.commit()


def _propias() -> dict:
    """The staging rows this test loads, by the SIMAT ids of its own cases and follow-ups."""
    casos = [str(c["idprincipal"]) for c in CASOS]
    seguimientos = [str(x["idseguimiento"]) for x in SEGUIMIENTOS]
    return {
        StagingSimatCaso: StagingSimatCaso.archivo.like("simat%")
        & StagingSimatCaso.id_fuente.in_(casos),
        StagingSimatSeguimiento: StagingSimatSeguimiento.archivo.like("simat%")
        & StagingSimatSeguimiento.id_fuente.in_(seguimientos),
    }


async def test_extract_normalize_and_report(client, make_user, institucion, monkeypatch):
    async with SessionLocal() as session:
        # run() groups organizations once per rules version, and only if no organization or person
        # proposal of that version exists. Other tests leave such rows (tablero, propuestas): start
        # from the state this test describes.
        await session.execute(
            delete(Propuesta).where(
                Propuesta.agente == "normalizer",
                Propuesta.version_prompt == config.VERSION,
                Propuesta.objeto_tipo.in_(("organizacion", "actor_posible_persona")),
            )
        )
        await session.commit()
        first = await load_mysql(session, FakeConn(SIMAT))
        again = await load_mysql(session, FakeConn(SIMAT))
        assert first["simat:principal"] == {"leidos": 4, "nuevos": 4, "actualizados": 0}
        assert again["simat:principal"]["nuevos"] == again["simat:seguimiento"]["nuevos"] == 0

        casos_antes = await session.scalar(select(func.count()).select_from(Caso))
        orgs_antes = await session.scalar(select(func.count()).select_from(Organizacion))
        previas = set(await session.scalars(select(Propuesta.id)))
        # Its own rows only: another test may have left staging the normalizer also takes.
        propias = {
            model.__tablename__: set(await session.scalars(select(model.id).where(filtro)))
            for model, filtro in _propias().items()
        }
        assert len(propias["staging_simat_caso"]) == 4
        assert len(propias["staging_simat_seguimiento"]) == 3
        conteo = await run(session)
        assert conteo["staging_simat_caso"] >= 4 and conteo["staging_simat_seguimiento"] >= 3
        assert await run(session) == {}  # idempotent for the same rules version
        mias = propias["staging_simat_caso"] | propias["staging_simat_seguimiento"]

        # the project rules rule 1: record-level proposals load only with their case.
        assert await session.scalar(select(func.count()).select_from(Caso)) == casos_antes

        props = (
            await session.scalars(
                select(Propuesta).where(
                    Propuesta.agente == "normalizer", Propuesta.id.not_in(previas)
                )  # only what this run proposed: other tests leave normalizer rows of any version
            )
        ).all()
        # the record-level proposals of its own rows; organizations are grouped across all
        props = [p for p in props if p.objeto_id in mias or not p.objeto_tipo.startswith("staging")]
        registros = [p for p in props if p.objeto_tipo.startswith("staging")]
        assert sorted(p.objeto_tipo for p in registros) == (
            ["staging_simat_caso"] * 4 + ["staging_simat_seguimiento"] * 3
        )
        by_tipo = {}
        for p in props:
            by_tipo.setdefault(p.objeto_tipo, []).append(p)
        segs = {
            p.contenido["limpio"]["situacionactual"]: p.contenido
            for p in by_tipo["staging_simat_seguimiento"]
        }

        punata = segs["Reunión convocada"]["limpio"]
        assert punata["municipio_ine"] and punata["alcance"] == "municipal"
        assert punata["fase_codigo"] == "latente" and punata["tendencia_codigo"] == "crece"
        assert punata["medidaspresion"] is None
        assert "contacto_fuente" not in punata and "77712345" not in json.dumps(segs)
        # A follow-up older than its case is an antecedent, not a bad date (reglas_v3).
        assert punata["antecedente"] is True and punata["fecha_dudosa"] is False

        potosi = segs["Bloqueo en la carretera Potosí–Oruro"]["limpio"]
        assert potosi["alcance"] == "departamental" and potosi["municipio_ine"] is None
        assert potosi["fechaseg"] is None and potosi["fecha_dudosa"] is True
        assert potosi["fase_codigo"] == "confrontacion"
        assert potosi["tendencia_codigo"] == "mantiene"
        assert segs["Ampliado nacional"]["limpio"]["alcance"] == "nacional"

        staging_prueba = await session.scalar(
            select(StagingSimatCaso.id).where(StagingSimatCaso.payload["tipo"].astext == "PRUEBA")
        )
        prueba = next(p for p in by_tipo["staging_simat_caso"] if p.objeto_id == staging_prueba)
        assert prueba.contenido["excluir"] is True

        vdadi = [p for p in by_tipo["organizacion"] if p.contenido.get("sigla") == "VDADI"]
        assert len(vdadi) == 1 and len(vdadi[0].contenido["alias"]) == 2
        # Organization proposals apply as the system on creation (automático con muestreo).
        orgs = by_tipo["organizacion"]
        assert all(p.estado == EstadoPropuesta.aprobada and p.aprobada_por_sistema for p in orgs)
        assert await session.scalar(select(func.count()).select_from(Organizacion)) > orgs_antes
        # A person actor is registered as Persona when the case loads: no inbox proposal.
        assert not by_tipo.get("actor_posible_persona")
        assert not any("actor_posible_persona" in p.contenido.get("revision", []) for p in props)
        assert all(p.version_prompt == config.VERSION for p in props)

        r = await resumen(session)
    # exact counts over its own records: the summary is of the whole staging
    problemas = {p["regla"]: p for p in contar(registros)["problemas"]}
    assert problemas["mojibake"]["antes"] == 2 and problemas["mojibake"]["despues"] == 0
    assert problemas["valor_prueba"]["despues"] == 0
    assert problemas["fecha_cero"]["antes"] >= 1 and problemas["fecha_cero"]["despues"] == 0
    assert r["staging"]["casos"] >= 4 and len(r["excluidos"]) >= 1
    # The list is capped but the count is not: the screen says how many there really are.
    assert r["pendientes_total"] >= len(r["pendientes"])
    # B5-47: the test record is listed as excluded; it is not something that waits for review
    excluido = next(x for x in r["excluidos"] if x["staging_id"] == str(staging_prueba))
    assert excluido["motivo"].startswith("Valor de prueba en «")
    assert str(prueba.id) not in {x["id"] for x in r["pendientes"]}
    async with SessionLocal() as session:
        corto = await resumen(session, limite_pendientes=0)
    assert corto["pendientes"] == [] and corto["pendientes_total"] == r["pendientes_total"]

    analista = await make_user(Rol.analista)
    await login(client, analista.email)
    # B5-48: the summary belongs to the institution that owns the SIMAT
    monkeypatch.setattr(settings, "admin_institucion", institucion.nombre)
    assert (await client.get("/api/calidad/resumen")).status_code == 200
    consulta = await make_user(Rol.consulta)
    await login(client, consulta.email)
    assert (await client.get("/api/calidad/resumen")).status_code == 403
