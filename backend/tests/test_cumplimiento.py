import uuid
from datetime import datetime, timedelta

from sqlalchemy import func, select

from app.agents.deadlines.agent import run as run_deadlines
from app.api.compromisos import situacion
from app.core.dates import hoy_la_paz
from app.core.db import SessionLocal
from app.models import (
    Acuerdo,
    Alerta,
    Auditoria,
    CasoDocumento,
    Compromiso,
    Demanda,
    Documento,
    Respuesta,
)
from app.models.alerta import TipoAlerta
from app.models.base import Origen, Rol
from app.models.demanda import EstadoCompromiso, EstadoDemanda
from tests.conftest import login
from tests.test_evaluacion import _escenario, _evaluar

PENDIENTE = {"tipo": "pendiente", "texto": "Perforar el pozo", "fecha_limite": None}


def _cuerpo(resultado, cumplimiento=None):
    return {"resultado": resultado, **({"cumplimiento": cumplimiento} if cumplimiento else {})}


def _pendiente(dias=1):
    return {**PENDIENTE, "fecha_limite": (hoy_la_paz() + timedelta(days=dias)).isoformat()}


async def _post(client, rid, resultado, cumplimiento=None):
    return await client.post(
        f"/api/respuestas/{rid}/evaluar", json=_cuerpo(resultado, cumplimiento)
    )


async def _cumplimientos(caso_id):
    async with SessionLocal() as s:
        acuerdos = list(
            await s.scalars(
                select(Acuerdo).where(Acuerdo.caso_id == caso_id, Acuerdo.es_cumplimiento)
            )
        )
        comps = list(
            await s.scalars(
                select(Compromiso).where(Compromiso.acuerdo_id.in_([a.id for a in acuerdos]))
            )
        )
        return acuerdos, comps


async def _demanda(did):
    async with SessionLocal() as s:
        return await s.get(Demanda, did)


async def _pendiente_creado(client, make_user, institucion):
    a = await make_user(Rol.analista)
    await login(client, a.email)
    caso, d, c, resp = await _escenario(institucion)
    r = await _post(client, resp["demanda"], "satisface", _pendiente())
    assert r.status_code == 200, r.text
    return a, caso, d, c, resp


async def test_satisface_on_demand_requires_cumplimiento(client, make_user, institucion):
    await login(client, (await make_user(Rol.analista)).email)
    _, d, _, resp = await _escenario(institucion)
    r = await _post(client, resp["demanda"], "satisface")
    assert r.status_code == 422
    assert r.json()["detail"] == "Indique si se cumplió en el acto o qué falta cumplir."
    assert (await _demanda(d.id)).estado == EstadoDemanda.pendiente


async def test_en_el_acto_marks_cumplida(client, make_user, institucion):
    await login(client, (await make_user(Rol.analista)).email)
    _, d, _, resp = await _escenario(institucion)
    r = await _post(client, resp["demanda"], "satisface", {"tipo": "en_el_acto"})
    assert r.json()["item_estado"] == "cumplida"
    dem = await _demanda(d.id)
    assert dem.estado == EstadoDemanda.cumplida and dem.fecha_atencion == hoy_la_paz()


async def test_pendiente_creates_one_commitment_under_a_single_fulfilment_agreement(
    client, make_user, institucion
):
    _, caso, d, _, resp = await _pendiente_creado(client, make_user, institucion)
    dem = await _demanda(d.id)
    assert dem.estado == EstadoDemanda.atendida
    acuerdos, comps = await _cumplimientos(caso.id)
    assert len(acuerdos) == 1 and acuerdos[0].fecha_firma is None
    assert acuerdos[0].origen == Origen.manual
    (k,) = comps
    assert k.demanda_id == d.id and k.texto == "Perforar el pozo"
    assert k.entidad_responsable_id == dem.entidad_responsable_id and k.asignado_at
    assert k.estado == EstadoCompromiso.pendiente and k.origen == Origen.manual
    assert k.calidad.value == "validado"
    # a second demand of the same case reuses the agreement
    async with SessionLocal() as s:
        d2 = Demanda(
            caso_id=caso.id, numero=2, texto="Otra", origen=Origen.manual,
            entidad_responsable_id=dem.entidad_responsable_id, asignado_at=dem.asignado_at,
        )  # fmt: skip
        s.add(d2)
        await s.flush()
        r2 = Respuesta(
            entidad_id=dem.entidad_responsable_id, fecha=hoy_la_paz(), cite="X",
            origen=Origen.codice, demanda_id=d2.id,
        )  # fmt: skip
        s.add(r2)
        await s.commit()
        rid2 = r2.id
    assert (await _post(client, rid2, "satisface", _pendiente(2))).status_code == 200
    acuerdos, comps = await _cumplimientos(caso.id)
    assert len(acuerdos) == 1 and len(comps) == 2


async def test_pendiente_alerts_the_unit_liaison_and_deadlines_apply(
    client, make_user, institucion
):
    a = await make_user(Rol.analista)
    await login(client, a.email)
    caso, d, _, resp = await _escenario(institucion)
    unidad = (await _demanda(d.id)).entidad_responsable_id
    enlace = await make_user(Rol.entidad, entidad_id=unidad)
    await _post(client, resp["demanda"], "satisface", _pendiente(1))
    _, (k,) = await _cumplimientos(caso.id)
    async with SessionLocal() as s:
        al = list(
            await s.scalars(
                select(Alerta).where(Alerta.objeto_id == k.id, Alerta.tipo == TipoAlerta.asignado)
            )
        )
        assert len(al) == 1
        assert [x["usuario_id"] for x in al[0].destinatarios] == [str(enlace.id)]
        await run_deadlines(s)
        await s.commit()
        pv = list(
            await s.scalars(
                select(Alerta).where(Alerta.objeto_id == k.id, Alerta.tipo == TipoAlerta.por_vencer)
            )
        )
        assert len(pv) == 1
    # the liaison sees the new commitment in their inbox
    await client.post("/api/auth/logout")
    await login(client, enlace.email)
    j = (await client.get("/api/compromisos")).json()
    assert str(k.id) in {i["id"] for i in j["items"]}


async def test_codice_reply_to_fulfilment_commitment_closes_it_and_the_demand(
    client, make_user, institucion
):
    _, caso, d, _, _ = await _pendiente_creado(client, make_user, institucion)
    _, (k,) = await _cumplimientos(caso.id)
    async with SessionLocal() as s:
        r = Respuesta(
            entidad_id=k.entidad_responsable_id, fecha=hoy_la_paz(), cite="CITE-K",
            origen=Origen.codice, compromiso_id=k.id,
        )  # fmt: skip
        s.add(r)
        await s.commit()
        rid = r.id
    res = await _evaluar(client, rid, "satisface")
    assert res.json()["item_estado"] == "cumplido"
    assert (await _demanda(d.id)).estado == EstadoDemanda.cumplida
    assert (await _demanda(d.id)).fecha_atencion == hoy_la_paz()


async def test_reevaluating_deletes_unanswered_commitment_and_reopens_demand(
    client, make_user, institucion
):
    _, caso, d, _, resp = await _pendiente_creado(client, make_user, institucion)
    _, (k,) = await _cumplimientos(caso.id)
    r = await _evaluar(client, resp["demanda"], "parcial")
    assert r.status_code == 200 and r.json()["item_estado"] == "pendiente"
    assert (await _demanda(d.id)).estado == EstadoDemanda.pendiente
    assert (await _cumplimientos(caso.id))[1] == []
    async with SessionLocal() as s:
        acc = await s.scalars(select(Auditoria.accion).where(Auditoria.objeto_id == str(k.id)))
        assert "eliminar" in set(acc)


async def test_reevaluating_with_replies_on_the_commitment_is_409(client, make_user, institucion):
    _, caso, d, _, resp = await _pendiente_creado(client, make_user, institucion)
    _, (k,) = await _cumplimientos(caso.id)
    async with SessionLocal() as s:
        s.add(
            Respuesta(
                entidad_id=k.entidad_responsable_id,
                fecha=hoy_la_paz(),
                cite="K",
                origen=Origen.codice,
                compromiso_id=k.id,
            )  # fmt: skip
        )
        await s.commit()
    r = await _evaluar(client, resp["demanda"], "parcial")
    assert r.status_code == 409
    assert r.json()["detail"] == "La demanda ya tiene un compromiso de cumplimiento en curso."
    assert (await _demanda(d.id)).estado == EstadoDemanda.atendida
    async with SessionLocal() as s:
        ev = (await s.get(Respuesta, resp["demanda"])).evaluacion
        assert ev["resultado"] == "satisface"
    assert len((await _cumplimientos(caso.id))[1]) == 1


async def _documento(caso_id, vinculado=True):
    async with SessionLocal() as s:
        doc = Documento(tipo="otro", archivo_path="x.pdf", sha256=uuid.uuid4().hex * 2)
        s.add(doc)
        await s.flush()
        if vinculado:
            s.add(CasoDocumento(caso_id=caso_id, documento_id=doc.id, origen=Origen.manual))
        await s.commit()
        return doc.id


async def test_cumplir_with_foreign_document_is_422_and_twice_is_409(
    client, make_user, institucion
):
    _, caso, d, _, _ = await _pendiente_creado(client, make_user, institucion)
    _, (k,) = await _cumplimientos(caso.id)
    ajeno = await _documento(caso.id, vinculado=False)
    r = await client.post(f"/api/compromisos/{k.id}/cumplir", json={"documento_id": str(ajeno)})
    assert r.status_code == 422
    propio = await _documento(caso.id)
    r = await client.post(f"/api/compromisos/{k.id}/cumplir", json={"documento_id": str(propio)})
    assert r.status_code == 200
    async with SessionLocal() as s:
        kk = await s.get(Compromiso, k.id)
        assert kk.estado == EstadoCompromiso.cumplido and kk.evidencia_documento_id == propio
        assert (await s.get(Demanda, d.id)).estado == EstadoDemanda.cumplida
    r = await client.post(f"/api/compromisos/{k.id}/cumplir", json={"documento_id": str(propio)})
    assert r.status_code == 409


async def test_ficha_says_when_a_commitment_was_fulfilled(client, make_user, institucion):
    """B2-30: the ficha dates a cumplido commitment by the audit row that closed it."""
    _, caso, _, _, _ = await _pendiente_creado(client, make_user, institucion)
    _, (k,) = await _cumplimientos(caso.id)

    def compromiso(ficha):
        return next(c for a in ficha["acuerdos"] for c in a["compromisos"] if c["id"] == str(k.id))

    assert compromiso((await client.get(f"/api/casos/{caso.id}")).json())["cumplido_at"] is None
    assert (await client.post(f"/api/compromisos/{k.id}/cumplir", json={})).status_code == 200
    async with SessionLocal() as s:  # a later edit of the closed row does not move the date
        (await s.get(Compromiso, k.id)).texto = "Editado después"
        await s.commit()
    cumplido_at = compromiso((await client.get(f"/api/casos/{caso.id}")).json())["cumplido_at"]
    async with SessionLocal() as s:
        cierre = await s.scalar(
            select(func.min(Auditoria.fecha)).where(
                Auditoria.objeto_tipo == "compromiso", Auditoria.objeto_id == str(k.id),
                Auditoria.despues["estado"].astext == "cumplido",
            )
        )  # fmt: skip
    assert cumplido_at is not None and datetime.fromisoformat(cumplido_at) == cierre


async def test_atendida_demand_is_not_returnable_nor_has_its_own_deadline_state(
    client, make_user, institucion
):
    assert situacion(EstadoDemanda.atendida, hoy_la_paz() - timedelta(days=5), hoy_la_paz()) == (
        "cerrado"
    )
    _, caso, d, _, _ = await _pendiente_creado(client, make_user, institucion)
    ficha = (await client.get(f"/api/casos/{caso.id}")).json()
    dem = next(x for x in ficha["demandas"] if x["id"] == str(d.id))
    assert dem["cerrado"] and not dem["puede_devolver"]
    comps = [c for a in ficha["acuerdos"] if a["es_cumplimiento"] for c in a["compromisos"]]
    assert comps and comps[0]["evidencia_documento_id"] is None


MSJ_GESTION = "El compromiso de cumplimiento se gestiona desde la evaluación de la demanda."


async def test_main_flow_through_the_api(client, make_user, institucion):
    from app.models import Caso, CasoHdr  # noqa: PLC0415
    from app.models.alerta import TipoAlerta  # noqa: PLC0415

    a, caso, d, c, resp = await _pendiente_creado(client, make_user, institucion)
    async with SessionLocal() as s:
        s.add(CasoHdr(caso_id=caso.id, fuente="codice2", nur="E-FLUJO1", origen="manual"))
        await s.commit()
    # the commitment of the agreement is still open: close it by evaluation first
    assert (await _evaluar(client, resp["compromiso"], "satisface")).status_code == 200
    _, (k,) = await _cumplimientos(caso.id)
    doc = await _documento(caso.id)
    r = await client.post(f"/api/compromisos/{k.id}/cumplir", json={"documento_id": str(doc)})
    assert r.status_code == 200 and r.json()["caso_estado"] == "vigilancia"
    assert (await _demanda(d.id)).estado == EstadoDemanda.cumplida
    async with SessionLocal() as s:
        assert (await s.get(Caso, caso.id)).estado == "vigilancia"
        (alerta,) = list(
            await s.scalars(
                select(Alerta).where(
                    Alerta.objeto_id == caso.id, Alerta.tipo == TipoAlerta.cerrar_codice
                )
            )
        )
    assert alerta.destinatarios[0]["hdrs"] == ["Ministerio E-FLUJO1"]


async def test_reevaluating_in_vigilancia_that_would_reopen_is_409(client, make_user, institucion):
    from app.models import Caso  # noqa: PLC0415

    await login(client, (await make_user(Rol.analista)).email)
    caso, d, _, resp = await _escenario(institucion)
    assert (
        await _post(client, resp["demanda"], "satisface", {"tipo": "en_el_acto"})
    ).status_code == 200
    async with SessionLocal() as s:
        (await s.get(Caso, caso.id)).estado = "vigilancia"
        await s.commit()
    r = await _evaluar(client, resp["demanda"], "parcial")
    assert r.status_code == 409
    assert r.json()["detail"] == "El caso está en vigilancia: regístrelo como reactivación."
    assert (await _demanda(d.id)).estado == EstadoDemanda.cumplida
    async with SessionLocal() as s:
        assert (await s.get(Respuesta, resp["demanda"])).evaluacion["resultado"] == "satisface"


async def test_reevaluating_keeps_the_evidence_closed_commitment(client, make_user, institucion):
    _, caso, d, _, _ = await _pendiente_creado(client, make_user, institucion)
    _, (k,) = await _cumplimientos(caso.id)
    async with SessionLocal() as s:
        r = Respuesta(
            entidad_id=k.entidad_responsable_id, fecha=hoy_la_paz(), cite="CITE-K",
            origen=Origen.codice, compromiso_id=k.id,
        )  # fmt: skip
        s.add(r)
        await s.commit()
        rid = r.id
    assert (await _evaluar(client, rid, "satisface")).status_code == 200
    doc = await _documento(caso.id)
    async with SessionLocal() as s:
        (await s.get(Compromiso, k.id)).evidencia_documento_id = doc
        await s.commit()
    r = await _evaluar(client, rid, "parcial")
    assert r.status_code == 200
    async with SessionLocal() as s:
        kk = await s.get(Compromiso, k.id)
        assert kk.estado == EstadoCompromiso.cumplido and kk.evidencia_documento_id == doc
        assert (await s.get(Respuesta, rid)).evaluacion["resultado"] == "parcial"
    assert (await _demanda(d.id)).estado == EstadoDemanda.cumplida


async def test_cumplir_from_another_institution_is_404(client, make_user, institucion):
    from app.models import Entidad  # noqa: PLC0415
    from app.models.base import Alcance  # noqa: PLC0415

    _, caso, _, _, _ = await _pendiente_creado(client, make_user, institucion)
    _, (k,) = await _cumplimientos(caso.id)
    doc = await _documento(caso.id)
    async with SessionLocal() as s:
        otra = Entidad(nombre="Otra inst. cumplir", nivel=Alcance.nacional, origen=Origen.manual)
        s.add(otra)
        await s.commit()
        otra_id = otra.id
    ajeno = await make_user(Rol.analista, institucion_id=otra_id)
    await client.post("/api/auth/logout")
    await login(client, ajeno.email)
    r = await client.post(f"/api/compromisos/{k.id}/cumplir", json={"documento_id": str(doc)})
    assert r.status_code == 404


async def test_fulfilment_commitment_cannot_be_edited_out_of_sync(client, make_user, institucion):
    _, caso, _, _, _ = await _pendiente_creado(client, make_user, institucion)
    acuerdos, (k,) = await _cumplimientos(caso.id)
    r = await client.patch(f"/api/compromisos/{k.id}", json={"demanda_id": None})
    assert r.status_code == 409 and r.json()["detail"] == MSJ_GESTION
    r = await client.patch(f"/api/compromisos/{k.id}", json={"texto": "Otro texto"})
    assert r.status_code == 200
    r = await client.post(f"/api/acuerdos/{acuerdos[0].id}/compromisos", json={"texto": "X"})
    assert r.status_code == 409 and r.json()["detail"] == MSJ_GESTION
    r = await client.patch(f"/api/acuerdos/{acuerdos[0].id}", json={"lugar": "La Paz"})
    assert r.status_code == 409 and r.json()["detail"] == MSJ_GESTION


async def test_pendiente_rejects_past_date_and_blank_text(client, make_user, institucion):
    await login(client, (await make_user(Rol.analista)).email)
    _, d, _, resp = await _escenario(institucion)
    pasado = (hoy_la_paz() - timedelta(days=1)).isoformat()
    r = await _post(client, resp["demanda"], "satisface", {**PENDIENTE, "fecha_limite": pasado})
    assert r.status_code == 422
    assert "La fecha para cumplir no puede ser anterior a hoy." in r.text
    r = await _post(client, resp["demanda"], "satisface", {**_pendiente(), "texto": "   "})
    assert r.status_code == 422
    assert (await _demanda(d.id)).estado == EstadoDemanda.pendiente


async def test_cumplir_without_a_document(client, make_user, institucion):
    # Álvaro 05/11/2026: confirming a commitment does not always need a document.
    _, caso, d, _, _ = await _pendiente_creado(client, make_user, institucion)
    _, (k,) = await _cumplimientos(caso.id)
    r = await client.post(f"/api/compromisos/{k.id}/cumplir", json={})
    assert r.status_code == 200
    async with SessionLocal() as s:
        kk = await s.get(Compromiso, k.id)
        assert kk.estado == EstadoCompromiso.cumplido and kk.evidencia_documento_id is None
        assert (await s.get(Demanda, d.id)).estado == EstadoDemanda.cumplida


# E12 (Álvaro, 05/11/2026): an acta commitment that answers a pliego point is that point's
# fulfilment: the point is atendida, and cumplida when the commitment is done.
def _acta(k):
    return {"tipo": "acta", "compromiso_id": str(k.id)}


async def test_acta_commitment_attends_the_point_and_closes_it_when_done(
    client, make_user, institucion
):
    await login(client, (await make_user(Rol.analista)).email)
    caso, d, k, resp = await _escenario(institucion)
    r = await _post(client, resp["demanda"], "satisface", _acta(k))
    assert r.status_code == 200, r.text
    assert r.json()["item_estado"] == "atendida"
    assert await _cumplimientos(caso.id) == ([], [])  # no duplicate fulfilment commitment
    async with SessionLocal() as s:
        assert (await s.get(Compromiso, k.id)).demanda_id == d.id
    r = await client.post(f"/api/compromisos/{k.id}/cumplir", json={})
    assert r.status_code == 200, r.text
    assert (await _demanda(d.id)).estado == EstadoDemanda.cumplida


async def test_acta_commitment_already_done_closes_the_point_at_once(
    client, make_user, institucion
):
    await login(client, (await make_user(Rol.analista)).email)
    caso, d, k, resp = await _escenario(institucion)
    async with SessionLocal() as s:
        (await s.get(Compromiso, k.id)).estado = EstadoCompromiso.cumplido
        await s.commit()
    r = await _post(client, resp["demanda"], "satisface", _acta(k))
    assert r.status_code == 200, r.text
    assert r.json()["item_estado"] == "cumplida"


async def test_acta_commitment_of_another_case_is_422(client, make_user, institucion):
    await login(client, (await make_user(Rol.analista)).email)
    _, d, _, resp = await _escenario(institucion)
    _, _, ajeno, _ = await _escenario(institucion)
    r = await _post(client, resp["demanda"], "satisface", _acta(ajeno))
    assert r.status_code == 422
    assert (await _demanda(d.id)).estado == EstadoDemanda.pendiente


async def test_reevaluating_unlinks_the_acta_commitment_and_keeps_it(
    client, make_user, institucion
):
    await login(client, (await make_user(Rol.analista)).email)
    _, d, k, resp = await _escenario(institucion)
    assert (await _post(client, resp["demanda"], "satisface", _acta(k))).status_code == 200
    r = await _post(client, resp["demanda"], "no_satisface")
    assert r.status_code == 200, r.text
    async with SessionLocal() as s:
        kk = await s.get(Compromiso, k.id)
        assert kk is not None and kk.demanda_id is None  # the acta's commitment is never deleted
    assert (await _demanda(d.id)).estado != EstadoDemanda.atendida
