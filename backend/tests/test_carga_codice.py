import hashlib
import uuid
from datetime import timedelta

import pytest
from sqlalchemy import delete, select

from app.agents.detector.agent import PROMPT_VERSION as DETECTOR_VERSION
from app.core.config import settings
from app.core.dates import hoy_la_paz
from app.core.db import SessionLocal
from app.models import (
    Acuerdo,
    Alerta,
    Auditoria,
    Caso,
    CasoActor,
    Compromiso,
    Contacto,
    Demanda,
    Entidad,
    Evento,
    Propuesta,
    StagingCodiceDocumento,
)
from app.models.base import Alcance, Origen, Rol
from tests.conftest import login


@pytest.fixture(autouse=True)
async def limpio():
    async def borrar():
        async with SessionLocal() as s:
            await s.execute(delete(Propuesta).where(Propuesta.objeto_tipo == "caso_codice"))
            await s.execute(delete(StagingCodiceDocumento))
            casos = select(Caso.id).where(Caso.codice_expediente.like("codice2:T%"))
            eventos = select(Evento.id).where(Evento.caso_id.in_(casos))
            await s.execute(delete(Alerta).where(Alerta.objeto_id.in_(eventos)))
            await s.execute(delete(Evento).where(Evento.caso_id.in_(casos)))
            await s.execute(delete(Caso).where(Caso.codice_expediente.like("codice2:T%")))
            await s.commit()

    await borrar()
    yield
    await borrar()


@pytest.fixture
def duena(institucion, monkeypatch):
    monkeypatch.setattr(settings, "admin_institucion", institucion.nombre)
    return institucion


async def _propuesta(
    tipo="pliego",
    puntos=None,
    municipio_ine="031002",
    nur=None,
    id_=None,
    leida=True,
    fecha="2026-03-01 10:00:00",
    **det,
):
    nur = nur or f"T{uuid.uuid4().hex[:8]}"
    id_ = id_ or nur
    payload = {"id": id_, "nur": nur}
    async with SessionLocal() as s:
        fila = StagingCodiceDocumento(
            archivo="codice2", id_fuente=id_, payload=payload,
            hash_registro=hashlib.sha256(id_.encode()).hexdigest(),
        )  # fmt: skip
        s.add(fila)
        await s.flush()
        p = Propuesta(
            agente="detector", version_prompt=DETECTOR_VERSION, objeto_tipo="caso_codice",
            objeto_id=fila.id, confianza=0.9, justificacion="Es un documento relevante.",
            contenido={
                "fuente": "codice2", "nur": nur, "cite": "CITE-1", "fecha": fecha,
                "referencia": "Pliego de regantes", "institucion_remitente": "Central",
                "con_texto_hdr": True, "municipio_ine": municipio_ine, "revision": [],
                **({"escaneo": {"documento_ids": []}} if leida else {}),  # scan already read
                "deteccion": {
                    "tipo": tipo, "confianza": 0.9, "justificacion": "ok",
                    "titulo": "Pliego de regantes de Tiraque",
                    "organizacion": "CENTRAL DE REGANTES", "departamento": "COCHABAMBA",
                    "municipio": "TIRAQUE",
                    "puntos": puntos if puntos is not None else [], **det,
                },
            },
        )  # fmt: skip
        s.add(p)
        await s.commit()
        return p.id, nur


async def _caso(nur):
    async with SessionLocal() as s:
        return await s.scalar(select(Caso).where(Caso.codice_expediente == f"codice2:{nur}"))


async def test_approving_creates_the_case_with_demands(client, make_user, duena):
    puntos = [
        {"texto": "Construir la represa", "plazo": "2026-12-31"},
        {"texto": "Entregar tuberías", "plazo": None},
        {"texto": "Reunión de seguimiento", "plazo": "2026-06-01"},
    ]
    pid, nur = await _propuesta(puntos=puntos)
    analista = await make_user(Rol.analista)
    await login(client, analista.email)
    r = await client.post(f"/api/propuestas/{pid}/aprobar")
    assert r.status_code == 200, r.text
    caso = await _caso(nur)
    assert caso.codigo.startswith("SIGC-2026-") and caso.estado == "recibido"
    assert caso.tipo_origen.value == "pliego" and caso.titulo == "Pliego de regantes de Tiraque"
    assert caso.alcance == Alcance.municipal and caso.municipio_ine == "031002"
    assert caso.origen == Origen.codice and caso.calidad.value == "validado"
    assert caso.institucion_propietaria_id == duena.id and str(caso.fecha_inicio) == "2026-03-01"
    assert "Presentado por: CENTRAL DE REGANTES" in caso.descripcion
    assert caso.riesgo_calculado == round(0.1 / 3, 3)  # one overdue demand, risk set at creation
    async with SessionLocal() as s:
        dem = list(
            await s.scalars(
                select(Demanda).where(Demanda.caso_id == caso.id).order_by(Demanda.numero)
            )
        )
        assert [d.numero for d in dem] == [1, 2, 3]
        assert [str(d.plazo) if d.plazo else None for d in dem] == [
            "2026-12-31", None, "2026-06-01",
        ]  # fmt: skip
        assert all(d.origen == Origen.ia and d.calidad.value == "validado" for d in dem)
        assert await s.scalar(select(Auditoria.id).where(Auditoria.objeto_id == str(caso.id)))
    # The new case is in the analyst's case list.
    casos = (await client.get("/api/casos", params={"limit": 200})).json()
    assert caso.codigo in str(casos)


async def test_acta_creates_one_agreement_with_commitments(client, make_user, duena):
    puntos = [
        {"texto": "Dotar de agua", "plazo": "2026-09-01"},
        {"texto": "Asfaltar", "plazo": None},
    ]
    pid, nur = await _propuesta(tipo="acta", puntos=puntos, municipio_ine=None)
    await login(client, (await make_user(Rol.analista)).email)
    assert (await client.post(f"/api/propuestas/{pid}/aprobar")).status_code == 200
    caso = await _caso(nur)
    assert caso.tipo_origen.value == "acuerdo" and caso.alcance == Alcance.nacional
    async with SessionLocal() as s:
        acuerdos = list(await s.scalars(select(Acuerdo).where(Acuerdo.caso_id == caso.id)))
        assert len(acuerdos) == 1 and str(acuerdos[0].fecha_firma) == "2026-03-01"
        comp = list(
            await s.scalars(select(Compromiso).where(Compromiso.acuerdo_id == acuerdos[0].id))
        )
        assert len(comp) == 2 and not await s.scalar(
            select(Demanda.id).where(Demanda.caso_id == caso.id)
        )


async def test_correction_sets_title_and_municipality(client, make_user, duena):
    pid, nur = await _propuesta(municipio_ine=None)
    await login(client, (await make_user(Rol.analista)).email)
    r = await client.post(
        f"/api/propuestas/{pid}/corregir",
        json={"correccion": {"titulo": "Título corregido", "municipio_ine": "031002"},
              "motivo": "Municipio y título"},
    )  # fmt: skip
    assert r.status_code == 200, r.text
    caso = await _caso(nur)
    assert caso.titulo == "Título corregido" and caso.municipio_ine == "031002"
    bad, _ = await _propuesta()
    r = await client.post(
        f"/api/propuestas/{bad}/corregir",
        json={"correccion": {"municipio_ine": "999999"}, "motivo": "no existe"},
    )
    assert r.status_code == 409


async def test_hdr_with_a_case_is_refused(client, make_user, duena):
    pid, nur = await _propuesta()
    otra, _ = await _propuesta(nur=nur, id_=f"{nur}b")  # same HDR, second document
    await login(client, (await make_user(Rol.analista)).email)
    assert (await client.post(f"/api/propuestas/{pid}/aprobar")).status_code == 200
    r = await client.post(f"/api/propuestas/{otra}/aprobar")
    assert r.status_code == 409 and "ya tiene un caso" in r.json()["detail"]


async def test_other_institution_does_not_see_codice_proposals(client, make_user, duena):
    pid, _ = await _propuesta()
    async with SessionLocal() as s:
        otra = Entidad(nombre="Gobernación X", nivel=Alcance.departamental, origen=Origen.manual)
        s.add(otra)
        await s.commit()
    ajeno = await make_user(Rol.analista, institucion_id=otra.id)
    await login(client, ajeno.email)
    items = (await client.get("/api/propuestas", params={"limit": 200})).json()["items"]
    assert str(pid) not in {i["id"] for i in items}
    assert (await client.get(f"/api/propuestas/{pid}")).status_code == 404
    assert (await client.post(f"/api/propuestas/{pid}/aprobar")).status_code == 404
    r = await client.post(f"/api/propuestas/{pid}/rechazar", json={"motivo": "no corresponde"})
    assert r.status_code == 404
    async with SessionLocal() as s:
        assert (await s.get(Propuesta, pid)).estado.value == "pendiente"
    await login(client, (await make_user(Rol.analista)).email)
    lista = (await client.get("/api/propuestas", params={"tipo": "caso_codice"})).json()["items"]
    item = next(i for i in lista if i["id"] == str(pid))
    assert item["resumen"] == "Pliego de regantes de Tiraque"
    assert item["codice"]["nur"] and item["codice"]["deteccion"]["puntos"] == []


async def test_approval_without_nur_is_refused(client, make_user, duena):
    pid, _ = await _propuesta()
    async with SessionLocal() as s:
        p = await s.get(Propuesta, pid)
        p.contenido = {**p.contenido, "nur": None}
        await s.commit()
    await login(client, (await make_user(Rol.analista)).email)
    r = await client.post(f"/api/propuestas/{pid}/aprobar")
    assert r.status_code == 409 and "hoja de ruta" in r.json()["detail"]


async def test_case_belongs_to_the_ministry_whoever_approves(client, make_user, duena):
    pid, nur = await _propuesta()
    await login(client, (await make_user(Rol.analista)).email)
    assert (await client.post(f"/api/propuestas/{pid}/aprobar")).status_code == 200
    assert (await _caso(nur)).institucion_propietaria_id == duena.id


async def test_correction_rejects_tipo_origen_outside_pliego_acuerdo(client, make_user, duena):
    pid, _ = await _propuesta()
    await login(client, (await make_user(Rol.analista)).email)
    r = await client.post(
        f"/api/propuestas/{pid}/corregir",
        json={"correccion": {"tipo_origen": "conflicto"}, "motivo": "tipo equivocado"},
    )
    assert r.status_code == 422


async def test_correction_can_clear_the_organization(client, make_user, duena):
    pid, nur = await _propuesta()
    await login(client, (await make_user(Rol.analista)).email)
    r = await client.post(
        f"/api/propuestas/{pid}/corregir",
        json={"correccion": {"organizacion": None}, "motivo": "no es la organización"},
    )
    assert r.status_code == 200, r.text
    assert (await _caso(nur)).descripcion is None


async def test_matching_organization_becomes_the_demanding_actor(client, make_user, duena):
    from app.models import CasoActor, Organizacion
    from app.models.caso import RolActor

    sufijo = uuid.uuid4().hex[:6].upper()
    async with SessionLocal() as s:
        org = Organizacion(
            id=uuid.uuid4(), nombre_normalizado=f"Federación Única de Regantes {sufijo}",
            origen=Origen.manual,
        )  # fmt: skip
        s.add(org)
        await s.commit()
    pid, nur = await _propuesta(organizacion=f"FEDERACION UNICA DE REGANTES {sufijo}")
    await login(client, (await make_user(Rol.analista)).email)
    assert (await client.post(f"/api/propuestas/{pid}/aprobar")).status_code == 200
    caso = await _caso(nur)
    async with SessionLocal() as s:
        actores = (await s.execute(select(CasoActor).where(CasoActor.caso_id == caso.id))).all()
        assert [(a.organizacion_id, a.rol) for (a,) in actores] == [(org.id, RolActor.demandante)]


async def test_unknown_organization_is_created_as_the_demanding_actor(client, make_user, duena):
    """Álvaro, 03/11/2026: the approved organization always shows in Actores, new or not."""
    from app.models import CasoActor, Organizacion
    from app.models.caso import RolActor

    nombre = f"ORGANIZACION DESCONOCIDA {uuid.uuid4().hex[:6]}"
    pid, nur = await _propuesta(organizacion=nombre)
    await login(client, (await make_user(Rol.analista)).email)
    assert (await client.post(f"/api/propuestas/{pid}/aprobar")).status_code == 200
    caso = await _caso(nur)
    async with SessionLocal() as s:
        org = await s.scalar(select(Organizacion).where(Organizacion.nombre_normalizado == nombre))
        actores = list(await s.scalars(select(CasoActor).where(CasoActor.caso_id == caso.id)))
    assert org is not None and org.origen.value == "ia"
    assert [(a.organizacion_id, a.rol) for a in actores] == [(org.id, RolActor.demandante)]


async def test_a_person_name_is_not_created_as_an_organization(client, make_user, duena):
    from app.models import CasoActor, Organizacion

    pid, nur = await _propuesta(organizacion="Juan Pérez Mamani")
    await login(client, (await make_user(Rol.analista)).email)
    assert (await client.post(f"/api/propuestas/{pid}/aprobar")).status_code == 200
    caso = await _caso(nur)
    async with SessionLocal() as s:
        assert await s.scalar(select(CasoActor).where(CasoActor.caso_id == caso.id)) is None
        assert (
            await s.scalar(
                select(Organizacion).where(Organizacion.nombre_normalizado == "Juan Pérez Mamani")
            )
            is None
        )


LOTE = "/api/propuestas/lote/aprobar"
OTRO = "Hay otro caso o propuesta de esta organización: revísela una por una."


async def _lote(client, *ids):
    r = await client.post(LOTE, json={"ids": [str(i) for i in ids]})
    return {x["id"]: x for x in r.json()["resultados"]}


async def test_batch_refuses_a_pliego_of_an_organization_with_a_case(client, make_user, duena):
    from app.models import Organizacion

    nombre = f"CENTRAL {uuid.uuid4().hex[:8]}"
    async with SessionLocal() as s:
        s.add(Organizacion(nombre_normalizado=nombre, alias=[], origen=Origen.manual))
        await s.commit()
    primera, _ = await _propuesta(municipio_ine=None, organizacion=nombre)
    await login(client, (await make_user(Rol.analista)).email)
    assert (await client.post(f"/api/propuestas/{primera}/aprobar")).status_code == 200
    segunda, _ = await _propuesta(municipio_ine=None, organizacion=f"  {nombre.lower()} ")
    assert (await _lote(client, segunda))[str(segunda)]["error"] == {"status": 409, "detail": OTRO}
    # One by one the analyst still decides.
    assert (await client.post(f"/api/propuestas/{segunda}/aprobar")).status_code == 200


async def test_batch_refuses_when_another_pliego_of_the_organization_waits(
    client, make_user, duena
):
    nombre = f"Central Ñuflo {uuid.uuid4().hex[:8]}"
    otra, _ = await _propuesta(municipio_ine=None, organizacion=nombre)
    async with SessionLocal() as s:
        p = await s.get(Propuesta, otra)
        p.estado = "requiere_revision"
        await s.commit()
    pid, _ = await _propuesta(municipio_ine=None, organizacion=nombre.upper().replace("Ñ", "N"))
    await login(client, (await make_user(Rol.analista)).email)
    assert (await _lote(client, pid))[str(pid)]["error"] == {"status": 409, "detail": OTRO}


async def test_batch_with_two_pliegos_of_one_organization_opens_no_case(client, make_user, duena):
    nombre = f"CENTRAL {uuid.uuid4().hex[:8]}"
    a, nur_a = await _propuesta(municipio_ine=None, organizacion=nombre)
    b, nur_b = await _propuesta(municipio_ine=None, organizacion=nombre)
    sola, nur_sola = await _propuesta(municipio_ine=None, organizacion=f"OTRA {nombre}")
    await login(client, (await make_user(Rol.analista)).email)
    res = await _lote(client, a, b, sola)
    assert res[str(a)]["error"]["status"] == 409 and res[str(b)]["error"]["status"] == 409
    assert res[str(sola)]["estado"] == "aprobada"
    assert await _caso(nur_a) is None and await _caso(nur_b) is None
    assert await _caso(nur_sola) is not None


async def test_reactivacion_crea_contacto_del_representante(client, make_user, duena):
    from tests.test_asignacion import _caso as _caso_existente

    caso, _, _ = await _caso_existente(duena, estado="vigilancia")
    rep = {"nombre": "Dirigente de prueba", "cargo": "Secretario general"}
    original = {
        "fuente": "codice2", "nur": None, "fecha": "2026-03-01 10:00:00",
        "telefonos": ["70000000"], "escaneo": {"documento_ids": []},
        "deteccion": {
            "tipo": "pliego", "confianza": 0.9, "justificacion": "ok", "fase": "latente",
            "representante": rep, "puntos": [{"texto": "Construir la represa", "plazo": None}],
        },
    }  # fmt: skip
    async with SessionLocal() as s:
        p = Propuesta(
            agente="detector", version_prompt=DETECTOR_VERSION, objeto_tipo="reactivacion_caso",
            objeto_id=caso.id, confianza=0.9, justificacion="Mismo caso.",
            contenido={"fuente": "codice2", "caso_destino": str(caso.id), "motivo": "municipio",
                       "deteccion_original": original},
        )  # fmt: skip
        s.add(p)
        await s.commit()
    try:
        await login(client, (await make_user(Rol.analista)).email)
        r = await client.post(f"/api/propuestas/{p.id}/aprobar")
        assert r.status_code == 200, r.text
        async with SessionLocal() as s:
            (contacto,) = await s.scalars(select(Contacto).where(Contacto.caso_id == caso.id))
            assert contacto.nombre == rep["nombre"] and contacto.cargo == rep["cargo"]
            assert contacto.telefonos == ["70000000"]
            # A contact, never an actor (rule 3).
            assert not await s.scalar(select(CasoActor.caso_id).where(CasoActor.caso_id == caso.id))
    finally:
        async with SessionLocal() as s:
            await s.execute(delete(Propuesta).where(Propuesta.id == p.id))
            await s.commit()


async def test_points_of_other_ministries_and_organs_are_not_registered(client, make_user, duena):
    """Álvaro (2026-11-03): "los puntos de otro ministerio no deberían ni aparecer", same as
    another State organ or Presidencia: only points of this ministry become demands. A
    fuera_de_competencia point that names no ministry stays (the analyst decides)."""
    puntos = [
        {"texto": "Aprobar una ley antibloqueos", "que_piden": "Ley",
         "fuera_de_competencia": True, "ministerio": "otro_organo"},
        {"texto": "Un fondo avícola", "que_piden": "Fondo"},
        {"texto": "Un hospital", "que_piden": "Hospital",
         "fuera_de_competencia": True, "ministerio": "salud_deportes"},
        {"texto": "Una mesa con el Gobierno", "que_piden": "Mesa",
         "fuera_de_competencia": True, "ministerio": "presidencia"},
        {"texto": "Algo sin dueño", "que_piden": "Algo", "fuera_de_competencia": True},
    ]  # fmt: skip
    pid, nur = await _propuesta(puntos=puntos)
    await login(client, (await make_user(Rol.analista)).email)
    r = await client.post(f"/api/propuestas/{pid}/aprobar")
    assert r.status_code == 200, r.text
    caso = await _caso(nur)
    async with SessionLocal() as s:
        demandas = list(
            await s.scalars(
                select(Demanda).where(Demanda.caso_id == caso.id).order_by(Demanda.numero)
            )
        )
    assert [(d.numero, d.texto) for d in demandas] == [
        (1, "Un fondo avícola"),
        (2, "Algo sin dueño"),
    ]


MEDIDAS = [
    {"codigo": "bloqueo", "situacion": "anunciada", "cita": "bloquearemos la carretera"},
    {"codigo": "amenaza", "situacion": "en_curso", "cita": "daremos un ultimátum"},
]


async def _efectos(caso_id):
    from app.models import Evento, Seguimiento

    async with SessionLocal() as s:
        segs = list(await s.scalars(select(Seguimiento).where(Seguimiento.caso_id == caso_id)))
        evs = list(await s.scalars(select(Evento).where(Evento.caso_id == caso_id)))
    return segs, evs


async def test_measures_become_followups_and_an_announced_blockade(client, make_user, duena):
    pid, nur = await _propuesta(medidas=MEDIDAS, fecha=_hace(1))
    await login(client, (await make_user(Rol.analista)).email)
    r = await client.post(f"/api/propuestas/{pid}/aprobar")
    assert r.status_code == 200, r.text
    caso = await _caso(nur)
    segs, evs = await _efectos(caso.id)
    assert {s.medida_presion_id for s in segs} == {"bloqueo", "amenaza"} and len(segs) == 2
    assert all(
        s.origen == Origen.ia and s.calidad.value == "validado" and s.fuente_tipo == "codice"
        and s.fecha == hoy_la_paz() - timedelta(days=1)
        for s in segs
    )  # fmt: skip
    assert {s.situacion for s in segs} == {m["cita"] for m in MEDIDAS}
    assert len(evs) == 1 and evs[0].tipo_evento_id == "bloqueo" and evs[0].estado == "anunciado"
    assert evs[0].origen == Origen.ia and evs[0].municipio_ine == "031002"
    assert evs[0].geom is None  # rule 2: no point from the LLM
    assert caso.estado == "conflicto"  # an announced blockade raises the case (efectos_de_caso)


async def test_duplicate_measure_codes_make_one_followup_and_ninguna_none(client, make_user, duena):
    medidas = [
        {"codigo": "marcha", "situacion": "anunciada", "cita": "marcharemos"},
        {"codigo": "marcha", "situacion": "en_curso", "cita": "ya marchamos"},
        {"codigo": "ninguna", "situacion": "anunciada", "cita": "nada"},
    ]
    pid, nur = await _propuesta(medidas=medidas)
    await login(client, (await make_user(Rol.analista)).email)
    assert (await client.post(f"/api/propuestas/{pid}/aprobar")).status_code == 200
    segs, evs = await _efectos((await _caso(nur)).id)
    assert [s.medida_presion_id for s in segs] == ["marcha"] and segs[0].situacion == "marcharemos"
    assert evs == []


async def test_old_proposal_without_new_keys_approves_as_before(client, make_user, duena):
    pid, nur = await _propuesta()
    await login(client, (await make_user(Rol.analista)).email)
    assert (await client.post(f"/api/propuestas/{pid}/aprobar")).status_code == 200
    caso = await _caso(nur)
    assert await _efectos(caso.id) == ([], []) and caso.estado == "recibido"


def _hace(dias: int) -> str:
    from datetime import timedelta

    return f"{hoy_la_paz() - timedelta(days=dias)} 10:00:00"


async def test_recent_cerco_in_progress_opens_an_active_cerco_event(client, make_user, duena):
    medidas = [{"codigo": "cerco", "situacion": "en_curso", "cita": "cercamos la planta"}]
    pid, nur = await _propuesta(medidas=medidas, fecha=_hace(1))
    await login(client, (await make_user(Rol.analista)).email)
    assert (await client.post(f"/api/propuestas/{pid}/aprobar")).status_code == 200
    _, evs = await _efectos((await _caso(nur)).id)
    assert [(e.tipo_evento_id, e.estado) for e in evs] == [("cerco", "activo")]
    assert evs[0].geom is None


async def test_other_pressure_measures_open_their_event_too(client, make_user, duena):
    # E2 (Álvaro, 05/11): hunger strike, march, strike and takeover open events like a blockade.
    medidas = [
        {"codigo": "huelga_hambre", "situacion": "en_curso", "cita": "huelga de hambre"},
        {"codigo": "marcha", "situacion": "anunciada", "cita": "marcharemos"},
        {"codigo": "paro", "situacion": "en_curso", "cita": "paro de 48 horas"},
        {"codigo": "toma_instalaciones", "situacion": "en_curso", "cita": "tomamos la planta"},
        {"codigo": "amenaza", "situacion": "anunciada", "cita": "ultimátum"},
    ]
    pid, nur = await _propuesta(medidas=medidas, fecha=_hace(1))
    await login(client, (await make_user(Rol.analista)).email)
    assert (await client.post(f"/api/propuestas/{pid}/aprobar")).status_code == 200
    caso = await _caso(nur)
    _, evs = await _efectos(caso.id)
    assert sorted((e.tipo_evento_id, e.estado) for e in evs) == [
        ("huelga", "activo"),
        ("marcha", "anunciado"),
        ("paro", "activo"),
        ("toma_instalaciones", "activo"),
    ]
    assert caso.estado == "conflicto"


async def test_a_measure_already_open_on_the_case_opens_no_second_event(client, make_user, duena):
    # Drill 05/11 (E13): an acta saying "suspends the announced blockade" opened a second one.
    from app.services.carga_codice import registrar_medidas

    medidas = [{"codigo": "bloqueo", "situacion": "anunciada", "cita": "bloquearemos"}]
    pid, nur = await _propuesta(medidas=medidas, fecha=_hace(1))
    user = await make_user(Rol.analista)
    await login(client, user.email)
    assert (await client.post(f"/api/propuestas/{pid}/aprobar")).status_code == 200
    caso = await _caso(nur)
    async with SessionLocal() as s:
        await registrar_medidas(
            s, user, await s.get(type(caso), caso.id), medidas, hoy_la_paz(), hoy_la_paz()
        )
        await s.commit()
    segs, evs = await _efectos(caso.id)
    assert len(evs) == 1 and len(segs) == 2  # the follow-up is still recorded


async def test_a_lifted_measure_lifts_the_open_event_and_opens_none(client, make_user, duena):
    # Drill 06/11 (E14): "levantamos el bloqueo" was read as a blockade; the event stayed active.
    from app.services.carga_codice import registrar_medidas

    medidas = [{"codigo": "bloqueo", "situacion": "en_curso", "cita": "bloqueamos"}]
    pid, nur = await _propuesta(medidas=medidas, fecha=_hace(1))
    user = await make_user(Rol.analista)
    await login(client, user.email)
    assert (await client.post(f"/api/propuestas/{pid}/aprobar")).status_code == 200
    caso = await _caso(nur)
    levanta = [{"codigo": "bloqueo", "situacion": "levantada", "cita": "levantamos el bloqueo"}]
    async with SessionLocal() as s:
        await registrar_medidas(
            s, user, await s.get(type(caso), caso.id), levanta, hoy_la_paz(), hoy_la_paz()
        )
        await s.commit()
    segs, evs = await _efectos(caso.id)
    assert [(e.estado, e.fin is not None) for e in evs] == [("levantado", True)]
    nota = [x for x in segs if "levantamos" in x.situacion]
    assert len(nota) == 1 and nota[0].medida_presion_id is None  # not reported as pressure


async def test_a_lifted_measure_with_no_open_event_opens_none(client, make_user, duena):
    levanta = [{"codigo": "bloqueo", "situacion": "levantada", "cita": "levantamos el bloqueo"}]
    pid, nur = await _propuesta(medidas=levanta, fecha=_hace(1))
    await login(client, (await make_user(Rol.analista)).email)
    assert (await client.post(f"/api/propuestas/{pid}/aprobar")).status_code == 200
    caso = await _caso(nur)
    segs, evs = await _efectos(caso.id)
    assert evs == [] and caso.estado == "recibido"
    assert any("levantamos" in x.situacion for x in segs)


async def test_old_document_in_progress_measure_records_only_the_followup(client, make_user, duena):
    medidas = [{"codigo": "bloqueo", "situacion": "en_curso", "cita": "bloqueamos"}]
    pid, nur = await _propuesta(medidas=medidas, fecha=_hace(4))
    await login(client, (await make_user(Rol.analista)).email)
    assert (await client.post(f"/api/propuestas/{pid}/aprobar")).status_code == 200
    caso = await _caso(nur)
    segs, evs = await _efectos(caso.id)
    assert [s.medida_presion_id for s in segs] == ["bloqueo"] and evs == []
    assert caso.estado == "recibido"
    pid, nur = await _propuesta(medidas=medidas, fecha=_hace(3))  # the limit still counts
    assert (await client.post(f"/api/propuestas/{pid}/aprobar")).status_code == 200
    assert len((await _efectos((await _caso(nur)).id))[1]) == 1


def test_written_date_outside_the_last_year_is_ignored():
    from app.services.carga_codice import _fecha_firma

    hoy = hoy_la_paz()
    for dias, esperada in ((-1, None), (366, None), (365, True), (0, True)):
        d = {"fecha_documento": str(hoy - timedelta(days=dias))}
        assert (_fecha_firma({}, d) is not None) is bool(esperada), dias
    assert (
        str(_fecha_firma({"fecha": "2026-03-01 10:00:00"}, {"fecha_documento": "2020-01-01"}))
        == "2026-03-01"
    )


async def test_join_existing_case_records_a_blockade_measure(client, make_user, duena):
    from app.models import Seguimiento
    from tests.test_asignacion import _caso as _caso_existente

    caso, _, _ = await _caso_existente(duena, estado="vigilancia")
    original = {
        "fuente": "codice2", "nur": None, "fecha": _hace(0), "escaneo": {"documento_ids": []},
        "deteccion": {
            "tipo": "pliego", "confianza": 0.9, "justificacion": "ok", "fase": "latente",
            "puntos": [{"texto": "Construir la represa", "plazo": None}],
            "medidas": [{"codigo": "bloqueo", "situacion": "anunciada", "cita": "bloquearemos"}],
        },
    }  # fmt: skip
    async with SessionLocal() as s:
        p = Propuesta(
            agente="detector", version_prompt=DETECTOR_VERSION, objeto_tipo="reactivacion_caso",
            objeto_id=caso.id, confianza=0.9, justificacion="Mismo caso.",
            contenido={"fuente": "codice2", "caso_destino": str(caso.id), "motivo": "municipio",
                       "deteccion_original": original},
        )  # fmt: skip
        s.add(p)
        await s.commit()
    try:
        await login(client, (await make_user(Rol.analista)).email)
        r = await client.post(f"/api/propuestas/{p.id}/aprobar")
        assert r.status_code == 200, r.text
        async with SessionLocal() as s:
            segs = list(await s.scalars(select(Seguimiento).where(Seguimiento.caso_id == caso.id)))
            evs = list(await s.scalars(select(Evento).where(Evento.caso_id == caso.id)))
            estado = await s.scalar(select(Caso.estado).where(Caso.id == caso.id))
        assert [x.medida_presion_id for x in segs if x.medida_presion_id] == ["bloqueo"]
        assert [(e.tipo_evento_id, e.estado) for e in evs] == [("bloqueo", "anunciado")]
        assert (
            estado == "en_atencion"
        )  # the event leaves vigilancia alone; the reactivation moves it
    finally:
        async with SessionLocal() as s:
            await s.execute(delete(Propuesta).where(Propuesta.id == p.id))
            eventos = select(Evento.id).where(Evento.caso_id == caso.id)
            await s.execute(delete(Alerta).where(Alerta.objeto_id.in_(eventos)))
            await s.execute(delete(Evento).where(Evento.caso_id == caso.id))
            await s.commit()


def test_detection_validates_measures_against_the_catalog():
    import pytest as _pytest
    from pydantic import ValidationError

    from app.agents.detector.schema import DeteccionV3

    base = {"tipo": "pliego", "confianza": 0.9, "justificacion": "x", "fase": "latente"}
    ctx = {"fase": {"latente"}, "medida_presion": {"bloqueo", "ninguna"}}
    ok = DeteccionV3.model_validate(
        {**base, "fecha_documento": "2026-10-27", "medidas": MEDIDAS[:1]}, context=ctx
    )
    assert str(ok.fecha_documento) == "2026-10-27"
    for medidas in (
        [{"codigo": "inventada", "situacion": "anunciada", "cita": "x"}],
        [{"codigo": "bloqueo", "situacion": "ya", "cita": "x"}],
        [{"codigo": "bloqueo", "situacion": "anunciada", "cita": "x" * 201}],
        [MEDIDAS[0]] * 6,
    ):
        with _pytest.raises(ValidationError):
            DeteccionV3.model_validate({**base, "medidas": medidas}, context=ctx)


async def _aprobar_medida(client, make_user, situacion, fecha=None, **det):
    medidas = [{"codigo": "bloqueo", "situacion": situacion, "cita": "bloqueo"}]
    pid, nur = await _propuesta(medidas=medidas, fecha=fecha, **det)
    await login(client, (await make_user(Rol.analista)).email)
    assert (await client.post(f"/api/propuestas/{pid}/aprobar")).status_code == 200
    caso = await _caso(nur)
    segs, evs = await _efectos(caso.id)
    assert len(segs) == 1  # the follow-up is always recorded
    return evs


async def test_unreliable_dates_never_open_an_event(client, make_user, duena):
    # No CÓDICE date and the written one out of range or absent: today is only the follow-up date.
    for det in ({"fecha_documento": str(hoy_la_paz() - timedelta(days=400))}, {}):
        for situacion in ("en_curso", "anunciada"):
            assert await _aprobar_medida(client, make_user, situacion, "", **det) == []


async def test_announced_blockade_event_only_within_seven_days(client, make_user, duena):
    assert len(await _aprobar_medida(client, make_user, "anunciada", _hace(6))) == 1
    assert await _aprobar_medida(client, make_user, "anunciada", _hace(8)) == []


async def test_acta_with_a_recent_blockade_ends_in_acuerdo(client, make_user, duena):
    medidas = [{"codigo": "bloqueo", "situacion": "en_curso", "cita": "bloqueamos"}]
    pid, nur = await _propuesta(
        tipo="acta", puntos=[{"texto": "Asfaltar", "plazo": None}], medidas=medidas,
        fecha=_hace(1),
    )  # fmt: skip
    await login(client, (await make_user(Rol.analista)).email)
    assert (await client.post(f"/api/propuestas/{pid}/aprobar")).status_code == 200
    caso = await _caso(nur)
    assert len((await _efectos(caso.id))[1]) == 1 and caso.estado == "acuerdo"


async def test_join_acta_with_a_blockade_ends_in_acuerdo(client, make_user, duena):
    from tests.test_asignacion import _caso as _caso_existente

    caso, _, _ = await _caso_existente(duena, estado="en_atencion")
    original = {
        "fuente": "codice2", "nur": None, "fecha": _hace(1), "escaneo": {"documento_ids": []},
        "deteccion": {
            "tipo": "acta", "confianza": 0.9, "justificacion": "ok", "fase": "latente",
            "puntos": [{"texto": "Asfaltar", "plazo": None}],
            "medidas": [{"codigo": "bloqueo", "situacion": "en_curso", "cita": "bloqueamos"}],
        },
    }  # fmt: skip
    async with SessionLocal() as s:
        p = Propuesta(
            agente="detector", version_prompt=DETECTOR_VERSION, objeto_tipo="reactivacion_caso",
            objeto_id=caso.id, confianza=0.9, justificacion="Mismo caso.",
            contenido={"fuente": "codice2", "caso_destino": str(caso.id), "motivo": "municipio",
                       "deteccion_original": original},
        )  # fmt: skip
        s.add(p)
        await s.commit()
    try:
        await login(client, (await make_user(Rol.analista)).email)
        r = await client.post(
            f"/api/propuestas/{p.id}/corregir",
            json={"correccion": {"fecha_firma": str(hoy_la_paz())}, "motivo": "del acta"},
        )
        assert r.status_code == 200, r.text
        async with SessionLocal() as s:
            estado = await s.scalar(select(Caso.estado).where(Caso.id == caso.id))
            evs = list(await s.scalars(select(Evento).where(Evento.caso_id == caso.id)))
        assert len(evs) == 1 and estado == "acuerdo"
    finally:
        async with SessionLocal() as s:
            await s.execute(delete(Propuesta).where(Propuesta.id == p.id))
            eventos = select(Evento.id).where(Evento.caso_id == caso.id)
            await s.execute(delete(Alerta).where(Alerta.objeto_id.in_(eventos)))
            await s.execute(delete(Evento).where(Evento.caso_id == caso.id))
            await s.commit()


async def test_a_point_the_case_already_has_is_not_added_again(duena):
    from app.services.carga_codice import crear_demandas
    from tests.test_asignacion import _caso as _caso_existente

    caso, demanda, _ = await _caso_existente(duena, estado="en_atencion")
    riego = (
        "Construcción del sistema de riego por aspersión Wila Qala – Chojñapata, con estudio a "
        "diseño final concluido en 2025, para 320 familias."
    )
    puntos = [
        {
            "texto": "La Central Agraria Wila Qala solicita la construcción del sistema de riego "
            "por aspersión Wila Qala – Chojñapata.",
            "que_piden": "Construcción del sistema de riego por aspersión Wila Qala – Chojñapata.",
            "plazo": None,
        },
        {"texto": "Asfaltado del tramo Pucarani – Batallas", "plazo": None},
    ]
    try:
        async with SessionLocal() as s:
            (await s.get(Demanda, demanda.id)).texto = riego
            creados, omitidos = await crear_demandas(s, await s.get(Caso, caso.id), puntos)
            await s.commit()
        assert creados == 1 and omitidos == [{"texto": puntos[0]["texto"], "igual_a": 1}]
        async with SessionLocal() as s:
            (fila,) = await s.scalars(
                select(Auditoria).where(
                    Auditoria.accion == "omitir_duplicado", Auditoria.objeto_id == str(caso.id)
                )
            )
        assert fila.antes == {"texto": puntos[0]["texto"]} and fila.despues == {"igual_a": 1}
        async with SessionLocal() as s:
            filas = (
                await s.execute(
                    select(Demanda.numero, Demanda.texto)
                    .where(Demanda.caso_id == caso.id)
                    .order_by(Demanda.numero)
                )
            ).all()
        assert [tuple(f) for f in filas] == [
            (1, riego), (2, "Asfaltado del tramo Pucarani – Batallas")
        ]  # fmt: skip
    finally:
        async with SessionLocal() as s:
            await s.execute(delete(Caso).where(Caso.id == caso.id))
            await s.commit()


async def test_the_same_pliego_re_read_is_not_added_again(duena):
    # Drill 05/11 (E15): the same pliego uploaded again as a PDF duplicated points 2 and 3: the
    # re-read paraphrased "que_piden" differently, while "texto" is the document's own words.
    texto = (
        "Apoyo técnico para la construcción de estanques piscícolas para 60 familias pescadoras."
    )
    filas = await _nuevos(
        duena, texto, "pendiente",
        [{"texto": texto, "que_piden": "Brindar asesoría para construir piscinas de peces.",
          "plazo": None}],
    )  # fmt: skip
    assert filas == [texto]


async def _nuevos(duena, existente, estado, puntos):
    """Numbers and texts of the case's demands after `crear_demandas` on `puntos`."""
    from app.services.carga_codice import crear_demandas
    from tests.test_asignacion import _caso as _caso_existente

    caso, demanda, _ = await _caso_existente(duena, estado="en_atencion")
    try:
        async with SessionLocal() as s:
            d = await s.get(Demanda, demanda.id)
            d.texto, d.estado = existente, estado
            await crear_demandas(s, await s.get(Caso, caso.id), puntos)
            await s.commit()
        async with SessionLocal() as s:
            return list(
                await s.scalars(
                    select(Demanda.texto).where(Demanda.caso_id == caso.id).order_by(Demanda.numero)
                )
            )
    finally:
        async with SessionLocal() as s:
            await s.execute(delete(Caso).where(Caso.id == caso.id))
            await s.commit()


async def test_a_short_generic_point_is_kept(duena):
    punto = {
        "texto": "Perforación de pozos para la comunidad Tiquimani",
        "que_piden": "Perforación de pozos", "plazo": None,
    }  # fmt: skip
    textos = await _nuevos(duena, "Perforación de pozos en Antaquira", "pendiente", [punto])
    assert textos[1:] == [punto["texto"]]


async def test_a_point_equal_to_a_fulfilled_one_is_kept(duena):
    riego = "Construcción del sistema de riego por aspersión Wila Qala – Chojñapata"
    punto = {"texto": riego, "plazo": None}
    assert await _nuevos(duena, riego, "cumplida", [punto]) == [riego, riego]


async def test_a_placeholder_point_is_not_added_to_a_case_that_has_its_points(duena):
    # Simulacro FERDE (05/11/2026): the second letter "reiterates the pliego of 3 November and
    # adds a point"; the detector wrote the placeholder "Atender los puntos planteados en el
    # pliego del 3 de noviembre", which joined the case beside the points it stands for.
    textos = await _nuevos(
        duena, "Conclusión de la represa de Toledo, paralizada desde 2025.", "pendiente",
        [
            {"texto": "Atender los puntos planteados en el pliego del 3 de noviembre",
             "que_piden": "Atender los puntos del pliego presentado el 3 de noviembre, que el "
             "texto no detalla", "plazo": None},
            {"texto": "Dotación de 20 motobombas para las comunidades de Toledo", "plazo": None},
        ],
    )  # fmt: skip
    assert textos == [
        "Conclusión de la represa de Toledo, paralizada desde 2025.",
        "Dotación de 20 motobombas para las comunidades de Toledo",
    ]
