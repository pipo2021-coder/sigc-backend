"""B1-06, B1-23, B1-20: why a proposal waits, as data the inbox can show."""

import uuid

import pytest
from sqlalchemy import delete, select

from app.core.dates import ahora
from app.core.db import SessionLocal
from app.models import (
    AprobacionAutomatica,
    Auditoria,
    Demanda,
    Escalamiento,
    Etiqueta,
    MuestraRevision,
    Propuesta,
    Respuesta,
)
from app.models.base import Origen, Rol
from app.models.escalamiento import MotivoEscalamiento
from app.models.propuesta import EstadoPropuesta
from app.services import aprobacion_automatica as aa
from app.services import propuestas, reversion
from app.services.etiquetas import etiquetar_analista
from tests.conftest import login
from tests.test_aprobacion_automatica import _caso, _NoMuestra, _riesgo


@pytest.fixture(autouse=True)
async def limpio():
    yield
    async with SessionLocal() as s:  # no waiting CÓDICE row or switch leaks into other suites
        await s.execute(
            delete(Propuesta).where(Propuesta.contenido["prueba_espera"].astext == "true")
        )
        await s.execute(delete(AprobacionAutomatica))
        await s.commit()


def _p(objeto_tipo="riesgo_caso", estado=EstadoPropuesta.requiere_revision, confianza=0.9, **c):
    return Propuesta(
        agente=f"t{uuid.uuid4().hex[:8]}", objeto_tipo=objeto_tipo, objeto_id=uuid.uuid4(),
        estado=estado, historica=False, confianza=confianza,
        contenido={"prueba_espera": True, **c},
    )  # fmt: skip


def _codice(**c):
    return _p("caso_codice", **{"fuente": "codice2", "nur": f"N{uuid.uuid4().hex[:6]}", **c})


ESCANEO = {"documento_ids": [], "version": "v"}
DETECCION = {"organizacion": f"Org {uuid.uuid4().hex}", "titulo": "Pliego"}

CASOS = [
    (_p(revision=["fallo_aplicar"], fallo_aplicar_motivo="El caso está cerrado."),
     ("fallo_aplicar", True, "El caso está cerrado.")),
    (_p(revision=["fallo_aplicar"], fallo_aplicar_motivo="IntegrityError"),
     ("fallo_aplicar", True, None)),
    (_p(fuera_competencia=True), ("fuera_competencia", True, None)),
    (_p(anterior=True), ("anterior", True, None)),
    (_p(revision=["salida_invalida"]), ("salida_invalida", True, None)),
    (_codice(falta_documento=True, nur="N7", escaneo=ESCANEO, deteccion=DETECCION),
     ("falta_documento", False, "N7")),
    (_codice(deteccion=DETECCION), ("sin_escaneo", False, None)),
    (_p("pliego_caso", revision=["escaneo_error"]), ("sin_escaneo", True, None)),
    (_p("caso_codice", fuente="manual", revision=["escaneo_error"],
        escaneo={**ESCANEO, "error": "ExtraccionFallida"}),
     ("sin_deteccion", False, None)),
    (_codice(escaneo=ESCANEO), ("sin_deteccion", False, None)),
    # a duplicate first, even when illegible (ruling 11/11, same order as motivo_espera)
    (_codice(escaneo=ESCANEO, deteccion=DETECCION,
             revision=["hdr_con_caso", "manuscrito_ilegible"]),
     ("posible_duplicado", True, None)),
    (_p("pliego_caso", revision=["manuscrito_ilegible"]), ("manuscrito_ilegible", True, None)),
    (_p(confianza=0.4), ("confianza_baja", True, None)),
    # B1-06: a manual upload of a response opens no case; a plain approve always answers 422
    (_p("caso_codice", fuente="manual", escaneo=ESCANEO,
        deteccion={**DETECCION, "tipo": "respuesta"}, revision=["respuesta_sin_caso"]),
     ("sin_caso", False, None)),
]  # fmt: skip


@pytest.mark.parametrize(("p", "esperado"), CASOS)
async def test_each_reason_is_a_code(p, esperado):
    async with SessionLocal() as s:
        codigo, aprobar, detalle = esperado
        assert await aa.por_que_espera(s, p) == {
            "codigo": codigo, "aprobar": aprobar, "detalle": detalle,
        }  # fmt: skip


async def test_a_stored_duplicate_mark_skips_the_lookup(monkeypatch):
    async def no_llamar(session, p):
        raise AssertionError("looked up the organization's other case")

    monkeypatch.setattr(aa, "_otro_de_la_organizacion", no_llamar)
    p = _codice(escaneo=ESCANEO, deteccion=DETECCION, revision=["posible_duplicado"])
    async with SessionLocal() as s:  # B1-06: intentar already wrote the mark; inbox cost
        assert (await aa.por_que_espera(s, p))["codigo"] == "posible_duplicado"


async def test_switched_off_type_says_so():
    p = _p(confianza=0.4)
    async with SessionLocal() as s:
        await aa.apagar(s, p.agente, p.objeto_tipo, aa.MOTIVO_APAGADO)
        assert (await aa.por_que_espera(s, p))["codigo"] == "apagado"
        await s.rollback()


@pytest.mark.parametrize(
    "p",
    [
        _p(),  # nothing to say: it only waits its turn
        _p(estado=EstadoPropuesta.aprobada, confianza=0.3),  # applied: it does not wait
        _p(estado=EstadoPropuesta.rechazada, revision=["fallo_aplicar"]),
    ],
)
async def test_no_reason(p):
    async with SessionLocal() as s:
        assert await aa.por_que_espera(s, p) is None


REHUSA = (
    "Falta el documento escaneado;",
    "Aún no se leyó el escaneo",
    "La propuesta no tiene detección; rechácela.",
)


@pytest.mark.parametrize(
    "contenido",
    [
        {"falta_documento": True, "escaneo": ESCANEO, "deteccion": DETECCION},
        {"deteccion": DETECCION},
        {"escaneo": ESCANEO},
        {"fuente": "manual", "revision": ["escaneo_error"], "escaneo": ESCANEO},
        {"escaneo": ESCANEO, "deteccion": DETECCION, "municipio_ine": "X"},
        {"fuente": "manual", "escaneo": ESCANEO, "deteccion": DETECCION, "municipio_ine": "X"},
    ],
)
async def test_aprobar_false_exactly_where_approval_is_refused(contenido, make_user, monkeypatch):
    async def si(session, p, usuario, **_):
        return True

    monkeypatch.setattr(propuestas, "de_la_institucion", si)
    u = await make_user(Rol.analista)
    p = _codice(**contenido)
    async with SessionLocal() as s:
        s.add(p)
        await s.commit()
        aprobar = (await aa.por_que_espera(s, p) or {"aprobar": True})["aprobar"]  # None: free
    async with SessionLocal() as s:
        try:
            await propuestas.revisar(s, p.id, u, EstadoPropuesta.aprobada)
            rehusada = False
        except propuestas.RevisionError as e:
            rehusada = e.status_code == 409 and e.detail.startswith(REHUSA)
        except Exception:  # noqa: BLE001 (fails further on: not one of the up-front refusals)
            rehusada = False
        await s.rollback()
    assert aprobar is not rehusada


async def test_list_and_detail_carry_espera(client, make_user, institucion):
    analista = await make_user(Rol.analista)
    async with SessionLocal() as s:
        caso = await _caso(s, institucion)
        p = await _riesgo(s, caso, confianza=0.4, estado=EstadoPropuesta.requiere_revision)
        await s.commit()
    await login(client, analista.email)
    esperado = {"codigo": "confianza_baja", "aprobar": True, "detalle": None}
    lista = (
        await client.get("/api/propuestas", params={"caso_id": str(caso.id), "por_revisar": True})
    ).json()
    assert [i["espera"] for i in lista["items"] if i["id"] == str(p.id)] == [esperado]
    assert (await client.get(f"/api/propuestas/{p.id}")).json()["espera"] == esperado


# --- B1-23: a real apply failure ---------------------------------------------------------------


async def test_a_carga_error_message_is_the_detail():
    p = _p("pliego_caso", estado=EstadoPropuesta.pendiente, puntos=[{"texto": "Agua"}])
    async with SessionLocal() as s:
        s.add(p)
        await s.flush()
        assert await aa.intentar(s, p, _NoMuestra()) is False  # its case does not exist
        assert await aa.por_que_espera(s, p) == {
            "codigo": "fallo_aplicar", "aprobar": True,
            "detalle": "El caso ya no existe; rechace la propuesta.",
        }  # fmt: skip
        await s.rollback()


# --- B1-20 ---------------------------------------------------------------------------------------


async def _ya_evaluada(institucion, analista):
    """An evaluation proposal whose reply a person already evaluated: nothing left to apply."""
    async with SessionLocal() as s:
        caso = await _caso(s, institucion)
        d = Demanda(caso_id=caso.id, numero=1, texto="Agua", origen=Origen.manual)
        s.add(d)
        await s.flush()
        r = Respuesta(
            demanda_id=d.id,
            origen=Origen.manual,
            evaluacion={"resultado": "satisface", "usuario_id": str(analista.id)},
        )
        s.add(r)
        await s.flush()
        p = Propuesta(
            agente="evaluador", objeto_tipo="evaluacion_respuesta", objeto_id=r.id,
            contenido={"caso_id": str(caso.id), "resultado": "no_satisface", "puntos": []},
        )  # fmt: skip
        s.add(p)
        await s.commit()
        return caso, r, p


async def _cerrar(p):
    async with SessionLocal() as s:
        p = await s.get(Propuesta, p.id)
        assert await aa.intentar(s, p, _NoMuestra()) is False
        await s.commit()


async def test_evaluation_with_nothing_to_apply_is_closed(client, make_user, institucion):
    analista = await make_user(Rol.analista)
    _, _, p = await _ya_evaluada(institucion, analista)
    await _cerrar(p)
    async with SessionLocal() as s:
        p = await s.get(Propuesta, p.id)
        sistema = await aa.id_sistema(s)
        cambio = await s.scalar(
            select(Auditoria).where(
                Auditoria.objeto_tipo == "propuesta",
                Auditoria.objeto_id == str(p.id),
                Auditoria.despues["estado"].astext == "rechazada",
            )
        )
        etiqueta = await s.scalar(select(Etiqueta).where(Etiqueta.propuesta_id == p.id))
    assert p.estado == EstadoPropuesta.rechazada and not p.aprobada_por_sistema
    assert p.motivo == "Nada que aplicar: una persona ya evaluó o no quedan puntos abiertos."
    assert p.revisor_id == sistema and p.revisado_at is not None
    assert cambio is not None and cambio.usuario_id == sistema
    assert etiqueta is None
    await login(client, analista.email)
    lista = (
        await client.get(
            "/api/propuestas",
            params={"tipo": "evaluacion_respuesta", "por_revisar": True, "limit": 200},
        )
    ).json()
    assert str(p.id) not in [i["id"] for i in lista["items"]]


async def test_closing_it_closes_the_escalation_and_drops_the_open_sample(make_user, institucion):
    """As a person's rejection did: the agent's «incompleta» escalation closes, and a sample row
    left by an earlier failed try no longer counts against the type."""
    analista = await make_user(Rol.analista)
    caso, r, p = await _ya_evaluada(institucion, analista)
    async with SessionLocal() as s:
        esc = Escalamiento(
            caso_id=caso.id, objeto_tipo="respuesta", objeto_id=r.id,
            motivo=MotivoEscalamiento.respuesta_incompleta, iniciado_at=ahora(),
        )  # fmt: skip
        s.add_all([esc, MuestraRevision(propuesta_id=p.id)])
        await s.commit()
    async with SessionLocal() as s:
        res = await aa.aplicar_pendientes(s)
    assert res["cerradas"] >= 1
    async with SessionLocal() as s:
        assert (await s.get(Escalamiento, esc.id)).resuelto_at is not None
        assert await s.get(MuestraRevision, p.id) is None
        assert (await s.get(Propuesta, p.id)).estado == EstadoPropuesta.rechazada


async def test_system_closures_get_no_label(make_user, institucion):
    analista = await make_user(Rol.analista)
    _, _, cerrada = await _ya_evaluada(institucion, analista)
    await _cerrar(cerrada)
    async with SessionLocal() as s:
        cerrada = await s.get(Propuesta, cerrada.id)
        anulada, rechazada = (_p(estado=EstadoPropuesta.rechazada) for _ in range(2))
        for x, motivo in ((anulada, reversion.ANULADO), (rechazada, "No corresponde.")):
            x.motivo, x.revisor_id = motivo, analista.id
        s.add_all([anulada, rechazada])
        await s.flush()
        assert await etiquetar_analista(s, cerrada) is None
        assert await etiquetar_analista(s, anulada) is None
        assert (await etiquetar_analista(s, rechazada)).correcta is False  # a person's verdict
        await s.rollback()
