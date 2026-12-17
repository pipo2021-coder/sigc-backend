import uuid
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import select, text
from sqlalchemy.exc import DBAPIError

from app.core.config import settings
from app.core.dates import hoy_la_paz
from app.core.db import SessionLocal
from app.integrations.codice import FUENTE_V2, verificar_sql
from app.integrations.codice.respuestas import SQL_INTERNOS
from app.models import (
    Acuerdo,
    Auditoria,
    Caso,
    CasoHdr,
    Compromiso,
    Demanda,
    Escalamiento,
    Respuesta,
)
from app.models.alerta import TipoAlerta
from app.models.base import Rol
from app.models.demanda import EstadoCompromiso, EstadoDemanda
from app.models.escalamiento import MotivoEscalamiento
from app.services import respuestas as svc
from app.services.notificaciones import enviar_pendientes
from tests.conftest import SmtpFalso, login
from tests.test_asignacion import _alertas, _caso, _cuerpo, _unidad

FUENTE = "codice_test"


def _of():
    return uuid.uuid4().int % 2_000_000_000


def _doc(doc_id, nur, oficina, fecha, tipo=1, codigo=None):
    return {
        "id": doc_id, "nur": nur, "codigo": codigo or f"CITE-{doc_id}", "id_tipo": tipo,
        "referencia": "x", "id_oficina": oficina, "fecha_creacion": fecha,
    }  # fmt: skip


class FakeCodice:
    """CÓDICE falso: devuelve los documentos de los NUR pedidos; `fallar_en` = n.º de llamada."""

    def __init__(self, docs, fallar_en=None):
        self.docs, self.fallar_en, self.llamadas = docs, fallar_en, 0

    def __call__(self, fuente):
        return self

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def cursor(self):
        return self

    def execute(self, sql, args):
        self.llamadas += 1
        if self.llamadas == self.fallar_en:
            raise RuntimeError("CÓDICE caído")
        if "FROM documentos" not in sql:  # route and office siglas: none here
            self._filas = []
            return
        nurs = set(args[:-1])
        self._filas = [d for d in self.docs if d["nur"] in nurs and d["id_tipo"] != args[-1]]

    def fetchall(self):
        return self._filas


async def _escenario(institucion, asignado_hace=timedelta(days=3)):
    """Caso con demanda y compromiso asignados a `unidad` (hija de `vice`); HDR asociada."""
    vice = await _unidad(institucion.id)
    unidad = await _unidad(vice.id, codice_fuente=FUENTE, codice_oficina_id=_of())
    hija = await _unidad(unidad.id, codice_fuente=FUENTE, codice_oficina_id=_of())
    hermana = await _unidad(vice.id, codice_fuente=FUENTE, codice_oficina_id=_of())
    caso, demanda, compromiso = await _caso(institucion, estado="derivado")
    nur = f"NUR-{uuid.uuid4().hex[:8]}"
    async with SessionLocal() as s:
        for cls, i in ((Demanda, demanda.id), (Compromiso, compromiso.id)):
            o = await s.get(cls, i)
            o.entidad_responsable_id = unidad.id
            o.asignado_at = datetime.now(UTC) - asignado_hace
        s.add(CasoHdr(caso_id=caso.id, fuente=FUENTE, nur=nur, origen="manual"))
        await s.commit()
    return caso, demanda, compromiso, unidad, hija, hermana, nur


def _ahora():
    return (
        (datetime.now(UTC) - timedelta(hours=1))
        .astimezone(svc.LA_PAZ)
        .strftime("%Y-%m-%d %H:%M:%S")
    )


async def _registrar(docs):
    async with SessionLocal() as s:
        r = await svc.registrar_respuestas(s, FUENTE, docs)
        await s.commit()
        return r


async def _resps(caso_id):
    async with SessionLocal() as s:
        d = Respuesta.demanda_id.in_(select(Demanda.id).where(Demanda.caso_id == caso_id))
        c = Respuesta.compromiso_id.in_(
            select(Compromiso.id).join(Acuerdo).where(Acuerdo.caso_id == caso_id)
        )
        return list(await s.scalars(select(Respuesta).where(d | c)))


async def _estado(caso_id):
    async with SessionLocal() as s:
        return (await s.get(Caso, caso_id)).estado


async def test_unit_report_creates_responses_and_case_responded(institucion, make_user):
    analista = await make_user(Rol.analista)
    caso, demanda, compromiso, unidad, _, _, nur = await _escenario(institucion)
    r = await _registrar([_doc(1, nur, unidad.codice_oficina_id, _ahora())])
    assert r == {"documentos": 1, "respuestas": 2, "casos_respondidos": 1}
    rs = await _resps(caso.id)
    assert {x.entidad_id for x in rs} == {unidad.id} and {x.cite for x in rs} == {"CITE-1"}
    assert {x.codice_fuente for x in rs} == {FUENTE}
    assert await _estado(caso.id) == "respondido"
    (alerta,) = await _alertas(demanda.id, TipoAlerta.respondido)
    assert str(analista.id) in [d["usuario_id"] for d in alerta.destinatarios]
    assert alerta.destinatarios[0]["cite"] == "CITE-1"
    assert len(await _alertas(compromiso.id, TipoAlerta.respondido)) == 1
    async with SessionLocal() as s:
        acc = {
            a.accion
            for a in await s.scalars(select(Auditoria).where(Auditoria.objeto_id == str(caso.id)))
        }
    assert "actualizar" in acc


async def test_child_office_answers_for_the_unit(institucion):
    caso, *_, unidad, hija, _, nur = await _escenario(institucion)
    await _registrar([_doc(2, nur, hija.codice_oficina_id, _ahora())])
    assert {r.entidad_id for r in await _resps(caso.id)} == {unidad.id}


@pytest.mark.parametrize("caso_doc", ["hermana", "antes", "externo"])
async def test_no_response(institucion, caso_doc):
    caso, _, _, unidad, _, hermana, nur = await _escenario(institucion)
    if caso_doc == "hermana":
        doc = _doc(3, nur, hermana.codice_oficina_id, _ahora())
    elif caso_doc == "antes":
        viejo = (datetime.now(UTC) - timedelta(days=5)).strftime("%Y-%m-%d %H:%M:%S")
        doc = _doc(3, nur, unidad.codice_oficina_id, viejo)
    else:
        doc = _doc(3, nur, unidad.codice_oficina_id, _ahora(), tipo=6)
    await _registrar([doc])
    assert await _resps(caso.id) == []
    assert await _estado(caso.id) == "derivado"


async def test_same_document_twice_one_response_per_item(institucion):
    caso, *_, unidad, _, _, nur = await _escenario(institucion)
    doc = _doc(4, nur, unidad.codice_oficina_id, _ahora())
    await _registrar([doc])
    assert (await _registrar([doc]))["respuestas"] == 0
    assert len(await _resps(caso.id)) == 2


async def test_legacy_item_without_asignado_at_is_skipped(institucion):
    caso, demanda, _, unidad, _, _, nur = await _escenario(institucion)
    async with SessionLocal() as s:
        (await s.get(Demanda, demanda.id)).asignado_at = None
        await s.commit()
    await _registrar([_doc(5, nur, unidad.codice_oficina_id, _ahora())])
    assert [r.compromiso_id is not None for r in await _resps(caso.id)] == [True]
    assert await _estado(caso.id) == "en_atencion"


async def test_late_associated_hdr_picks_up_week_old_report(institucion):
    caso, *_, unidad, _, _, nur = await _escenario(institucion, asignado_hace=timedelta(days=10))
    hace_7 = (
        (datetime.now(UTC) - timedelta(days=7)).astimezone(svc.LA_PAZ).strftime("%Y-%m-%d %H:%M:%S")
    )
    async with SessionLocal() as s:
        r = await svc.sincronizar(s, FakeCodice([_doc(6, nur, unidad.codice_oficina_id, hace_7)]))
    assert r["respuestas"] == 2 and r["errores"] == {}
    assert r["casos_respondidos"] == 1, r
    assert await _estado(caso.id) == "respondido"


async def test_codice_failure_keeps_first_batch_and_next_run_completes(institucion, monkeypatch):
    monkeypatch.setattr(svc, "LOTE_HDR", 1)
    a = await _escenario(institucion)
    b = await _escenario(institucion)
    docs = [
        _doc(7, a[6], a[3].codice_oficina_id, _ahora()),
        _doc(8, b[6], b[3].codice_oficina_id, _ahora()),
    ]
    fake = FakeCodice(docs)
    # Other tests' leftovers may add batches: fail on the batch that reads the 2nd NUR.
    orden = {}
    original = fake.execute

    def execute(sql, args):
        orden.setdefault(args[0], len(orden))
        if args[0] == b[6] and fake.fallar_en is None:
            fake.fallar_en = fake.llamadas + 1
        original(sql, args)

    fake.execute = execute
    async with SessionLocal() as s:
        r = await svc.sincronizar(s, fake)
    assert FUENTE in r["errores"]
    ya = len(await _resps(a[0].id)) + len(await _resps(b[0].id))
    assert ya in (0, 2, 4)  # whole batches only, never half a batch
    fake.fallar_en = -1
    async with SessionLocal() as s:
        await svc.sincronizar(s, fake)
    assert len(await _resps(a[0].id)) == 2 and len(await _resps(b[0].id)) == 2


async def test_respondido_mail_has_subject_unit_and_cite(institucion, make_user, monkeypatch):
    monkeypatch.setattr(settings, "smtp_host", "smtp.sigc.test")
    SmtpFalso.enviados = []
    analista = await make_user(Rol.analista)
    caso, *_, unidad, _, _, nur = await _escenario(institucion)
    await _registrar([_doc(9, nur, unidad.codice_oficina_id, _ahora(), codigo="MMAYA-INF-77")])
    async with SessionLocal() as s:
        await enviar_pendientes(s, smtp=SmtpFalso)
    msgs = [m for m in SmtpFalso.enviados if m["To"] == analista.email]
    asuntos = {m["Subject"] for m in msgs}
    assert f"[SIGC] Respondieron una demanda: {caso.codigo}" in asuntos
    assert f"[SIGC] Respondieron un compromiso: {caso.codigo}" in asuntos
    cuerpo = msgs[0].get_content()
    assert unidad.nombre in cuerpo and "MMAYA-INF-77" in cuerpo


def test_sql_internos_passes_the_guard():
    verificar_sql(SQL_INTERNOS)
    assert SQL_INTERNOS.count("%s") == 201


async def _set(caso_id, estado):
    async with SessionLocal() as s:
        (await s.get(Caso, caso_id)).estado = estado
        await s.commit()


async def _recalcular(caso_id):
    async with SessionLocal() as s:
        r = await svc.recalcular_estado(s, caso_id)
        await s.commit()
        return r


async def test_audit_row_lists_new_responses(institucion):
    caso, demanda, compromiso, unidad, _, _, nur = await _escenario(institucion)
    await _registrar([_doc(21, nur, unidad.codice_oficina_id, _ahora(), codigo="CITE-A")])
    async with SessionLocal() as s:
        filas = [
            a.despues
            for a in await s.scalars(
                select(Auditoria).where(
                    Auditoria.accion == "sincronizar", Auditoria.objeto_tipo == "respuesta"
                )
            )
            if any(n["codice_documento_id"] == 21 for n in a.despues.get("nuevas", []))
        ]
    (nuevas,) = [f["nuevas"] for f in filas]
    assert {(n["tipo"], n["item_id"]) for n in nuevas} == {
        ("demanda", str(demanda.id)),
        ("compromiso", str(compromiso.id)),
    }
    assert {n["cite"] for n in nuevas} == {"CITE-A"} and all(n["respuesta_id"] for n in nuevas)


async def test_no_alert_without_active_analyst(institucion):
    caso, demanda, *_, unidad, _, _, nur = await _escenario(institucion)
    await _registrar([_doc(22, nur, unidad.codice_oficina_id, _ahora())])
    assert await _alertas(demanda.id, TipoAlerta.respondido) == []


async def test_recalcular_no_assigned_items_keeps_state(institucion):
    caso, demanda, compromiso, *_ = await _escenario(institucion)
    async with SessionLocal() as s:
        for cls, i in ((Demanda, demanda.id), (Compromiso, compromiso.id)):
            (await s.get(cls, i)).entidad_responsable_id = None
        await s.commit()
    assert await _recalcular(caso.id) is None
    assert await _estado(caso.id) == "derivado"


async def test_recalcular_all_items_closed_goes_to_vigilancia(institucion):
    caso, demanda, compromiso, *_ = await _escenario(institucion)
    await _set(caso.id, "respondido")
    async with SessionLocal() as s:
        (await s.get(Demanda, demanda.id)).estado = EstadoDemanda.cumplida
        (await s.get(Compromiso, compromiso.id)).estado = EstadoCompromiso.cumplido
        await s.commit()
    assert await _recalcular(caso.id) == "vigilancia"
    assert await _estado(caso.id) == "vigilancia"


async def test_recibido_con_todo_cerrado_no_falla(institucion):
    caso, demanda, compromiso, *_ = await _escenario(institucion)
    await _set(caso.id, "recibido")
    async with SessionLocal() as s:
        (await s.get(Demanda, demanda.id)).estado = EstadoDemanda.cumplida
        (await s.get(Compromiso, compromiso.id)).estado = EstadoCompromiso.cumplido
        await s.commit()
    assert await _recalcular(caso.id) is None
    assert await _estado(caso.id) == "recibido"


async def test_recalcular_other_states_untouched(institucion):
    caso, *_, unidad, _, _, nur = await _escenario(institucion)
    await _registrar([_doc(23, nur, unidad.codice_oficina_id, _ahora())])
    await _set(caso.id, "escalado")
    async with SessionLocal() as s:  # escalated while an escalation is still open
        s.add(
            Escalamiento(
                caso_id=caso.id,
                objeto_tipo="demanda",
                objeto_id=caso.id,
                motivo=MotivoEscalamiento.plazo_vencido,
                iniciado_at=datetime.now(UTC),
            )
        )
        await s.commit()
    assert await _recalcular(caso.id) is None
    assert await _estado(caso.id) == "escalado"


async def test_respuesta_parcial_pasa_a_en_atencion(institucion):
    caso, _, compromiso, unidad, _, _, nur = await _escenario(institucion)
    await _registrar([_doc(25, nur, unidad.codice_oficina_id, _ahora())])
    async with SessionLocal() as s:
        for r in await _resps(caso.id):
            if r.compromiso_id == compromiso.id:
                (await s.get(Respuesta, r.id)).evaluacion = {"resultado": "no_satisface"}
        await s.commit()
    assert await _recalcular(caso.id) == "en_atencion"
    assert await _estado(caso.id) == "en_atencion"


async def test_answered_points_count_when_only_fulfilment_is_open(institucion, make_user):
    """Álvaro (01/11, Tihuanacu): every point answered satisfactorily, fulfilment commitments
    pending -> the case is in attention, not "derivado" (nothing answered)."""
    caso, demanda, compromiso, unidad, _, _, nur = await _escenario(institucion)
    await _registrar([_doc(26, nur, unidad.codice_oficina_id, _ahora())])
    assert await _estado(caso.id) == "respondido"
    user = await make_user()
    async with SessionLocal() as s:
        (await s.get(Compromiso, compromiso.id)).estado = EstadoCompromiso.cumplido
        await s.commit()
        rid = next(r.id for r in await _resps(caso.id) if r.demanda_id == demanda.id)
        cump = {"tipo": "pendiente", "texto": "Obra en marcha",
                "fecha_limite": hoy_la_paz() + timedelta(days=30)}  # fmt: skip
        await svc.evaluar(s, user, rid, "satisface", cump)
        await s.commit()
        assert (await s.get(Demanda, demanda.id)).estado == EstadoDemanda.atendida
    assert await _estado(caso.id) == "en_atencion"
    assert await _recalcular(caso.id) in (None, "en_atencion")
    assert await _estado(caso.id) == "en_atencion"


async def test_recalcular_unsatisfying_evaluation_goes_back_to_derivado(institucion):
    caso, *_, unidad, _, _, nur = await _escenario(institucion)
    await _registrar([_doc(24, nur, unidad.codice_oficina_id, _ahora())])
    assert await _estado(caso.id) == "respondido"
    async with SessionLocal() as s:
        for r in await _resps(caso.id):
            (await s.get(Respuesta, r.id)).evaluacion = {"resultado": "no_satisface"}
        await s.commit()
    assert await _recalcular(caso.id) == "derivado"
    assert await _estado(caso.id) == "derivado"


async def test_reassignment_discards_previous_units_reply(institucion):
    caso, demanda, compromiso, unidad, _, hermana, nur = await _escenario(institucion)
    await _registrar([_doc(25, nur, unidad.codice_oficina_id, _ahora())])
    assert await _estado(caso.id) == "respondido"
    async with SessionLocal() as s:
        for cls, i in ((Demanda, demanda.id), (Compromiso, compromiso.id)):
            o = await s.get(cls, i)
            o.entidad_responsable_id = hermana.id
            o.asignado_at = datetime.now(UTC)
        await s.commit()
    assert await _recalcular(caso.id) == "derivado"


async def test_deadline_only_change_keeps_asignado_at_and_the_answer(
    client, make_user, institucion
):
    await login(client, (await make_user(Rol.analista)).email)
    caso, demanda, _, unidad, _, _, nur = await _escenario(institucion)
    await _registrar([_doc(30, nur, unidad.codice_oficina_id, _ahora())])
    async with SessionLocal() as s:
        antes = (await s.get(Demanda, demanda.id)).asignado_at
    plazo = hoy_la_paz() + timedelta(days=9)
    r = await client.post("/api/asignaciones", json=_cuerpo(demanda.id, unidad.id, plazo))
    assert r.status_code == 200, r.text
    async with SessionLocal() as s:
        assert (await s.get(Demanda, demanda.id)).asignado_at == antes
    assert await _estado(caso.id) == "respondido"


async def test_reassigning_the_only_answered_item_derives_the_case_and_drops_its_alert(
    client, make_user, institucion
):
    await login(client, (await make_user(Rol.analista)).email)
    caso, demanda, compromiso, unidad, _, hermana, nur = await _escenario(institucion)
    async with SessionLocal() as s:
        (await s.get(Compromiso, compromiso.id)).entidad_responsable_id = None
        await s.commit()
    await _registrar([_doc(31, nur, unidad.codice_oficina_id, _ahora())])
    assert await _estado(caso.id) == "respondido"
    assert await _alertas(demanda.id, TipoAlerta.respondido)
    r = await client.post("/api/asignaciones", json=_cuerpo(demanda.id, hermana.id))
    assert r.status_code == 200, r.text
    assert await _estado(caso.id) == "derivado"
    assert await _alertas(demanda.id, TipoAlerta.respondido) == []


async def test_returning_the_last_unanswered_item_makes_the_case_responded(
    client, make_user, institucion
):
    await make_user(Rol.analista)
    caso, _, compromiso, unidad, _, _, nur = await _escenario(institucion)
    await _registrar([_doc(32, nur, unidad.codice_oficina_id, _ahora())])
    async with SessionLocal() as s:
        for x in await _resps(caso.id):
            if x.compromiso_id:
                (await s.get(Respuesta, x.id)).evaluacion = {"resultado": "no_satisface"}
        await s.commit()
    assert await _recalcular(caso.id) == "en_atencion"
    await login(client, (await make_user(Rol.entidad, entidad_id=unidad.id)).email)
    r = await client.post(
        "/api/asignaciones/devolver",
        json={
            "objeto_tipo": "compromiso",
            "objeto_id": str(compromiso.id),
            "motivo": "no_es_competencia",
        },
    )
    assert r.status_code == 204, r.text
    assert await _estado(caso.id) == "respondido"
    assert await _alertas(compromiso.id, TipoAlerta.respondido) == []


async def test_removing_an_hdr_drops_its_unevaluated_responses(client, make_user, institucion):
    await login(client, (await make_user(Rol.analista)).email)
    caso, *_, unidad, _, _, nur = await _escenario(institucion)
    await _registrar([_doc(33, nur, unidad.codice_oficina_id, _ahora())])
    rs = await _resps(caso.id)
    assert {x.codice_nur for x in rs} == {nur}
    evaluada = next(x for x in rs if x.demanda_id)
    quitada = next(x for x in rs if x.compromiso_id)
    async with SessionLocal() as s:
        (await s.get(Respuesta, evaluada.id)).evaluacion = {"resultado": "satisface"}
        hdr_id = await s.scalar(select(CasoHdr.id).where(CasoHdr.caso_id == caso.id))
        await s.commit()
    r = await client.delete(f"/api/casos/{caso.id}/hdr/{hdr_id}")
    assert r.status_code == 204, r.text
    assert [x.id for x in await _resps(caso.id)] == [evaluada.id]
    assert await _estado(caso.id) == "en_atencion"
    async with SessionLocal() as s:
        assert await s.scalar(
            select(Auditoria.id).where(
                Auditoria.accion == "eliminar", Auditoria.objeto_id == str(quitada.id)
            )
        )


async def test_recalcular_locks_the_case_row(institucion):
    caso, *_ = await _escenario(institucion)
    async with SessionLocal() as a, SessionLocal() as b:
        await svc.recalcular_estado(a, caso.id)
        with pytest.raises(DBAPIError):  # lock not available
            await b.execute(
                text("SELECT 1 FROM caso WHERE id = :i FOR NO KEY UPDATE NOWAIT"), {"i": caso.id}
            )
        await a.rollback()


async def _unidad_v2(padre_id, oficina):
    return await _unidad(padre_id, codice_v2_oficina_id=oficina)


async def test_v2_unit_with_only_a_v2_id_answers_like_a_v1_unit(institucion):
    vice = await _unidad(institucion.id)
    unidad = await _unidad_v2(vice.id, _of())
    hija = await _unidad_v2(unidad.id, _of())
    caso, demanda, compromiso = await _caso(institucion, estado="derivado")
    nur = f"NUR-{uuid.uuid4().hex[:8]}"
    async with SessionLocal() as s:
        for cls, i in ((Demanda, demanda.id), (Compromiso, compromiso.id)):
            o = await s.get(cls, i)
            o.entidad_responsable_id = unidad.id
            o.asignado_at = datetime.now(UTC) - timedelta(days=3)
        s.add(CasoHdr(caso_id=caso.id, fuente=FUENTE_V2, nur=nur, origen="manual"))
        await s.commit()
    async with SessionLocal() as s:
        await svc.registrar_respuestas(
            s, FUENTE_V2, [_doc(5, nur, hija.codice_v2_oficina_id, _ahora())]
        )
        await s.commit()
    assert {r.entidad_id for r in await _resps(caso.id)} == {unidad.id}


async def test_mixed_case_resolves_units_per_source(institucion):
    """Same office number in both sources: each document goes to the unit of its own source."""
    vice = await _unidad(institucion.id)
    u1 = await _unidad(vice.id, codice_fuente=FUENTE, codice_oficina_id=7)
    u2 = await _unidad(vice.id, codice_v2_oficina_id=7)
    caso, demanda, compromiso = await _caso(institucion, estado="derivado")
    n1, n2 = (f"NUR-{uuid.uuid4().hex[:8]}" for _ in range(2))
    async with SessionLocal() as s:
        for cls, i, u in ((Demanda, demanda.id, u1), (Compromiso, compromiso.id, u2)):
            o = await s.get(cls, i)
            o.entidad_responsable_id = u.id
            o.asignado_at = datetime.now(UTC) - timedelta(days=3)
        s.add(CasoHdr(caso_id=caso.id, fuente=FUENTE, nur=n1, origen="manual"))
        s.add(CasoHdr(caso_id=caso.id, fuente=FUENTE_V2, nur=n2, origen="manual"))
        await s.commit()
    async with SessionLocal() as s:
        await svc.registrar_respuestas(s, FUENTE, [_doc(10, n1, 7, _ahora())])
        await svc.registrar_respuestas(s, FUENTE_V2, [_doc(11, n2, 7, _ahora())])
        await s.commit()
    por_cite = {r.cite: r for r in await _resps(caso.id)}
    assert por_cite["CITE-10"].entidad_id == u1.id and por_cite["CITE-10"].demanda_id == demanda.id
    assert por_cite["CITE-11"].entidad_id == u2.id
    assert por_cite["CITE-11"].compromiso_id == compromiso.id
