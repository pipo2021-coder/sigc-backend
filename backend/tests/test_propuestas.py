import re
import uuid

import pytest
from sqlalchemy import delete, func, select

from app.agents.riesgo import agent as riesgo_agent
from app.core.config import settings
from app.core.db import SessionLocal
from app.integrations.simat.extract import load_mysql
from app.models import (
    Acuerdo,
    Auditoria,
    Caso,
    CasoActor,
    Compromiso,
    Demanda,
    Entidad,
    Organizacion,
    Propuesta,
    Seguimiento,
    StagingSimatCaso,
)
from app.models.base import Alcance, Origen, Rol
from app.services.propuestas import ORIGENES, filtro_origen, origen_de
from app.services.riesgo import calcular, factores
from tests.conftest import login
from tests.test_agente_riesgo import _salida, llm_falso  # noqa: F401 (fixture)
from tests.test_classifier import normalize_only
from tests.test_simat_mysql import FakeConn

ROWS = {
    "simat:principal": [
        {
            "idprincipal": 8301,
            "tipo": "ACUERDO",
            "activo": "activo",
            "fecha": "2025-06-01",
            "Actor": "CENTRAL AGRARIA DE COLOMI",
            "Actor1": "VRHR",
            "descripcion": "Acuerdo sobre el sistema de riego de Colomi",
            "institucion": settings.simat_institucion_propia,
            "fechafirma": "2025-06-10 00:00:00",
            "lugarfirma": "Colomi",
        }
    ],
    "simat:seguimiento": [
        {
            "idseguimiento": 8311,
            "idprincipal": 8301,
            "fechaseg": "2025-05-20 00:00:00",
            "departamento": "COCHABAMBA",
            "municipio": "COLOMI",
            "fase": "LATENTE",
            "tendencia": "CRECE",
            "situacionactual": "Reunión con regantes",
            "fuente": "Prensa",
            "contactofuente": "70011122",
        }
    ],
    "simat:demandapunto": [
        {"iddemandapunto": 8321, "idprincipal": 8301, "puntonro": "1.", "descripcionpto": "Canal"}
    ],
    "simat:demandaseguimiento": [
        {
            "iddemandaseguimiento": 8331,
            "iddemandapto": 8321,
            "idprincipal": 8301,
            "fechasegdem": "2025-07-01",
            "estado": "CONCLUIDO",
            "datoscontacto": "70099988",
        }
    ],
    "simat:conveniopunto": [
        {
            "idconveniopunto": 8341,
            "idprincipal": 8301,
            "descripcionpunto": "Entrega de compuertas",
            "plazoatencion": "2025-09-30 00:00:00",
        }
    ],
    "simat:convenioseguimiento": [
        {
            "idconvenioseguimiento": 8351,
            "idconveniopunto": 8341,
            "idprincipal": 8301,
            "fechasegconv": "2025-09-01 00:00:00",
            "estado": "EN PROCESO",
        }
    ],
}
IDS = ["8301", "8311", "8321", "8331", "8341", "8351"]


def _desplazar(desplazamiento: int) -> dict:
    """The same case with every SIMAT id shifted, so each test owns its rows."""
    return {
        archivo: [
            {k: v + desplazamiento if k.startswith("id") else v for k, v in fila.items()}
            for fila in filas
        ]
        for archivo, filas in ROWS.items()
    }


async def _preparar(desplazamiento: int = 0):
    async with SessionLocal() as session:
        await load_mysql(session, FakeConn(_desplazar(desplazamiento)))
        await normalize_only(session, [str(int(i) + desplazamiento) for i in IDS])
        staging = await session.scalar(
            select(StagingSimatCaso).where(StagingSimatCaso.id_fuente == str(8301 + desplazamiento))
        )
        clasificacion = Propuesta(
            agente="classifier",
            version_prompt="prompt_v3",
            objeto_tipo="clasificacion_caso",
            objeto_id=staging.id,
            contenido={
                "clasificacion": {
                    "sector": "agua_potable_saneamiento",
                    "tipo_origen": "acuerdo",
                    "fase": None,
                    "alcance": "municipal",
                },
                "municipio_ine": "031002",
                "revision": [],
            },
            confianza=0.9,
            justificacion="Acuerdo de riego.",
        )
        organizacion = Propuesta(
            agente="normalizer",
            version_prompt="reglas_v3",
            objeto_tipo="organizacion",
            contenido={
                "nombre_normalizado": "CENTRAL AGRARIA DE COLOMI",
                "alias": [],
                "casos": [str(staging.id)],
            },
            confianza=0.95,
        )
        session.add_all([clasificacion, organizacion])
        await session.commit()
        return clasificacion.id, organizacion.id


@pytest.fixture
def duena(institucion, monkeypatch):
    """The test institution owns the SIMAT cases (settings.admin_institucion, as `make seed`)."""
    monkeypatch.setattr(settings, "admin_institucion", institucion.nombre)
    return institucion


async def test_analyst_corrects_and_loads_a_complete_case(client, make_user, duena):
    clasificacion_id, organizacion_id = await _preparar()
    analista = await make_user(Rol.analista)
    await login(client, analista.email)

    # The inbox lists it and the detail shows the source contact only to analysts.
    bandeja = (await client.get("/api/propuestas", params={"tipo": "clasificacion_caso"})).json()
    assert str(clasificacion_id) in {i["id"] for i in bandeja["items"]}
    async with SessionLocal() as session:
        vieja = Propuesta(
            agente="normalizer",
            version_prompt="reglas_v1",
            objeto_tipo="organizacion",
            contenido={"nombre_normalizado": "VERSION VIEJA", "alias": [], "casos": []},
        )
        session.add(vieja)
        await session.commit()
    orgs = (await client.get("/api/propuestas", params={"tipo": "organizacion"})).json()
    assert str(organizacion_id) in {i["id"] for i in orgs["items"]}
    assert str(vieja.id) not in {i["id"] for i in orgs["items"]}  # old rules are not reviewed
    detalle = (await client.get(f"/api/propuestas/{clasificacion_id}")).json()
    assert detalle["seguimientos"][0]["original"]["contacto_fuente"] == "70011122"
    assert len(detalle["demandas"]) == 1 and len(detalle["compromisos"]) == 1

    assert (await client.post(f"/api/propuestas/{organizacion_id}/aprobar")).status_code == 200

    url = f"/api/propuestas/{clasificacion_id}/corregir"
    sin_motivo = await client.post(url, json={"correccion": {"sector": "riego"}, "motivo": ""})
    assert sin_motivo.status_code == 422
    fuera = await client.post(url, json={"correccion": {"sector": "inventado"}, "motivo": "x" * 5})
    assert fuera.status_code == 409 and "catálogo" in fuera.json()["detail"]
    raro = await client.post(url, json={"correccion": {"titulo": "x"}, "motivo": "otro campo"})
    assert raro.status_code == 422

    ok = await client.post(url, json={"correccion": {"sector": "riego"}, "motivo": "Es riego"})
    assert ok.status_code == 200 and ok.json()["estado"] == "corregida"
    otra_vez = await client.post(f"/api/propuestas/{clasificacion_id}/aprobar")
    assert otra_vez.status_code == 409

    async with SessionLocal() as session:
        caso = await session.scalar(select(Caso).where(Caso.simat_id == 8301))
        assert re.fullmatch(r"SIGC-2025-\d{5}", caso.codigo)
        assert caso.sector_id == "riego" and caso.calidad.value == "validado"
        assert caso.institucion_propietaria_id == analista.institucion_id  # the project rules rule 8
        assert caso.estado == "acuerdo" and caso.municipio_ine == "031002"
        assert str(caso.fecha_inicio) == "2025-05-20"  # earliest follow-up, before the record
        esperado = calcular(await factores(session, caso))
        assert esperado is not None and caso.riesgo_calculado == round(esperado, 3)
        demanda = await session.scalar(select(Demanda).where(Demanda.caso_id == caso.id))
        assert demanda.numero == 1 and demanda.estado.value == "cumplida"
        assert str(demanda.fecha_atencion) == "2025-07-01"
        acuerdo = await session.scalar(select(Acuerdo).where(Acuerdo.caso_id == caso.id))
        compromiso = await session.scalar(
            select(Compromiso).where(Compromiso.acuerdo_id == acuerdo.id)
        )
        assert compromiso.estado.value == "en_cumplimiento"
        seg = await session.scalar(select(Seguimiento).where(Seguimiento.caso_id == caso.id))
        assert seg.fase == "latente" and seg.fuente == "Prensa"
        org = await session.scalar(
            select(Organizacion).where(
                Organizacion.nombre_normalizado == "CENTRAL AGRARIA DE COLOMI"
            )
        )
        actor = await session.scalar(select(CasoActor).where(CasoActor.caso_id == caso.id))
        assert actor.organizacion_id == org.id and actor.rol.value == "demandante"
        # the project rules rule 5: the load is audited as the analyst.
        auditado = await session.scalar(
            select(func.count())
            .select_from(Auditoria)
            .where(
                Auditoria.objeto_id == str(caso.id), Auditoria.usuario_id == analista.id,
                Auditoria.accion == "crear",
            )
        )  # fmt: skip
        assert auditado == 1  # plus the risk set right after, also as the analyst
        prop = await session.get(Propuesta, clasificacion_id)
        assert prop.motivo == "Es riego" and prop.revisor_id == analista.id

    cat = (await client.get("/api/catalogos")).json()
    assert "riego" in {s["codigo"] for s in cat["sectores"]}
    municipios = (await client.get("/api/catalogos/municipios", params={"q": "potosi"})).json()
    assert any(m["nombre"] == "Potosí" for m in municipios)

    ficha = (await client.get(f"/api/casos/{caso.id}")).json()
    assert ficha["codigo"] == caso.codigo and ficha["municipio"] == "Colomi"
    assert ficha["actores"][0]["nombre"] == "CENTRAL AGRARIA DE COLOMI"
    assert ficha["acuerdos"][0]["compromisos"][0]["estado"] == "en_cumplimiento"
    assert ficha["codice_expediente"] is None  # SIMAT case: no HDR
    assert "70011122" not in str(ficha)

    consulta = await make_user(Rol.consulta)
    await login(client, consulta.email)
    assert (await client.get("/api/propuestas")).status_code == 403
    ficha_consulta = await client.get(f"/api/casos/{caso.id}")
    assert ficha_consulta.status_code == 200
    assert ficha_consulta.json()["propuestas"] == []  # reviewers' reasons stay internal

    # A user of another institution does not see the case at all.
    async with SessionLocal() as session:
        otra = Entidad(nombre="Otra institución", nivel=Alcance.nacional, origen=Origen.manual)
        session.add(otra)
        await session.commit()
    otro = await make_user(Rol.analista, institucion_id=otra.id)
    await login(client, otro.email)
    assert (await client.get(f"/api/casos/{caso.id}")).status_code == 404
    # Nor the SIMAT case proposals of the owner institution (project rule).
    bandeja_otro = (await client.get("/api/propuestas")).json()
    assert all(i["objeto_tipo"] != "clasificacion_caso" for i in bandeja_otro["items"])
    assert (await client.get(f"/api/propuestas/{clasificacion_id}")).status_code == 404


async def test_admin_validates_seeing_contacts(client, make_user, duena):
    clasificacion_id, _ = await _preparar(desplazamiento=100)
    admin = await make_user(Rol.admin)
    await login(client, admin.email)
    detalle = (await client.get(f"/api/propuestas/{clasificacion_id}")).json()
    assert "contacto_fuente" in detalle["seguimientos"][0]["original"]  # since 04/11/2026


async def test_bad_corrections_are_refused_and_nothing_is_loaded(client, make_user, duena):
    clasificacion_id, organizacion_id = await _preparar(desplazamiento=200)
    analista = await make_user(Rol.analista)
    await login(client, analista.email)
    url = f"/api/propuestas/{clasificacion_id}/corregir"
    malas = ({"sector": ""}, {"tipo_origen": ["x"]}, {"alcance": {}}, {"municipio_ine": "1"})
    for correccion in malas:
        r = await client.post(url, json={"correccion": correccion, "motivo": "prueba"})
        assert r.status_code == 422, correccion
    org = f"/api/propuestas/{organizacion_id}/corregir"
    mala_sigla = {"nombre_normalizado": "X", "sigla": 123}
    r = await client.post(org, json={"correccion": mala_sigla, "motivo": "prueba"})
    assert r.status_code == 422
    municipal = await client.post(
        url, json={"correccion": {"municipio_ine": None}, "motivo": "sin municipio"}
    )
    assert municipal.status_code == 409 and "municipio" in municipal.json()["detail"]

    rechazo = await client.post(
        f"/api/propuestas/{clasificacion_id}/rechazar", json={"motivo": "No"}
    )
    assert rechazo.json()["estado"] == "rechazada"
    async with SessionLocal() as session:
        assert await session.scalar(select(Caso.id).where(Caso.simat_id == 8501)) is None


async def test_user_of_another_institution_cannot_load_simat_cases(client, make_user, duena):
    clasificacion_id, _ = await _preparar(desplazamiento=300)
    async with SessionLocal() as session:
        otra = Entidad(
            nombre="Gobernación de prueba", nivel=Alcance.departamental, origen=Origen.manual
        )
        session.add(otra)
        await session.commit()
    admin_otro = await make_user(Rol.admin, institucion_id=otra.id)
    await login(client, admin_otro.email)
    r = await client.post(f"/api/propuestas/{clasificacion_id}/aprobar")
    # The owner comes from configuration, not from whoever approves (project rule); the
    # proposal is invisible to other institutions, so it answers 404 like the inbox does.
    assert r.status_code == 404
    async with SessionLocal() as session:
        assert await session.scalar(select(Caso.id).where(Caso.simat_id == 8601)) is None


async def test_approving_an_existing_organization_merges_instead_of_duplicating(
    client, make_user, duena
):
    _, primera = await _preparar(desplazamiento=400)
    _, segunda = await _preparar(desplazamiento=500)
    analista = await make_user(Rol.analista)
    await login(client, analista.email)
    assert (await client.post(f"/api/propuestas/{primera}/aprobar")).status_code == 200
    correccion = {"nombre_normalizado": "CENTRAL AGRARIA DE COLOMI", "alias": ["CAC"]}
    r = await client.post(
        f"/api/propuestas/{segunda}/corregir", json={"correccion": correccion, "motivo": "misma"}
    )
    assert r.status_code == 200
    async with SessionLocal() as session:
        orgs = (
            await session.scalars(
                select(Organizacion).where(
                    Organizacion.nombre_normalizado == "CENTRAL AGRARIA DE COLOMI"
                )
            )
        ).all()
    assert len(orgs) == 1 and "CAC" in orgs[0].alias


async def test_approving_simat_case_in_vigilancia_creates_no_risk_proposal(
    client,
    institucion,
    make_user,
    llm_falso,  # noqa: F811 (fixture)
    cola_riesgo,
    monkeypatch,
):
    monkeypatch.setattr(settings, "admin_institucion", institucion.nombre)
    original = _desplazar

    def atendido(d):
        filas = original(d)
        filas["simat:principal"][0]["activo"] = "atendido"  # ACUERDO + ATENDIDO -> vigilancia
        return filas

    monkeypatch.setitem(globals(), "_desplazar", atendido)
    llamadas = llm_falso(_salida(medida_presion=3))
    # The organization stays pending: approving it would leave a shared-DB row other tests count.
    clasificacion_id, _ = await _preparar(desplazamiento=61_000)
    await login(client, (await make_user(Rol.analista)).email)
    r = await client.post(f"/api/propuestas/{clasificacion_id}/aprobar")
    assert r.status_code == 200, r.text
    ids = [uuid.UUID(i) for i in cola_riesgo]
    async with SessionLocal() as s:
        assert (await s.scalars(select(Caso.estado).where(Caso.id.in_(ids)))).all() == [
            "vigilancia"
        ]
        for i in ids:  # what the queued Celery task would run
            assert await riesgo_agent.evaluar_riesgo(s, i) is None
        riesgo = await s.scalars(
            select(Propuesta).where(Propuesta.agente == "riesgo", Propuesta.objeto_id.in_(ids))
        )
        assert riesgo.all() == []
    assert llamadas == []


# --- origin, arrival order and press detail ---


def _prop(agente, tipo, **contenido) -> Propuesta:
    return Propuesta(agente=agente, objeto_tipo=tipo, contenido=contenido)


def test_origen_de_follows_the_contract_rules():
    notas = [
        {"fuente": "Los Tiempos", "publicada_at": "2026-11-01T10:00:00+00:00"},
        {"fuente": "Opinión", "publicada_at": "2026-11-05T10:00:00+00:00"},
    ]  # newest wins
    prensa = origen_de(_prop("medios", "evento_medios", notas=notas))
    assert prensa == {"codigo": "prensa", "etiqueta": "Prensa", "referencia": "Opinión · 2 medios"}
    assert origen_de(_prop("abc", "bloqueo_abc", tramo="A – B"))["referencia"] == "A – B"
    manual = origen_de(_prop("detector", "pliego_caso", fuente="manual", nur="123"))
    assert (manual["codigo"], manual["referencia"]) == ("manual", "HR 123")
    assert origen_de(_prop("detector", "pliego_caso", fuente="manual"))["referencia"] == (
        "Documento subido"
    )
    codice = origen_de(_prop("detector", "caso_codice", nur="456", fuente="codice2"))
    assert (codice["codigo"], codice["referencia"]) == ("codice", "HR 456")
    assert origen_de(_prop("detector", "evaluacion_respuesta", nur="9"))["codigo"] == "codice"
    sistema = origen_de(_prop("riesgo", "riesgo_caso"))
    assert (sistema["codigo"], sistema["referencia"]) == ("sistema", "Riesgo")


async def test_filtro_origen_matches_origen_de():
    casos = [
        _prop("medios", "evento_medios", notas=[]),
        _prop("abc", "bloqueo_abc"),
        _prop("detector", "pliego_caso", fuente="manual"),
        _prop("detector", "caso_codice", nur="1"),
        _prop("riesgo", "riesgo_caso"),
        _prop("detector", "pliego_caso", nur=None),  # a null or empty nur is no CÓDICE reference
        _prop("detector", "pliego_caso", nur=""),
    ]
    async with SessionLocal() as s:
        s.add_all(casos)
        await s.commit()
        mios = [p.id for p in casos]
        try:
            for codigo in ORIGENES:
                ids = set(
                    await s.scalars(
                        select(Propuesta.id).where(Propuesta.id.in_(mios), filtro_origen(codigo))
                    )
                )
                assert ids == {p.id for p in casos if origen_de(p)["codigo"] == codigo}, codigo
        finally:  # the shared test DB: test_rebuscar counts every "manual" proposal
            await s.execute(delete(Propuesta).where(Propuesta.id.in_(mios)))
            await s.commit()


async def test_inbox_lists_newest_first_filters_origin_and_media_detail_has_image(
    client, institucion, make_user
):
    from tests.test_medios_prensa import _nota, _noticia  # noqa: PLC0415
    from tests.test_medios_prensa import _propuesta as _prop_medios

    n = await _noticia(imagen="https://img.test/x.jpg")
    vieja = await _prop_medios(institucion, [_nota(n, "Opinión")])
    nueva = await _prop_medios(institucion, [_nota(n, "Opinión"), _nota(n, "Erbol")])
    await login(client, (await make_user()).email)

    items = (await client.get("/api/propuestas?tipo=evento_medios&limit=200")).json()["items"]
    ids = [i["id"] for i in items]
    assert ids.index(nueva) < ids.index(vieja)
    assert items[ids.index(nueva)]["origen"]["referencia"] == "Opinión · 2 medios"

    r = await client.get("/api/propuestas?origen=prensa&limit=200")
    assert {nueva, vieja} <= {i["id"] for i in r.json()["items"]}
    assert all(i["origen"]["codigo"] == "prensa" for i in r.json()["items"])
    r = await client.get("/api/propuestas?origen=abc&limit=200")
    assert not {nueva, vieja} & {i["id"] for i in r.json()["items"]}
    assert (await client.get("/api/propuestas?orden=vencidos&limit=200")).status_code == 200
    assert (await client.get("/api/propuestas?orden=otro")).status_code == 422

    d = (await client.get(f"/api/propuestas/{nueva}")).json()
    assert d["origen"]["codigo"] == "prensa" and d["created_at"]
    assert [x["imagen"] for x in d["contexto"]["notas"]] == ["https://img.test/x.jpg"] * 2
