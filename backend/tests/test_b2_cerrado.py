"""B2-08: a closed case is read-only from the ficha and no agent spends the model on it."""

import uuid
from datetime import date

import pytest
from sqlalchemy import func, select

from app.agents import llm
from app.agents.arbol_causas import agent as arbol_agent
from app.agents.arbol_causas import tasks as arbol_tasks
from app.agents.lectura_proyectos import agent as lectura_agent
from app.agents.parecidos import agent as parecidos_agent
from app.agents.parecidos import tasks as parecidos_tasks
from app.agents.recomendador import agent as recomendador_agent
from app.agents.recomendador import tasks as recomendador_tasks
from app.agents.riesgo import agent as riesgo_agent
from app.api import documentos as documentos_api
from app.core.config import settings
from app.core.db import SessionLocal
from app.models import (
    Acuerdo,
    Auditoria,
    Caso,
    CasoActor,
    CasoDocumento,
    CasoHdr,
    Compromiso,
    Demanda,
    Evento,
    Organizacion,
    Propuesta,
    Respuesta,
    Seguimiento,
)
from app.models.base import Origen
from app.models.propuesta import EstadoPropuesta
from app.services.parecidos_desenlace import parecidos_con_lecciones
from tests.conftest import login
from tests.test_asignacion import _caso, _unidad
from tests.test_parecidos_desenlace import nuevo_caso, vec

CERRADO = "El caso está cerrado."
MOTIVO = "Motivo suficientemente largo"
HOY = date.today().isoformat()
PDF = {"archivo": ("a.pdf", b"%PDF-1.4\n%%EOF", "application/pdf")}

# (method, path, json body, multipart files); ids filled from the fixture.
RUTAS = [
    ("post", "/api/casos/{caso}/seguimientos",
     {"fecha": HOY, "situacion": "Pasó algo", "fuente_tipo": "unidad", "fase": "crisis"}, None),
    ("patch", "/api/casos/{caso}", {"titulo": "Otro título"}, None),
    ("post", "/api/casos/{caso}/demandas", {"texto": "Nueva demanda"}, None),
    ("patch", "/api/demandas/{demanda}", {"texto": "Otro texto"}, None),
    ("post", "/api/casos/{caso}/acuerdos", {"fecha_firma": HOY}, None),
    ("patch", "/api/acuerdos/{acuerdo}", {"lugar": "Otro lugar"}, None),
    ("post", "/api/acuerdos/{acuerdo}/compromisos", {"texto": "Nuevo compromiso"}, None),
    ("patch", "/api/compromisos/{compromiso}", {"texto": "Otro texto"}, None),
    ("patch", "/api/casos/{caso}/prioridad", {"riesgo": 0.9, "motivo": MOTIVO}, None),
    ("patch", "/api/casos/{caso}/riesgo-nivel", {"nivel": "bajo", "motivo": MOTIVO}, None),
    ("post", "/api/casos/{caso}/riesgo/confirmar", None, None),
    ("post", "/api/casos/{caso}/arbol-causas", None, None),
    ("post", "/api/casos/{caso}/recomendaciones/generar", None, None),
    ("post", "/api/casos/{caso}/recomendaciones/valorar", {"indice": 0, "util": True}, None),
    ("post", "/api/casos/{caso}/actores", {"organizacion_id": "{org}", "rol": "demandante"}, None),
    ("delete", "/api/casos/{caso}/actores/{actor}", None, None),
    ("post", "/api/casos/{caso}/eventos", {"tipo_evento": "bloqueo", "estado": "activo"}, None),
    ("post", "/api/bloqueos",
     {"caso_id": "{caso}", "estado": "activo", "inicio": f"{HOY}T08:00:00-04:00"}, None),
    ("post", "/api/asignaciones",
     {"objeto_tipo": "demanda", "objeto_id": "{demanda}", "entidad_id": "{unidad}"}, None),
    ("post", "/api/respuestas", {"demanda_id": "{demanda}", "cite": "CITE-2", "fecha": HOY}, None),
    ("post", "/api/respuestas/{respuesta}/evaluar", {"resultado": "no_satisface"}, None),
    ("post", "/api/casos/{caso}/hdr", {"fuente": "codice2", "nur": "MDPYEP/2026-00001"}, None),
    ("delete", "/api/casos/{caso}/hdr/{hdr}", None, None),
    ("post", "/api/casos/{caso}/seguimientos/{seguimiento}/documento", None, PDF),
    ("post", "/api/casos/{caso}/respuestas/{respuesta}/documento", None, PDF),
    ("post", "/api/documentos/carga", None,
     {**PDF, "tipo": (None, "evidencia"), "caso_id": (None, "{caso}")}),
    ("post", "/api/propuestas/{arbol}/confirmar", None, None),
    ("post", "/api/propuestas/{competencia}/confirmar", None, None),
    ("post", "/api/casos/{caso}/arbol-causas/corregir",
     {"propuesta_id": "{arbol}", "problema": "Otro problema"}, None),
]  # fmt: skip


@pytest.fixture
async def cerrado(institucion):
    caso, demanda, compromiso = await _caso(institucion, estado="cerrado", fase="latente")
    unidad = await _unidad(institucion.id)
    async with SessionLocal() as s:
        org = Organizacion(
            id=uuid.uuid4(), nombre_normalizado=f"org {uuid.uuid4().hex[:6]}", origen=Origen.manual
        )
        s.add(org)
        await s.flush()
        actor = CasoActor(caso_id=caso.id, organizacion_id=org.id, rol="demandado")
        nur = f"H{uuid.uuid4().hex[:8]}"
        hdr = CasoHdr(caso_id=caso.id, fuente="codice2", nur=nur, origen="manual")
        seg = Seguimiento(
            caso_id=caso.id, fecha=date.today(), situacion="CÓDICE", fuente_tipo="unidad",
            origen=Origen.codice,
        )  # fmt: skip
        resp = Respuesta(
            entidad_id=unidad.id, fecha=date.today(), cite="CITE-1", demanda_id=demanda.id,
            origen=Origen.codice,
        )  # fmt: skip
        # what the system applied before the case closed: a tree and a demand's unit
        arbol = Propuesta(
            agente="arbol_causas", objeto_tipo="arbol_causas_caso", objeto_id=caso.id,
            version_prompt="prompt_v1", contenido={"problema": "Sin agua", "causas": []},
            confianza=0.8, estado=EstadoPropuesta.aprobada, aprobada_por_sistema=True,
        )  # fmt: skip
        competencia = Propuesta(
            agente="competencia", objeto_tipo="competencia_demanda", objeto_id=demanda.id,
            contenido={"caso_id": str(caso.id), "cargo_id": str(unidad.id),
                       "fuera_de_competencia": False},
            estado=EstadoPropuesta.aprobada, aprobada_por_sistema=True,
        )  # fmt: skip
        s.add_all([actor, hdr, seg, resp, arbol, competencia])
        await s.flush()
        (await s.get(Caso, caso.id)).arbol_causas = {"propuesta_id": str(arbol.id), "causas": []}
        await s.commit()
        return {
            "caso": caso.id, "demanda": demanda.id, "compromiso": compromiso.id,
            "acuerdo": compromiso.acuerdo_id, "unidad": unidad.id, "org": org.id,
            "actor": actor.id, "hdr": hdr.id, "seguimiento": seg.id, "respuesta": resp.id,
            "arbol": arbol.id, "competencia": competencia.id,
        }  # fmt: skip


async def _foto(ids) -> tuple:
    async with SessionLocal() as s:
        c = await s.get(Caso, ids["caso"])
        caso = (
            c.titulo, c.fase, c.estado, c.riesgo_manual, c.riesgo_nivel, c.calidad, c.arbol_causas
        )  # fmt: skip

        async def n(model, *where):
            return await s.scalar(select(func.count()).select_from(model).where(*where))

        d = await s.get(Demanda, ids["demanda"])
        k = await s.get(Compromiso, ids["compromiso"])
        a = await s.get(Acuerdo, ids["acuerdo"])
        r = await s.get(Respuesta, ids["respuesta"])
        propuestas = [str(ids["arbol"]), str(ids["competencia"])]
        return (
            caso,
            (d.texto, d.entidad_responsable_id, d.estado),
            (k.texto, a.lugar, r.evaluacion, r.documento_id),
            await n(Seguimiento, Seguimiento.caso_id == ids["caso"]),
            await n(Evento, Evento.caso_id == ids["caso"]),
            await n(CasoActor, CasoActor.caso_id == ids["caso"]),
            await n(CasoHdr, CasoHdr.caso_id == ids["caso"]),
            await n(Demanda, Demanda.caso_id == ids["caso"]),
            await n(Acuerdo, Acuerdo.caso_id == ids["caso"]),
            await n(Respuesta, Respuesta.demanda_id == ids["demanda"]),
            await n(CasoDocumento, CasoDocumento.caso_id == ids["caso"]),
            await n(Auditoria, Auditoria.objeto_id.in_(propuestas)),
            (await s.get(Propuesta, ids["arbol"])).estado,
            (await s.get(Propuesta, ids["competencia"])).estado,
        )


def _llenar(valor, ids):
    if isinstance(valor, str):
        return valor.format(**{k: str(v) for k, v in ids.items()})
    if isinstance(valor, dict):
        return {k: _llenar(v, ids) for k, v in valor.items()}
    if isinstance(valor, tuple):
        return tuple(_llenar(v, ids) for v in valor)
    return valor


@pytest.mark.parametrize(("metodo", "ruta", "cuerpo", "archivos"), RUTAS)
async def test_closed_case_rejects_every_write_of_the_ficha(
    client, make_user, cerrado, monkeypatch, metodo, ruta, cuerpo, archivos
):
    cola = []
    monkeypatch.setattr(arbol_tasks.generar, "delay", cola.append)
    monkeypatch.setattr(recomendador_tasks.caso, "delay", cola.append)
    monkeypatch.setattr(settings, "recomendador_activo", True)
    monkeypatch.setattr(documentos_api, "encolar", lambda tarea, *_: cola.append(tarea) or {})

    async def duena(*_):  # the SIMAT owner: past the upload's own permission check
        return True

    monkeypatch.setattr(documentos_api, "_duena", duena)
    u = await make_user()
    await login(client, u.email)
    antes = await _foto(cerrado)
    kwargs = {"files": _llenar(archivos, cerrado)} if archivos else {}
    if cuerpo is not None:
        kwargs["json"] = _llenar(cuerpo, cerrado)
    r = await client.request(metodo.upper(), _llenar(ruta, cerrado), **kwargs)
    assert r.status_code == 409, r.text
    assert r.json()["detail"] == CERRADO
    assert await _foto(cerrado) == antes
    assert cola == []


@pytest.fixture
def modelo(monkeypatch):
    llamadas = []

    async def fake(sistema, usuario, esquema, **_):
        llamadas.append(sistema)
        raise AssertionError("a closed case reached the model")

    monkeypatch.setattr(llm, "completar_json", fake)
    return llamadas


async def test_agents_never_call_the_model_for_a_closed_case(institucion, modelo, monkeypatch):
    caso, *_ = await _caso(institucion, estado="cerrado")
    async with SessionLocal() as s:
        assert await arbol_agent.proponer_arbol(s, caso.id) is None
    async with SessionLocal() as s:
        assert await recomendador_agent.generar(s, caso.id, forzar=True) is None
    async with SessionLocal() as s:
        assert await lectura_agent.leer(s, caso.id) is None
    async with SessionLocal() as s:
        assert await riesgo_agent.evaluar_riesgo(s, caso.id) is None
    assert modelo == []


async def test_parecidos_neither_queues_nor_calls_the_model_for_a_closed_case(
    institucion, modelo, monkeypatch
):
    cola = []
    monkeypatch.setattr(parecidos_tasks.lecciones, "delay", cola.append)
    base = await nuevo_caso(institucion.id, [vec(0)], estado="cerrado")
    for _ in range(2):  # enough history for lessons: only the state stops them
        await nuevo_caso(institucion.id, [vec(0)], estado="cerrado")
    async with SessionLocal() as s:
        assert await parecidos_agent.generar(s, base.id) is None
    async with SessionLocal() as s:
        caso = await s.get(Caso, base.id)
        res = await parecidos_con_lecciones(s, caso)
    assert res["estado"] == "listo" and res["total"] >= 2
    assert cola == [] and modelo == []


async def test_closing_still_works_from_vigilancia(client, make_user, institucion):
    caso, *_ = await _caso(institucion, estado="vigilancia")
    u = await make_user()
    await login(client, u.email)
    r = await client.post(f"/api/casos/{caso.id}/cerrar", json={"motivo": MOTIVO})
    assert r.status_code == 200
    async with SessionLocal() as s:
        assert (await s.get(Caso, caso.id)).estado == "cerrado"
