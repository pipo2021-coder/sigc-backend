"""Review block 3, press findings B3-45..B3-54 (docs/revision/2026-11-bloque-3-seguimiento.md)."""
# ruff: noqa: F811  (fixtures imported from the other press test modules)

import logging
import uuid
from datetime import timedelta

import httpx
import pytest
from sqlalchemy import func, select, update

from app.core.config import settings
from app.core.dates import ahora
from app.core.db import SessionLocal
from app.integrations.medios import ingestar as ingesta
from app.integrations.medios import lector
from app.models import Alerta, Caso, Escalamiento, Evento, Propuesta
from app.models.alerta import TipoAlerta
from app.models.base import Calidad, Rol
from app.models.medios import EstadoNoticia, FuenteMedio, Noticia
from app.models.propuesta import EstadoPropuesta
from app.services import aprobacion_automatica, bloqueos, gasto_ia, medios, reversion, salud
from tests import test_medios_aprobacion as ap
from tests.conftest import login
from tests.test_medios_detector import (  # noqa: F401  (fixtures)
    CARACOLLO,
    CARANAVI,
    PUBLICADA,
    Embedder,
    _caso,
    _detectar,
    _fuente,
    _leer,
    _noticia,
    _otra,
    _propuestas,
    _salida,
    duena,
    llm_falso,
    notas_frescas,
)
from tests.test_medios_lector import AHORA, ARTICULO, sin_pausa, sitemap
from tests.test_medios_prensa import cola  # noqa: F401  (fixture)


async def _deshacer(p, analista, motivo="No era un bloqueo"):
    async with SessionLocal() as s:
        await reversion.revertir(s, await s.get(Propuesta, p.id), analista, motivo)
        await s.commit()


async def _eventos_de(institucion) -> list[Evento]:
    async with SessionLocal() as s:
        return list(
            await s.scalars(
                select(Evento)
                .where(Evento.institucion_id == institucion.id)
                .order_by(Evento.created_at)
            )
        )


# --- B3-45: «Deshacer» holds -------------------------------------------------------------------


async def test_undone_fact_absorbs_the_next_note_and_is_never_reapplied(
    duena, llm_falso, make_user
):
    analista = await make_user(Rol.analista)
    llm_falso(_salida())
    await _detectar(await _noticia())
    [p] = await _propuestas(duena)
    assert p.aprobada_por_sistema and len(await _eventos_de(duena)) == 1
    await _deshacer(p, analista)
    assert await _eventos_de(duena) == []
    n2 = await _noticia()  # another outlet, the same fact
    assert await _detectar(n2) == {"deshechas": 1}
    [p] = await _propuestas(duena)  # no second proposal
    assert p.estado == EstadoPropuesta.rechazada and p.revisor_id == analista.id
    assert [n.get("absorbida", False) for n in p.contenido["notas"]] == [False, True]
    assert await _eventos_de(duena) == []  # nothing was applied again
    leida = await _leer(n2)
    assert leida.estado == EstadoNoticia.detectada and leida.evento_propuesta_id == p.id


async def test_undone_fact_keeps_absorbing_while_the_press_reports_it(duena, llm_falso, make_user):
    analista = await make_user(Rol.analista)
    llm_falso(_salida())
    await _detectar(await _noticia())
    [p] = await _propuestas(duena)
    await _deshacer(p, analista)
    llm_falso(_salida(fecha_inicio=None))  # later notes rarely repeat the start date
    for dias in (2, 4, 6):
        n = await _noticia(publicada_at=PUBLICADA + timedelta(days=dias))
        assert await _detectar(n) == {"deshechas": 1}
    assert len(await _propuestas(duena)) == 1 and await _eventos_de(duena) == []


async def test_a_different_fact_after_an_undone_one_opens_its_own(duena, llm_falso, make_user):
    analista = await make_user(Rol.analista)
    llm_falso(_salida())
    await _detectar(await _noticia())
    [p] = await _propuestas(duena)
    await _deshacer(p, analista)
    llm_falso(_salida(lugar_texto="Caracollo", resumen="Bloqueo en Caracollo"))
    assert await _detectar(await _noticia()) == {"propuestas": 1}
    _, otra = await _propuestas(duena)
    assert otra.aprobada_por_sistema and otra.contenido["evento"]["municipio_ine"] == CARACOLLO
    assert len(await _eventos_de(duena)) == 1


async def test_fact_a_person_rejected_absorbs_too(
    duena, llm_falso, make_user, client, sin_aplicacion_automatica
):
    await login(client, (await make_user(Rol.analista)).email)
    llm_falso(_salida())
    await _detectar(await _noticia())
    [p] = await _propuestas(duena)
    r = await client.post(f"/api/propuestas/{p.id}/rechazar", json={"motivo": "No corresponde"})
    assert r.status_code == 200
    assert await _detectar(await _noticia()) == {"deshechas": 1}
    assert len(await _propuestas(duena)) == 1


async def test_rejecting_another_ministrys_fact_does_not_swallow_a_note_that_is_ours(
    duena, llm_falso, make_user, client
):
    await login(client, (await make_user(Rol.analista)).email)
    llm_falso(_salida(compete_al_ministerio=False, ministerio="educacion"))
    await _detectar(await _noticia())
    [p] = await _propuestas(duena)
    assert p.estado == EstadoPropuesta.pendiente  # another ministry's: it waits for a person
    r = await client.post(f"/api/propuestas/{p.id}/rechazar", json={"motivo": "No interesa"})
    assert r.status_code == 200
    assert await _detectar(await _noticia()) == {"deshechas": 1}  # the same, still not ours
    llm_falso(_salida())
    assert await _detectar(await _noticia()) == {"propuestas": 1}  # ours: its own fact
    _, nuestra = await _propuestas(duena)
    assert nuestra.aprobada_por_sistema and not nuestra.contenido.get("fuera_competencia")


async def test_prensa_list_says_who_undid_the_fact_and_when(duena, llm_falso, make_user, client):
    analista = await make_user(Rol.analista)
    llm_falso(_salida())
    await _detectar(await _noticia())
    [p] = await _propuestas(duena)
    await _deshacer(p, analista, "La nota no corresponde")
    await _detectar(await _noticia())
    await login(client, analista.email)
    r = await client.get("/api/medios/detecciones?estado=rechazada&dias=365&limit=200")
    item = next(i for i in r.json()["items"] if i["id"] == str(p.id))
    d = item["deshecho"]
    assert d["por"] == analista.nombre and d["motivo"] == "La nota no corresponde"
    assert d["at"] and d["notas_despues"] == 1


# --- B3-46: another ministry's fact is never a case ---------------------------------------------


async def test_approving_another_ministrys_fact_leaves_it_loose(client, institucion, make_user):
    await ap._escalera(institucion)
    caso = await ap._caso(institucion)
    p = await ap._propuesta(institucion, caso=caso, fuera_competencia=True, ministerio="educacion")
    await ap._analista(client, make_user)
    r = await client.post(f"/api/propuestas/{p.id}/aprobar")
    assert r.status_code == 200
    (ev,) = await ap._eventos(institucion)
    assert ev.caso_id is None
    async with SessionLocal() as s:
        assert (await s.get(Caso, caso.id)).estado == "recibido"
        assert (
            await s.scalar(select(Escalamiento.id).where(Escalamiento.caso_id == caso.id)) is None
        )


@pytest.mark.parametrize("pedido", ["caso_id", "crear_caso"])
async def test_correcting_another_ministrys_fact_cannot_give_it_a_case(
    client, institucion, make_user, pedido
):
    caso = await ap._caso(institucion)
    p = await ap._propuesta(institucion, fuera_competencia=True, ministerio="educacion")
    await ap._analista(client, make_user)
    corr = {"caso_id": str(caso.id)} if pedido == "caso_id" else {"crear_caso": True}
    r = await client.post(
        f"/api/propuestas/{p.id}/corregir", json={"correccion": corr, "motivo": "es nuestro"}
    )
    assert r.status_code == 422 and "otro ministerio" in r.json()["detail"]
    assert await ap._eventos(institucion) == []


async def test_detector_suggests_no_case_for_another_ministrys_fact(duena, llm_falso):
    await _caso(duena, "Regantes bloquean la carretera a Caranavi", municipio_ine=CARANAVI)
    llm_falso(_salida())
    await _detectar(await _noticia())
    llm_falso(
        _salida(
            compete_al_ministerio=False,
            ministerio="educacion",
            lugar_texto="Caracollo",
            resumen="Maestros bloquean la carretera en Caranavi y Caracollo",
        )
    )
    await _caso(duena, "Maestros de Caranavi y Caracollo", municipio_ine=CARACOLLO)
    await _detectar(await _noticia())
    propia, fuera = await _propuestas(duena)
    assert propia.contenido["caso_sugerido"] is not None  # the control: ours gets a suggestion
    assert fuera.contenido["fuera_competencia"] and fuera.contenido["caso_sugerido"] is None


async def test_prensa_list_hides_a_stored_suggestion_of_another_ministrys_fact(
    client, institucion, make_user
):
    caso = await ap._caso(institucion)
    p = await ap._propuesta(institucion, caso=caso, fuera_competencia=True, ministerio="educacion")
    await ap._analista(client, make_user)
    r = await client.get("/api/medios/detecciones?competencia=otro&limit=200")
    item = next(i for i in r.json()["items"] if i["id"] == str(p.id))
    assert item["fuera_competencia"] and item["caso_sugerido"] is None


# --- B3-49: a fact with no place that lasts for days is one event --------------------------------

SIN_LUGAR = {
    "lugar_texto": None,
    "fecha_inicio": None,
    "resumen": "Bloqueo nacional de transportistas por el diésel",
}


async def test_placeless_fact_lasting_days_keeps_one_event(duena, llm_falso):
    llm_falso(_salida(**SIN_LUGAR))
    e = Embedder("nacional")
    n1 = await _noticia()
    assert await _detectar(n1, embedder=e) == {"propuestas": 1}
    for dias in (2, 4):  # day 1, 3 and 5 (the report's example)
        n = await _noticia(publicada_at=PUBLICADA + timedelta(days=dias))
        assert await _detectar(n, embedder=e) == {"sumadas": 1}
    [p] = await _propuestas(duena)
    assert p.contenido["cobertura"] == 3
    [ev] = await _eventos_de(duena)
    assert ev.municipio_ine is None and len(ev.fuentes) == 3


async def test_placeless_fact_a_person_approved_is_recognised_too(
    duena, llm_falso, make_user, client, sin_aplicacion_automatica
):
    await login(client, (await make_user(Rol.analista)).email)
    llm_falso(_salida(**SIN_LUGAR))
    e = Embedder("nacional")
    await _detectar(await _noticia(), embedder=e)
    [p] = await _propuestas(duena)
    assert (await client.post(f"/api/propuestas/{p.id}/aprobar")).status_code == 200
    n = await _noticia(publicada_at=PUBLICADA + timedelta(days=4))
    assert await _detectar(n, embedder=e) == {"sumadas": 1}
    [ev] = await _eventos_de(duena)
    assert n.url in ev.fuentes and len(await _propuestas(duena)) == 1


async def test_placeless_fact_lifted_long_ago_or_unlike_is_a_new_one(duena, llm_falso):
    llm_falso(_salida(**SIN_LUGAR))
    e = Embedder("nacional", "maestros")
    await _detectar(await _noticia(), embedder=e)
    llm_falso(_salida(**SIN_LUGAR | {"resumen": "Bloqueo de maestros por salarios"}))
    n = await _noticia(publicada_at=PUBLICADA + timedelta(days=4))
    assert await _detectar(n, embedder=e) == {"propuestas": 1}  # another text: another fact
    primero, _ = await _eventos_de(duena)
    async with SessionLocal() as s:
        ev = await s.get(Evento, primero.id)
        ev.estado, ev.fin = "levantado", ahora() - timedelta(days=5)
        await s.commit()
    llm_falso(_salida(**SIN_LUGAR))
    n = await _noticia(publicada_at=PUBLICADA + timedelta(days=9))
    assert await _detectar(n, embedder=e) == {"propuestas": 1}  # it ended days ago
    assert len(await _eventos_de(duena)) == 3


# --- B3-28, B3-36 and B3-29 on the press path (helpers of services/bloqueos) ----------------------


async def _levantar(ev, hace):
    async with SessionLocal() as s:
        fila = await s.get(Evento, ev.id)
        fila.estado, fila.fin = "levantado", ahora() - hace
        await s.commit()
        return fila.fin


async def test_note_on_a_lifted_blockade_reopens_the_same_one(duena, llm_falso):
    llm_falso(_salida())
    await _detectar(await _noticia())
    [ev] = await _eventos_de(duena)
    fin = await _levantar(ev, timedelta(hours=3))
    vieja = await _noticia(publicada_at=fin - timedelta(hours=5))  # news from before the lift
    assert await _detectar(vieja) == {"sumadas": 1}
    [ev] = await _eventos_de(duena)
    assert ev.estado == "levantado" and vieja.url in ev.fuentes
    nueva = await _noticia(publicada_at=ahora())
    assert await _detectar(nueva) == {"sumadas": 1}
    [ev] = await _eventos_de(duena)  # the same blockade, alive again, seen by nobody yet
    assert ev.estado == "activo" and ev.fin is None and ev.calidad.value == "original"
    async with SessionLocal() as s:
        aviso = await s.scalar(
            select(Alerta.id).where(
                Alerta.objeto_id == ev.id, Alerta.tipo == TipoAlerta.bloqueo_reanudado
            )
        )
    assert aviso is not None


async def test_undated_note_does_not_reopen_and_an_undone_fact_beats_reopening(
    duena, llm_falso, make_user
):
    analista = await make_user(Rol.analista)
    llm_falso(_salida())
    await _detectar(await _noticia())
    [ev] = await _eventos_de(duena)
    await _levantar(ev, timedelta(hours=3))
    sin_fecha = await _noticia(publicada_at=None)  # cannot be shown to be after the lift
    assert await _detectar(sin_fecha) == {"sumadas": 1}
    [ev] = await _eventos_de(duena)
    assert ev.estado == "levantado" and sin_fecha.url in ev.fuentes
    assert await _detectar(await _noticia(publicada_at=ahora())) == {"sumadas": 1}
    [ev] = await _eventos_de(duena)
    assert ev.estado == "activo"  # reopened by the system...
    [p] = await _propuestas(duena)
    await _deshacer(p, analista)  # ...and a person undoes the fact (B3-45)
    assert await _detectar(await _noticia(publicada_at=ahora())) == {"deshechas": 1}
    assert [e for e in await _eventos_de(duena) if e.estado != "levantado"] == []


async def test_system_does_not_open_a_live_blockade_from_old_news(
    duena, llm_falso, make_user, client, monkeypatch
):
    monkeypatch.setattr(bloqueos, "FRESCURA_VIVO", timedelta(days=3))  # the real cap
    llm_falso(_salida())
    await _detectar(await _noticia())  # published on PUBLICADA, well over three days ago
    [p] = await _propuestas(duena)
    assert p.estado == EstadoPropuesta.requiere_revision and not p.aprobada_por_sistema
    assert await _eventos_de(duena) == []
    await login(client, (await make_user(Rol.analista)).email)
    r = await client.get("/api/medios/detecciones?dias=365&limit=200")
    item = next(i for i in r.json()["items"] if i["id"] == str(p.id))
    assert "revise si sigue" in item["espera"]
    assert (await client.post(f"/api/propuestas/{p.id}/aprobar")).status_code == 200
    [ev] = await _eventos_de(duena)  # a person may still register it
    assert ev.estado == "activo"


async def test_fresh_news_still_applies_by_itself_under_the_real_cap(duena, llm_falso, monkeypatch):
    monkeypatch.setattr(bloqueos, "FRESCURA_VIVO", timedelta(days=3))
    hoy = ahora()
    llm_falso(_salida(fecha_inicio=hoy.date().isoformat()))
    await _detectar(await _noticia(publicada_at=hoy - timedelta(hours=2)))
    [p] = await _propuestas(duena)
    assert p.aprobada_por_sistema and len(await _eventos_de(duena)) == 1


async def test_prensa_names_a_blockade_without_route_by_its_municipality(
    duena, llm_falso, make_user, client
):
    llm_falso(_salida())
    await _detectar(await _noticia())
    [p] = await _propuestas(duena)
    await login(client, (await make_user(Rol.analista)).email)
    r = await client.get("/api/medios/detecciones?estado=todas&dias=365&limit=200")
    item = next(i for i in r.json()["items"] if i["id"] == str(p.id))
    assert item["bloqueo"]["ubicacion_texto"].startswith("Caranavi")


# --- Orchestrator's review: reopening keeps rule 7 and the freshness cap ------------------------


async def test_reopening_through_a_new_applied_proposal_stays_original(duena, llm_falso):
    llm_falso(_salida())
    await _detectar(await _noticia())
    [p1] = await _propuestas(duena)
    [ev] = await _eventos_de(duena)
    async with SessionLocal() as s:  # p1 as if a person approved it; the lift validated by a person
        await s.execute(
            update(Propuesta).where(Propuesta.id == p1.id).values(aprobada_por_sistema=False)
        )
        fila = await s.get(Evento, ev.id)
        fila.estado, fila.fin = "levantado", ahora() - timedelta(hours=3)
        fila.calidad = Calidad.validado
        await s.commit()
    llm_falso(_salida(fecha_inicio=ahora().date().isoformat()))
    await _detectar(await _noticia(publicada_at=ahora()))
    [ev] = await _eventos_de(duena)
    assert ev.estado == "activo"
    assert ev.calidad == Calidad.original  # reopened by the system: nobody has seen it


async def test_old_news_joining_an_applied_fact_does_not_reopen_its_blockade(
    duena, llm_falso, monkeypatch, make_user, client
):
    llm_falso(_salida())
    await _detectar(await _noticia())  # PUBLICADA, applied (cap off by fixture)
    [ev] = await _eventos_de(duena)
    async with SessionLocal() as s:
        fila = await s.get(Evento, ev.id)
        fila.estado, fila.fin = "levantado", PUBLICADA + timedelta(hours=1)
        await s.commit()
    monkeypatch.setattr(bloqueos, "FRESCURA_VIVO", timedelta(days=3))  # the real cap
    vieja = await _noticia(publicada_at=PUBLICADA + timedelta(hours=2))  # after the lift, but old
    assert await _detectar(vieja) == {"sumadas": 1}
    [ev] = await _eventos_de(duena)
    assert ev.estado == "levantado" and vieja.url in ev.fuentes
    # ...and a person gets to know: the card comes back to «Por revisar» for a day, saying so
    analista = await make_user(Rol.analista)
    await login(client, analista.email)
    [p] = await _propuestas(duena)
    async with SessionLocal() as s:  # already confirmed: only the mark brings it back
        await aprobacion_automatica.confirmar(s, await s.get(Propuesta, p.id), analista)
        await s.commit()
    r = await client.get("/api/medios/detecciones?estado=por_revisar&dias=365&limit=200")
    item = next(i for i in r.json()["items"] if i["id"] == str(p.id))
    assert "dice que el bloqueo se reanudó" in item["aviso"]
    assert "no se reabrió" in item["aviso"] and "02/11/2026" in item["aviso"]


async def test_old_news_does_not_turn_on_an_announced_blockade_without_a_person(
    duena, llm_falso, monkeypatch, make_user, client
):
    llm_falso(_salida(estado="anunciado"))
    await _detectar(await _noticia())
    [p1] = await _propuestas(duena)
    async with SessionLocal() as s:  # as if a person had approved the announcement
        await s.execute(
            update(Propuesta).where(Propuesta.id == p1.id).values(aprobada_por_sistema=False)
        )
        await s.commit()
    monkeypatch.setattr(bloqueos, "FRESCURA_VIVO", timedelta(days=3))  # the real cap
    llm_falso(_salida(fecha_inicio=None))  # "activo", in a note read late
    await _detectar(await _noticia(publicada_at=ahora() - timedelta(days=5)))
    _, p2 = await _propuestas(duena)
    assert p2.estado == EstadoPropuesta.requiere_revision and not p2.aprobada_por_sistema
    assert "revise si sigue" in p2.contenido["fallo_aplicar_motivo"]
    [ev] = await _eventos_de(duena)
    assert ev.estado == "anunciado"
    await login(client, (await make_user(Rol.analista)).email)
    assert (await client.post(f"/api/propuestas/{p2.id}/aprobar")).status_code == 200
    [ev] = await _eventos_de(duena)  # a person decides: it is on
    assert ev.estado == "activo"


# --- Orchestrator's review: rule 8, the bell, the audit user, the mute ingest -------------------


async def test_calidad_medios_is_the_owner_institutions_only(client, make_user, duena):
    otra = await _otra()
    await login(client, (await make_user(Rol.analista, institucion_id=otra.id)).email)
    assert (await client.get("/api/calidad/medios")).status_code == 404
    await login(client, (await make_user(Rol.analista)).email)
    assert (await client.get("/api/calidad/medios")).status_code == 200


async def _caida(nombre_extra="") -> FuenteMedio:
    f = await _fuente()
    async with SessionLocal() as s:
        fila = await s.get(FuenteMedio, f.id)
        fila.ultimo_error, fila.fallos_seguidos = "ConnectError: caída", 3
        fila.error_desde = ahora()
        await s.commit()
    return f


async def _avisar():
    async with SessionLocal() as s:
        await medios.avisar_fuentes(s, 3)
        await s.commit()


async def test_source_alert_is_unread_again_when_another_source_falls(solas, duena, make_user):
    admin = await make_user(Rol.admin)
    await _caida()
    await _avisar()
    alerta = await _alerta_fuentes()
    async with SessionLocal() as s:  # the admin reads it
        (await s.get(Alerta, alerta.id)).leida_por = [str(admin.id)]
        await s.commit()
    await _avisar()  # nothing new: it stays read
    assert (await _alerta_fuentes()).leida_por == [str(admin.id)]
    await _caida()
    await _avisar()
    nueva = await _alerta_fuentes()
    assert nueva.id == alerta.id and nueva.leida_por == [] and nueva.leida_at is None
    assert len(nueva.destinatarios[0]["fuentes"]) == 2


async def test_source_alert_is_not_redated_when_no_admin_is_left(solas, duena, make_user):
    admin = await make_user(Rol.admin)
    await _caida()
    await _avisar()
    antes = await _alerta_fuentes()
    async with SessionLocal() as s:
        (await s.get(type(admin), admin.id)).activo = False
        await s.commit()
    await _caida()
    await _avisar()
    despues = await _alerta_fuentes()
    assert despues.created_at == antes.created_at and despues.destinatarios == antes.destinatarios


async def test_the_press_agents_and_the_readers_writes_are_audited_as_the_system_user(
    solas, duena, llm_falso, make_user, monkeypatch
):
    from app.models import Auditoria  # noqa: PLC0415
    from app.services import aprobacion_automatica  # noqa: PLC0415

    analista = await make_user(Rol.analista)
    llm_falso(_salida())
    await _detectar(await _noticia())
    [p] = await _propuestas(duena)
    await _deshacer(p, analista)
    await _detectar(await _noticia())  # absorbed: the agent rewrites the undone proposal
    monkeypatch.setattr(settings, "medios_activo", True)
    monkeypatch.setattr(lector, "registrar", lambda *a: None)
    mala, sitios = await _fuente_sitemap(), _Sitios()
    sitios.listados[mala.url_listado] = None
    await sitios.leer(AHORA)
    async with SessionLocal() as s:
        sistema = await aprobacion_automatica.id_sistema(s)

        async def ultimo(tabla, objeto_id):
            return await s.scalar(
                select(Auditoria.usuario_id)
                .where(Auditoria.objeto_tipo == tabla, Auditoria.objeto_id == str(objeto_id))
                .order_by(Auditoria.created_at.desc(), Auditoria.id.desc())
                .limit(1)
            )

        assert sistema is not None
        assert await ultimo("propuesta", p.id) == sistema
        assert await ultimo("fuente_medio", mala.id) == sistema


async def test_ingest_says_why_a_stored_note_without_text_could_not_be_read(
    client, make_user, duena, cola, monkeypatch
):
    n = await _noticia(cuerpo=None, estado=EstadoNoticia.error_extraccion)
    monkeypatch.setattr("app.api.medios.crear_cliente", _Cliente(404))
    await login(client, (await make_user(Rol.analista)).email)
    r = await client.post("/api/medios/ingestar", json={"urls": [n.url]})
    assert r.status_code == 202 and cola == []
    cuerpo = r.json()
    assert cuerpo["nuevas"] == 0 and cuerpo["omitidas"] == []
    assert cuerpo["fallidas"] == [
        {"url": n.url, "motivo": "la dirección ya no existe (código 404)"}
    ]


def test_queue_life_must_be_at_least_one_hour():
    from pydantic import ValidationError  # noqa: PLC0415

    from app.core.config import Settings  # noqa: PLC0415

    with pytest.raises(ValidationError):
        Settings(medios_vida_cola_horas=0)


# --- Review round: matching holes around undone and held facts -----------------------------------


class _Roto:
    """An embedder that is down: `_similitudes` gives None and matching falls back to place."""

    def encode(self, textos):
        raise RuntimeError("sin cuota")


async def test_without_text_an_undone_fact_only_matches_in_the_short_window(
    duena, llm_falso, make_user
):
    analista = await make_user(Rol.analista)
    llm_falso(_salida())
    await _detectar(await _noticia())
    [p] = await _propuestas(duena)
    await _deshacer(p, analista)
    llm_falso(_salida(fecha_inicio=None))
    cerca = await _noticia(publicada_at=PUBLICADA + timedelta(days=1))
    assert await _detectar(cerca, embedder=Embedder("Caranavi")) == {"deshechas": 1}
    # with the text, a note three days on is still the undone fact...
    lejos = await _noticia(publicada_at=PUBLICADA + timedelta(days=3))
    assert await _detectar(lejos, embedder=Embedder("Caranavi")) == {"deshechas": 1}
    # ...without it, same type and place days later may be another blockade: it is not swallowed
    otra = await _noticia(publicada_at=PUBLICADA + timedelta(days=5))
    assert await _detectar(otra, embedder=_Roto()) == {"propuestas": 1}
    assert len(await _propuestas(duena)) == 2


async def test_a_live_fact_wins_over_an_undone_one_that_reads_closer(
    duena, llm_falso, make_user, sin_aplicacion_automatica
):
    class Cercano:
        """The undone fact's text scores 0.9 and the live one's 0.7: both over the threshold."""

        def encode(self, textos):
            def v(t):
                if "deshecho" in t:
                    return [0.9, 0.436, 0.0]
                if "vivo" in t:
                    return [0.7, 0.0, 0.714]
                return [1.0, 0.0, 0.0]

            return [v(t) for t in textos]

    analista = await make_user(Rol.analista)
    llm_falso(_salida(resumen="Bloqueo deshecho en Caranavi"))
    await _detectar(await _noticia(), embedder=Cercano())
    [u] = await _propuestas(duena)
    async with SessionLocal() as s:  # a person rejects it
        fila = await s.get(Propuesta, u.id)
        fila.estado, fila.revisor_id, fila.revisado_at = "rechazada", analista.id, ahora()
        await s.commit()
    llm_falso(_salida(resumen="Bloqueo vivo en Caranavi"))
    assert await _detectar(await _noticia(), embedder=Cercano()) == {"propuestas": 1}  # 0.63
    llm_falso(_salida(resumen="Regantes bloquean Caranavi"))
    assert await _detectar(await _noticia(), embedder=Cercano()) == {"sumadas": 1}
    _, viva = await _propuestas(duena)
    assert viva.estado == EstadoPropuesta.pendiente and len(viva.contenido["notas"]) == 2


async def test_an_undone_fact_left_untouched_for_long_is_not_even_looked_at(
    duena, llm_falso, make_user
):
    analista = await make_user(Rol.analista)
    llm_falso(_salida())
    await _detectar(await _noticia())
    [p] = await _propuestas(duena)
    await _deshacer(p, analista)
    async with SessionLocal() as s:
        await s.execute(
            update(Propuesta)
            .where(Propuesta.id == p.id)
            .values(revisado_at=ahora() - timedelta(days=medios.DIAS_MEMORIA + 1))
        )
        await s.commit()
    assert await _detectar(await _noticia()) == {"propuestas": 1}  # forgotten: a normal fact
    _, nueva = await _propuestas(duena)
    assert nueva.aprobada_por_sistema


@pytest.mark.parametrize("salida", [{"fecha_inicio": None}, SIN_LUGAR], ids=["lugar", "sin_lugar"])
async def test_fresh_note_joins_the_fact_held_for_old_news_and_it_applies_once(
    duena, llm_falso, monkeypatch, salida
):
    monkeypatch.setattr(bloqueos, "FRESCURA_VIVO", timedelta(days=1))  # a short cap: the held
    e = Embedder("Caranavi", "nacional")  # card's own window (its last note + 3 days) is open
    llm_falso(_salida(**salida))
    vieja = await _noticia(publicada_at=ahora() - timedelta(hours=26))
    await _detectar(vieja, embedder=e)
    [p] = await _propuestas(duena)
    assert p.estado == EstadoPropuesta.requiere_revision and await _eventos_de(duena) == []
    assert p.contenido["retenida_por"] == "nota_vieja"
    fresca = await _noticia(publicada_at=ahora() - timedelta(hours=1))
    assert await _detectar(fresca, embedder=e) == {"sumadas": 1}
    [p] = await _propuestas(duena)  # the same proposal, now applied: one fact, one event
    assert p.aprobada_por_sistema and len(p.contenido["notas"]) == 2
    assert p.contenido.get("retenida_por") is None
    [ev] = await _eventos_de(duena)
    assert set(ev.fuentes) == {vieja.url, fresca.url}


async def test_a_held_card_does_not_swallow_an_unrelated_later_fact(duena, llm_falso, monkeypatch):
    """The orchestrator's reviewer: a card held for old news took any later note of its type
    and place, and the system applied it with the old card's start and organisation."""
    monkeypatch.setattr(bloqueos, "FRESCURA_VIVO", timedelta(days=3))
    llm_falso(_salida())
    await _detectar(await _noticia())  # PUBLICADA (days old): held for a person
    hoy = ahora()
    llm_falso(
        _salida(
            fecha_inicio=hoy.date().isoformat(),
            resumen="Transportistas bloquean la carretera a Caranavi por el diésel",
            organizacion="Transportistas",
        )
    )
    for embedder in (Embedder("Caranavi"), _Roto()):  # the text says "same"; the dates say no
        assert await _detectar(await _noticia(publicada_at=hoy), embedder=embedder) in (
            {"propuestas": 1},
            {"sumadas": 1},  # the second note joins the first fresh one, never the old card
        )
    retenida, nueva = await _propuestas(duena)
    assert retenida.estado == EstadoPropuesta.requiere_revision
    assert len(retenida.contenido["notas"]) == 1
    assert nueva.aprobada_por_sistema and nueva.contenido["evento"]["inicio"] == str(hoy.date())
    [ev] = await _eventos_de(duena)
    assert ev.inicio.astimezone(hoy.tzinfo).date() >= hoy.date() - timedelta(days=1)


async def test_rejecting_a_held_old_card_is_decided_by_its_stored_cause_not_by_its_text(
    duena, llm_falso, monkeypatch, make_user, client
):
    monkeypatch.setattr(bloqueos, "FRESCURA_VIVO", timedelta(days=1))
    await login(client, (await make_user(Rol.analista)).email)
    llm_falso(_salida(fecha_inicio=None))
    await _detectar(await _noticia(publicada_at=ahora() - timedelta(hours=26)))
    [p] = await _propuestas(duena)
    assert p.contenido["retenida_por"] == "nota_vieja"
    async with SessionLocal() as s:  # a later retry failed for something else: the text changed
        fila = await s.get(Propuesta, p.id)
        fila.contenido = {**fila.contenido, "fallo_aplicar_motivo": "Datos del evento no válidos."}
        await s.commit()
    r = await client.post(f"/api/propuestas/{p.id}/rechazar", json={"motivo": "Ya terminó"})
    assert r.status_code == 200
    fresca = await _noticia(publicada_at=ahora() - timedelta(hours=1))
    assert await _detectar(fresca) == {"propuestas": 1}  # an old note was discarded, not the fact


async def test_rejecting_a_card_held_for_old_news_is_not_undoing_the_fact(
    duena, llm_falso, monkeypatch, make_user, client
):
    """The person turned down an old note, not the fact: fresh news opens a normal proposal, and
    the rejected card is neither retried nor fed."""
    monkeypatch.setattr(bloqueos, "FRESCURA_VIVO", timedelta(days=3))
    await login(client, (await make_user(Rol.analista)).email)
    llm_falso(_salida(fecha_inicio=None))
    await _detectar(await _noticia())
    [p] = await _propuestas(duena)
    assert p.estado == EstadoPropuesta.requiere_revision
    r = await client.post(f"/api/propuestas/{p.id}/rechazar", json={"motivo": "Ya terminó"})
    assert r.status_code == 200
    fresca = await _noticia(publicada_at=ahora() - timedelta(hours=1))
    assert await _detectar(fresca) == {"propuestas": 1}
    vieja, nueva = await _propuestas(duena)
    assert vieja.estado == EstadoPropuesta.rechazada and len(vieja.contenido["notas"]) == 1
    assert nueva.aprobada_por_sistema and len(await _eventos_de(duena)) == 1


async def _decidido_hace(p, dias):
    async with SessionLocal() as s:
        await s.execute(
            update(Propuesta)
            .where(Propuesta.id == p.id)
            .values(revisado_at=ahora() - timedelta(days=dias))
        )
        await s.commit()


async def test_weeks_later_a_new_blockade_is_a_normal_fact_not_fed_to_old_cards(
    duena, llm_falso, make_user
):
    analista = await make_user(Rol.analista)
    llm_falso(_salida())
    await _detectar(await _noticia())
    [p] = await _propuestas(duena)
    await _deshacer(p, analista)
    await _decidido_hace(p, medios.DIAS_SIGUE + 1)
    assert await _detectar(await _noticia()) == {"retenidas": 1}  # the card that waits
    _, retenida = await _propuestas(duena)
    assert retenida.contenido["retenida_por"] == "tras_deshacer"
    await _decidido_hace(p, 21)  # three weeks on: a blockade of the same type and place
    hoy = ahora()
    llm_falso(_salida(fecha_inicio=hoy.date().isoformat()))
    assert await _detectar(await _noticia(publicada_at=hoy)) == {"propuestas": 1}
    _, retenida, nueva = await _propuestas(duena)
    assert len(retenida.contenido["notas"]) == 1  # the held card took nothing
    assert nueva.aprobada_por_sistema and "tras_deshacer" not in nueva.contenido
    assert len(await _eventos_de(duena)) == 1


async def test_undone_fact_absorbs_three_days_from_the_decision_then_waits_for_a_person(
    duena, llm_falso, make_user, client
):
    analista = await make_user(Rol.analista)
    llm_falso(_salida())
    await _detectar(await _noticia())
    [p] = await _propuestas(duena)
    await _deshacer(p, analista)
    assert await _detectar(await _noticia()) == {"deshechas": 1}  # inside the three days
    await _decidido_hace(p, medios.DIAS_SIGUE + 1)  # absorbed notes did not move this clock
    assert await _detectar(await _noticia()) == {"retenidas": 1}
    deshecha, retenida = await _propuestas(duena)
    assert len(deshecha.contenido["notas"]) == 2  # not fed any more
    assert retenida.estado == EstadoPropuesta.requiere_revision
    assert not retenida.aprobada_por_sistema and await _eventos_de(duena) == []
    assert retenida.contenido["tras_deshacer"]["propuesta_id"] == str(deshecha.id)
    # later notes pile on the held card; the system still applies nothing by itself
    assert await _detectar(await _noticia()) == {"sumadas": 1}
    [_, retenida] = await _propuestas(duena)
    assert retenida.estado == EstadoPropuesta.requiere_revision
    assert len(retenida.contenido["notas"]) == 2 and await _eventos_de(duena) == []
    await login(client, analista.email)
    r = await client.get("/api/medios/detecciones?dias=365&limit=200")
    item = next(i for i in r.json()["items"] if i["id"] == str(retenida.id))
    assert "una persona lo deshizo el" in item["espera"].lower()
    assert "la prensa lo sigue informando" in item["espera"]
    assert (await client.post(f"/api/propuestas/{retenida.id}/aprobar")).status_code == 200
    assert len(await _eventos_de(duena)) == 1  # the person decides


async def test_ingesting_by_hand_a_note_still_waiting_restarts_its_queue_clock(duena, llm_falso):
    llamadas = llm_falso(_salida())
    f = await _fuente()
    n = await _noticia(f)
    await _envejecer(n, settings.medios_vida_cola_horas + 1)  # about to expire unread

    def handler(req):
        raise AssertionError("it has its text: nothing to fetch")

    async with SessionLocal() as s, httpx.AsyncClient(transport=httpx.MockTransport(handler)) as c:
        assert await ingesta.ingestar(s, c, [n.url]) == [n.id]
    assert await _detectar(n) == {"propuestas": 1} and len(llamadas) == 1


# --- B3-48 and B3-54: the queue --------------------------------------------------------------


async def _envejecer(n, horas, **extra):
    async with SessionLocal() as s:
        await s.execute(
            update(Noticia)
            .where(Noticia.id == n.id)
            .values(created_at=ahora() - timedelta(hours=horas), **extra)
        )
        await s.commit()


async def test_reprocessing_an_old_note_sends_it_to_the_model(duena, llm_falso):
    llamadas = llm_falso(_salida())
    n = await _noticia()
    await _envejecer(n, 50, estado=EstadoNoticia.error_ia)
    async with SessionLocal() as s:
        assert await medios.reprocesar_noticia(s, n.id)
    assert await _detectar(n) == {"propuestas": 1} and len(llamadas) == 1
    assert (await _leer(n)).estado == EstadoNoticia.detectada


async def test_a_note_that_waited_a_day_is_still_read(duena, llm_falso):
    llamadas = llm_falso(_salida())
    n = await _noticia()
    await _envejecer(n, 30)  # over the run cap or out of budget for a day: still in the queue
    assert await _detectar(n) == {"propuestas": 1} and len(llamadas) == 1


async def test_a_note_past_the_queue_life_is_vencida_not_an_ai_error(duena, llm_falso):
    llamadas = llm_falso(_salida())
    n = await _noticia()
    await _envejecer(n, settings.medios_vida_cola_horas + 1)
    assert await _detectar(n) == {"vencidas": 1} and llamadas == []
    assert (await _leer(n)).estado == EstadoNoticia.vencida
    async with SessionLocal() as s:  # and «Reprocesar» brings it back
        assert await medios.reprocesar_noticia(s, n.id)
    assert await _detectar(n) == {"propuestas": 1}


class _Cliente:
    """Stands for `crear_cliente()`: a MockTransport client that serves the fixture article."""

    def __init__(self, status=200):
        self.status, self.pedidas = status, []

    def __call__(self):
        def handler(req):
            self.pedidas.append(str(req.url))
            return httpx.Response(self.status, text=ARTICULO)

        return httpx.AsyncClient(transport=httpx.MockTransport(handler))


async def test_reprocessing_a_note_without_text_downloads_it_again(
    client, make_user, duena, cola, monkeypatch
):
    n = await _noticia(cuerpo=None, estado=EstadoNoticia.error_extraccion)
    sitio = _Cliente()
    monkeypatch.setattr("app.api.medios.crear_cliente", sitio)
    await login(client, (await make_user(Rol.analista)).email)
    r = await client.post(f"/api/medios/noticias/{n.id}/reprocesar")
    assert r.status_code == 202 and sitio.pedidas == [n.url] and cola == [1]
    leida = await _leer(n)
    assert leida.estado == EstadoNoticia.nueva and len(leida.cuerpo) > 200
    assert leida.en_cola_desde is not None


async def test_reprocessing_says_so_when_the_download_fails(
    client, make_user, duena, cola, monkeypatch
):
    n = await _noticia(cuerpo=None, estado=EstadoNoticia.error_extraccion)
    monkeypatch.setattr("app.api.medios.crear_cliente", _Cliente(404))
    await login(client, (await make_user(Rol.analista)).email)
    r = await client.post(f"/api/medios/noticias/{n.id}/reprocesar")
    assert r.status_code == 502 and "descargar" in r.json()["detail"] and cola == []
    assert (await _leer(n)).estado == EstadoNoticia.error_extraccion


async def test_calidad_counts_the_queue_and_says_when_the_budget_is_out(
    client, make_user, monkeypatch, duena
):
    await login(client, (await make_user(Rol.analista)).email)
    antes = (await client.get("/api/calidad/medios")).json()
    assert antes["sin_presupuesto"] is False
    await _noticia()
    n = await _noticia()
    await _envejecer(n, 1, estado=EstadoNoticia.vencida)

    async def agotado(session):
        return False

    monkeypatch.setattr(gasto_ia, "presupuesto_disponible", agotado)
    r = (await client.get("/api/calidad/medios")).json()
    assert r["en_espera"] == antes["en_espera"] + 1
    assert r["vencidas_hoy"] == antes["vencidas_hoy"] + 1 and r["sin_presupuesto"] is True


# --- B3-50: «Ingestar URL» normalises the link ---------------------------------------------------


async def test_ingest_recognises_a_stored_note_behind_tracking_params():
    f = await _fuente()
    n = await _noticia(f, estado=EstadoNoticia.sin_conflicto)
    pegada = f"{n.url}/?utm_source=whatsapp&fbclid=abc"

    def handler(req):
        raise AssertionError("a stored note with its text is not fetched again")

    async with SessionLocal() as s, httpx.AsyncClient(transport=httpx.MockTransport(handler)) as c:
        assert await ingesta.ingestar(s, c, [pegada]) == [n.id]
        total = await s.scalar(
            select(func.count()).select_from(Noticia).where(Noticia.fuente_id == f.id)
        )
    assert total == 1
    leida = await _leer(n)
    assert leida.estado == EstadoNoticia.nueva and leida.en_cola_desde is not None


async def test_ingest_stores_the_normalised_link_and_does_not_report_it_omitted(
    client, make_user, duena, cola, monkeypatch
):
    f = await _fuente()
    limpia = f"{f.url_base}/nota-{uuid.uuid4().hex[:6]}"
    monkeypatch.setattr("app.api.medios.crear_cliente", _Cliente())
    await login(client, (await make_user(Rol.analista)).email)
    r = await client.post("/api/medios/ingestar", json={"urls": [f"{limpia}/?utm_medium=wa"]})
    assert r.status_code == 202 and r.json() == {"nuevas": 1, "omitidas": [], "fallidas": []}
    async with SessionLocal() as s:
        assert await s.scalar(select(Noticia.url).where(Noticia.fuente_id == f.id)) == limpia


# --- B3-51: rule 8 on notes, reprocess and ingest ------------------------------------------------


async def test_press_notes_are_the_owner_institutions_only(client, make_user, duena, cola):
    otra = await _otra()
    n = await _noticia(estado=EstadoNoticia.sin_conflicto)
    await login(client, (await make_user(Rol.analista, institucion_id=otra.id)).email)
    for metodo, url, kw in (
        ("get", "/api/medios/noticias", {}),
        ("post", f"/api/medios/noticias/{n.id}/reprocesar", {}),
        ("post", "/api/medios/ingestar", {"json": {"urls": [n.url]}}),
    ):
        assert (await getattr(client, metodo)(url, **kw)).status_code == 404, url
    assert cola == [] and (await _leer(n)).estado == EstadoNoticia.sin_conflicto
    await login(client, (await make_user(Rol.analista)).email)
    assert (await client.get("/api/medios/noticias")).status_code == 200


# --- B3-47, B3-52 and B3-53: a source that fails --------------------------------------------------


@pytest.fixture
async def solas():
    """Only the sources a test creates are active while it runs (the reader takes them all)."""
    async with SessionLocal() as s:
        previas = [f.id for f in await s.scalars(select(FuenteMedio).where(FuenteMedio.activa))]
        await s.execute(update(FuenteMedio).values(activa=False))
        await s.commit()
    yield
    async with SessionLocal() as s:
        await s.execute(update(FuenteMedio).values(activa=False))
        await s.execute(update(FuenteMedio).where(FuenteMedio.id.in_(previas)).values(activa=True))
        await s.commit()


async def _fuente_sitemap() -> FuenteMedio:
    from tests.test_medios_lector import nueva_fuente  # noqa: PLC0415

    return await nueva_fuente()


class _Sitios:
    """Listings by URL (a Response, or None = 500); any other URL serves the fixture article."""

    def __init__(self):
        self.listados: dict[str, httpx.Response | None] = {}
        self.pedidas: list[str] = []

    def __call__(self, req):
        url = str(req.url)
        self.pedidas.append(url)
        if url in self.listados:
            return self.listados[url] or httpx.Response(500)
        return httpx.Response(200, text=ARTICULO)

    async def leer(self, cuando):
        async with (
            SessionLocal() as s,
            httpx.AsyncClient(transport=httpx.MockTransport(self)) as c,
        ):
            return await lector.leer_todas(s, c, cuando, sin_pausa)


async def _f(fuente) -> FuenteMedio:
    async with SessionLocal() as s:
        return await s.get(FuenteMedio, fuente.id)


async def _alerta_fuentes() -> Alerta | None:
    async with SessionLocal() as s:
        return await s.scalar(
            select(Alerta).where(
                Alerta.tipo == TipoAlerta.integracion_caida,
                Alerta.objeto_id == medios.ALERTA_FUENTES,
            )
        )


async def test_failing_source_keeps_a_streak_backs_off_and_logs_once(
    solas, monkeypatch, caplog, duena, make_user
):
    admin = await make_user(Rol.admin)
    monkeypatch.setattr(settings, "medios_activo", True)
    monkeypatch.setattr(lector, "registrar", lambda *a: None)
    real = lector.extraer  # the fixture article carries its own (old) date: the listing's rules
    monkeypatch.setattr(lector, "extraer", lambda h, u: (*real(h, u)[:2], None, real(h, u)[3]))
    mala, sitios = await _fuente_sitemap(), _Sitios()
    sitios.listados[mala.url_listado] = None
    cuarto = timedelta(minutes=15)
    with caplog.at_level(logging.INFO, logger="sigc.medios"):
        for i in range(3):
            await sitios.leer(AHORA + i * cuarto)
            f = await _f(mala)
            assert f.fallos_seguidos == i + 1 and f.error_desde == AHORA
            if i < 2:
                assert f.reintentar_at is None and await _alerta_fuentes() is None
        tercera = AHORA + 2 * cuarto
        assert f.reintentar_at == tercera + timedelta(hours=1)
        alerta = await _alerta_fuentes()  # told once, to the ministry's admins
        assert [d["usuario_id"] for d in alerta.destinatarios] == [str(admin.id)]
        assert mala.nombre in alerta.destinatarios[0]["detalle"]
        pedidas = len(sitios.pedidas)
        await sitios.leer(tercera + cuarto)  # waiting: the site is left alone
        assert len(sitios.pedidas) == pedidas and (await _f(mala)).fallos_seguidos == 3
        await sitios.leer(tercera + timedelta(hours=1))
        f = await _f(mala)
        assert f.fallos_seguidos == 4 and f.reintentar_at == tercera + timedelta(hours=3)
        assert (await _alerta_fuentes()).id == alerta.id
    errores = [r for r in caplog.records if r.levelno >= logging.ERROR and mala.nombre in r.message]
    assert len(errores) == 1  # the change of state, not every run
    # it comes back: what it published during the outage is still read, and the alert goes
    durante = f"{mala.url_base}/durante"
    sitios.listados[mala.url_listado] = httpx.Response(
        200,
        text=sitemap(
            [
                (durante, (AHORA + timedelta(hours=1)).isoformat()),
                (f"{mala.url_base}/antes", (AHORA - timedelta(hours=1)).isoformat()),
            ]
        ),
    )
    with caplog.at_level(logging.INFO, logger="sigc.medios"):
        res = await sitios.leer(AHORA + timedelta(hours=10))
    assert res == {mala.nombre: 1}
    f = await _f(mala)
    assert (f.fallos_seguidos, f.error_desde, f.reintentar_at, f.ultimo_error) == (0,) + (None,) * 3
    async with SessionLocal() as s:
        urls = set(await s.scalars(select(Noticia.url).where(Noticia.fuente_id == mala.id)))
    assert urls == {durante}
    assert await _alerta_fuentes() is None
    assert any("volvió" in r.message and mala.nombre in r.message for r in caplog.records)


async def test_health_row_says_how_many_sources_failed(solas, monkeypatch):
    filas = []
    monkeypatch.setattr(settings, "medios_activo", True)
    monkeypatch.setattr(lector, "registrar", lambda *a: filas.append(a))
    mala, buena, sitios = await _fuente_sitemap(), await _fuente_sitemap(), _Sitios()
    sitios.listados[mala.url_listado] = None
    sitios.listados[buena.url_listado] = httpx.Response(200, text=sitemap([]))
    await sitios.leer(AHORA)
    sistema, ok, _, detalle = filas[-1]
    assert (sistema, ok) == ("medios", True)  # the reader works; one site does not
    assert detalle == f"1 de 2 fuentes no se pudieron leer: {mala.nombre}"
    sitios.listados[buena.url_listado] = None
    await sitios.leer(AHORA)
    assert filas[-1][1] is False and "todas las fuentes" in filas[-1][3]


async def test_integraciones_shows_medios_as_partial(client, make_user):
    salud.registrar("medios", True, 120, "4 de 35 fuentes no se pudieron leer: A, B, C, D")
    await login(client, (await make_user(Rol.admin)).email)
    filas = (await client.get("/api/salud/integraciones")).json()
    fila = next(f for f in filas if f["sistema"] == "medios")
    assert fila["estado"] == "parcial" and fila["ultimo_error"].startswith("4 de 35 fuentes")
    assert fila["parciales_24h"] >= 1  # B5-37: counted apart, a partial run is not a failure


@pytest.mark.parametrize(
    ("crudo", "llano"),
    [
        ("ConnectError: [Errno -2] Name or service not known", "no se encontró la dirección"),
        ("ConnectError: [Errno -5] No address associated with hostname", "no se encontró"),
        ("ConnectError: All connection attempts failed", "no se pudo conectar"),
        ("ReadTimeout: ", "tardó demasiado"),
        ("TimeoutError: ", "tardó demasiado"),
        ("HTTPStatusError: Client error '403 Forbidden' for url 'https://x'", "rechazó la lectura"),
        ("HTTPStatusError: Client error '404 Not Found' for url 'https://x'", "ya no existe"),
        ("HTTPStatusError: Server error '508 Loop Detected' for url 'https://x'", "error propio"),
        ("ValueError: el listado no es un RSS válido", "no con el contenido"),
        ("JSONDecodeError: Expecting value: line 1 column 1 (char 0)", "no con el contenido"),
        ("KeyError: 'x'", "error inesperado"),
    ],
)
def test_source_error_in_plain_words(crudo, llano):
    assert llano in medios.motivo_llano(crudo)
    assert medios.motivo_llano(None) is None


async def test_calidad_names_a_failing_source_once_in_plain_words(client, make_user, duena):
    await login(client, (await make_user(Rol.analista)).email)
    antes = (await client.get("/api/calidad/medios")).json()
    f = await _fuente()  # active, never read: no notes in 24 h AND failing
    desde = ahora() - timedelta(hours=3)
    async with SessionLocal() as s:
        fila = await s.get(FuenteMedio, f.id)
        fila.ultimo_error = "ConnectError: [Errno -2] Name or service not known"
        fila.fallos_seguidos, fila.error_desde = 5, desde
        await s.commit()
    try:
        r = (await client.get("/api/calidad/medios")).json()
        assert r["con_error"] == antes["con_error"] + 1
        assert r["sin_notas_24h"] == antes["sin_notas_24h"]  # counted once, as failing
        [mia] = [p for p in r["fuentes_con_problema"] if p["id"] == str(f.id)]
        assert mia["motivo"] == "error" and "no se encontró la dirección" in mia["motivo_llano"]
        assert mia["error_desde"] == desde.isoformat() and mia["fallos_seguidos"] == 5
    finally:
        async with SessionLocal() as s:
            (await s.get(FuenteMedio, f.id)).activa = False
            await s.commit()
