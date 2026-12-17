import uuid
from datetime import timedelta

import pytest
from sqlalchemy import select

from app.core.dates import ahora
from app.core.db import SessionLocal
from app.models import (
    Auditoria,
    Cargo,
    Caso,
    CasoActor,
    Entidad,
    Escalamiento,
    Evento,
    Organizacion,
    Propuesta,
)
from app.models.base import Alcance, Origen, Rol
from app.models.caso import TipoOrigen
from app.models.escalamiento import MotivoEscalamiento
from app.models.medios import EstadoNoticia, FuenteMedio, Noticia
from app.models.propuesta import EstadoPropuesta
from app.services import medios
from app.workers.celery_app import celery_app
from tests.conftest import codigo_caso, login


@pytest.fixture
def duena(institucion, monkeypatch):
    from app.core.config import settings  # noqa: PLC0415

    monkeypatch.setattr(settings, "admin_institucion", institucion.nombre)
    return institucion


CARANAVI = "022001"
CARACOLLO = "040102"
URLS = ["https://a.test/1?utm=x", "https://b.test/2"]


def _contenido(
    institucion,
    *,
    evento="ok",
    caso=None,
    organizacion="Federación de Regantes",
    personas=None,
    **extra,
):
    return extra | {
        "institucion_id": str(institucion.id),
        "evento": {
            "tipo_evento": "bloqueo",
            "estado": "activo",
            "municipio_ine": CARANAVI,
            "inicio": "2026-11-02",
            "resumen": "Regantes bloquean la carretera a Caranavi",
            "organizacion": organizacion,
            "lugar_texto": "Caranavi",
            "personas_estimadas": personas,
        }
        if evento == "ok"
        else None,
        "notas": [
            {
                "noticia_id": str(uuid.uuid4()),
                "fuente": "A",
                "titulo": "Bloqueo en Caranavi",
                "url": u,
                "publicada_at": None,
                "cita": "x",
                "estado": "activo",
            }
            for u in URLS
        ],  # fmt: skip
        "cobertura": 2,
        "caso_sugerido": caso
        and {"id": str(caso.id), "codigo": caso.codigo, "titulo": caso.titulo, "motivo": "m"},
    }


async def _propuesta(institucion, **kw) -> Propuesta:
    ok = kw.get("evento", "ok") == "ok"
    async with SessionLocal() as s:
        p = Propuesta(
            agente="medios", version_prompt="prompt_v1", objeto_tipo="evento_medios",
            objeto_id=uuid.uuid4(), contenido=_contenido(institucion, **kw),
            justificacion="r",
            estado=EstadoPropuesta.pendiente if ok else EstadoPropuesta.requiere_revision,
        )  # fmt: skip
        s.add(p)
        await s.commit()
        return p


async def _evento(institucion, caso=None, **kw) -> Evento:
    async with SessionLocal() as s:
        ev = Evento(
            **{
                "institucion_id": institucion.id, "caso_id": caso and caso.id,
                "tipo_evento_id": "bloqueo", "estado": "activo", "municipio_ine": CARANAVI,
                "fuentes": ["https://old.test/x", URLS[1]], "origen": Origen.manual,
            } | kw
        )  # fmt: skip
        s.add(ev)
        await s.commit()
        return ev


def _existente(ev) -> dict:
    return {"id": str(ev.id), "estado": ev.estado, "inicio": None,
            "caso_id": ev.caso_id and str(ev.caso_id)}  # fmt: skip


async def _caso(institucion, estado="recibido", municipio_ine=CARANAVI) -> Caso:
    async with SessionLocal() as s:
        caso = Caso(
            id=uuid.uuid4(), codigo=codigo_caso(), tipo_origen=TipoOrigen.pliego,
            titulo="Pliego de regantes", estado=estado, municipio_ine=municipio_ine,
            alcance=Alcance.municipal, institucion_propietaria_id=institucion.id,
            origen=Origen.manual,
        )  # fmt: skip
        s.add(caso)
        await s.commit()
        return caso


async def _escalera(institucion):
    async with SessionLocal() as s:
        mini = Cargo(nombre="Ministro", nivel="ministro", institucion_id=institucion.id,
                     activo=True, whatsapp="+59170000001", email="m@x.bo")  # fmt: skip
        s.add(mini)
        await s.flush()
        s.add(Cargo(nombre="Vice", nivel="viceministerio", institucion_id=institucion.id,
                    activo=True, superior_id=mini.id, por_defecto=True,
                    whatsapp="+59170000002", email="v@x.bo"))  # fmt: skip
        await s.commit()


async def _eventos(institucion, caso_id=None):
    async with SessionLocal() as s:
        q = select(Evento).where(Evento.institucion_id == institucion.id)
        if caso_id:
            q = q.where(Evento.caso_id == caso_id)
        return list(await s.scalars(q))


async def _analista(client, make_user):
    u = await make_user(Rol.analista)
    await login(client, u.email)
    return u


async def test_approve_links_suggested_case_and_escalates(client, institucion, make_user):
    await _escalera(institucion)
    caso = await _caso(institucion)
    p = await _propuesta(institucion, caso=caso)
    await _analista(client, make_user)
    r = await client.post(f"/api/propuestas/{p.id}/aprobar")
    assert r.status_code == 200 and r.json()["estado"] == "aprobada"
    (ev,) = await _eventos(institucion, caso.id)
    assert ev.fuentes == URLS and ev.origen == Origen.ia and ev.calidad.value == "validado"
    assert ev.municipio_ine == CARANAVI and ev.tipo_evento_id == "bloqueo"
    async with SessionLocal() as s:
        assert (await s.get(Caso, caso.id)).estado == "conflicto"
        esc = await s.scalar(select(Escalamiento).where(Escalamiento.caso_id == caso.id))
    assert esc.motivo == MotivoEscalamiento.evento_medios


async def test_approve_with_a_registered_fact_updates_that_event(client, institucion, make_user):
    await _escalera(institucion)
    caso = await _caso(institucion)
    ev = await _evento(institucion, caso, estado="anunciado")
    p = await _propuesta(institucion, caso=caso, evento_existente=_existente(ev))
    await _analista(client, make_user)
    assert (await client.post(f"/api/propuestas/{p.id}/aprobar")).status_code == 200
    (unico,) = await _eventos(institucion, caso.id)
    assert unico.id == ev.id and unico.estado.value == "activo"  # anunciado -> activo
    assert unico.fuentes == ["https://old.test/x", URLS[1], URLS[0]]  # appended, no repeats
    async with SessionLocal() as s:
        assert await s.scalar(select(Escalamiento).where(Escalamiento.caso_id == caso.id)) is None
        assert (await s.get(Caso, caso.id)).estado == "recibido"  # no case effects


async def test_lifted_note_lifts_the_registered_blockade(client, institucion, make_user):
    ev = await _evento(institucion)
    p = await _propuesta(institucion, evento_existente=_existente(ev))
    async with SessionLocal() as s:
        fila = await s.get(Propuesta, p.id)
        evento = {**fila.contenido["evento"], "estado": "levantado"}
        fila.contenido = {**fila.contenido, "evento": evento}
        await s.commit()
    await _analista(client, make_user)
    assert (await client.post(f"/api/propuestas/{p.id}/aprobar")).status_code == 200
    (unico,) = await _eventos(institucion)
    assert unico.estado.value == "levantado" and unico.fin is not None


async def test_hecho_distinto_registers_a_new_event(client, institucion, make_user):
    ev = await _evento(institucion)
    p = await _propuesta(institucion, evento_existente=_existente(ev))
    await _analista(client, make_user)
    r = await client.post(
        f"/api/propuestas/{p.id}/corregir",
        json={"correccion": {"hecho_distinto": True}, "motivo": "es otro bloqueo"},
    )
    assert r.status_code == 200
    assert len(await _eventos(institucion)) == 2


async def test_registered_fact_refuses_a_case_change_and_a_new_type_is_a_new_fact(
    client, institucion, make_user
):
    ev = await _evento(institucion)
    p = await _propuesta(institucion, evento_existente=_existente(ev))
    await _analista(client, make_user)
    url = f"/api/propuestas/{p.id}/corregir"
    r = await client.post(url, json={"correccion": {"crear_caso": True}, "motivo": "caso"})
    assert r.status_code == 422 and "hecho distinto" in r.json()["detail"]
    r = await client.post(url, json={"correccion": {"tipo_evento": "marcha"}, "motivo": "otro"})
    assert r.status_code == 200 and len(await _eventos(institucion)) == 2


async def test_fact_registered_after_the_proposal_is_still_updated(client, institucion, make_user):
    await _escalera(institucion)
    caso = await _caso(institucion)
    p = await _propuesta(institucion, caso=caso)  # born before anyone typed the event
    ev = await _evento(institucion, caso)
    await _analista(client, make_user)
    ctx = (await client.get(f"/api/propuestas/{p.id}")).json()["contexto"]
    assert ctx["evento_existente"]["id"] == str(ev.id)  # computed live for the inbox
    assert (await client.post(f"/api/propuestas/{p.id}/aprobar")).status_code == 200
    (unico,) = await _eventos(institucion, caso.id)
    assert unico.id == ev.id and URLS[0] in unico.fuentes
    async with SessionLocal() as s:
        assert await s.scalar(select(Escalamiento).where(Escalamiento.caso_id == caso.id)) is None


async def test_merged_registered_event_updates_the_surviving_one(client, institucion, make_user):
    sobrevive = await _evento(institucion)
    absorbido = await _evento(institucion, fusionado_en_id=sobrevive.id)
    p = await _propuesta(institucion, evento_existente=_existente(absorbido))
    await _analista(client, make_user)
    assert (await client.post(f"/api/propuestas/{p.id}/aprobar")).status_code == 200
    eventos = {e.id: e for e in await _eventos(institucion)}
    assert set(eventos) == {sobrevive.id, absorbido.id}  # no new event
    assert URLS[0] in eventos[sobrevive.id].fuentes
    assert URLS[0] not in eventos[absorbido.id].fuentes


async def test_stored_fact_lifted_long_ago_is_a_new_fact(client, institucion, make_user):
    viejo = await _evento(institucion, estado="levantado", fin=ahora() - timedelta(days=5))
    p = await _propuesta(institucion, evento_existente=_existente(viejo))  # stale link
    await _analista(client, make_user)
    ctx = (await client.get(f"/api/propuestas/{p.id}")).json()["contexto"]
    assert ctx["evento_existente"] is None  # the screen shows no "Ya registrado"
    assert (await client.post(f"/api/propuestas/{p.id}/aprobar")).status_code == 200
    eventos = await _eventos(institucion)
    assert len(eventos) == 2  # approval matches the screen: a new event
    assert URLS[0] not in next(e for e in eventos if e.id == viejo.id).fuentes


async def test_approve_without_case_makes_a_loose_event(client, institucion, make_user):
    p = await _propuesta(institucion)
    u = await _analista(client, make_user)
    assert (await client.post(f"/api/propuestas/{p.id}/aprobar")).status_code == 200
    (ev,) = await _eventos(institucion)
    assert ev.caso_id is None and ev.institucion_id == institucion.id and ev.fuentes == URLS
    async with SessionLocal() as s:
        creada = await s.scalar(
            select(Auditoria).where(Auditoria.objeto_id == str(ev.id), Auditoria.usuario_id == u.id)
        )
    assert creada is not None


async def test_correction_changes_type_place_and_case(client, institucion, make_user):
    sugerido, otro = await _caso(institucion), await _caso(institucion, municipio_ine=CARACOLLO)
    p = await _propuesta(institucion, caso=sugerido)
    await _analista(client, make_user)
    corr = {"tipo_evento": "marcha", "estado": "anunciado", "municipio_ine": CARACOLLO,
            "caso_id": str(otro.id)}  # fmt: skip
    r = await client.post(
        f"/api/propuestas/{p.id}/corregir", json={"correccion": corr, "motivo": "otro lugar"}
    )
    assert r.status_code == 200 and r.json()["estado"] == "corregida"
    assert await _eventos(institucion, sugerido.id) == []
    (ev,) = await _eventos(institucion, otro.id)
    assert (ev.tipo_evento_id, ev.estado.value, ev.municipio_ine) == (
        "marcha", "anunciado", CARACOLLO,
    )  # fmt: skip


async def test_correction_with_null_case_unlinks_suggestion(client, institucion, make_user):
    sugerido = await _caso(institucion)
    p = await _propuesta(institucion, caso=sugerido)
    await _analista(client, make_user)
    r = await client.post(
        f"/api/propuestas/{p.id}/corregir",
        json={"correccion": {"caso_id": None}, "motivo": "no es ese caso"},
    )
    assert r.status_code == 200
    assert await _eventos(institucion, sugerido.id) == []
    assert len(await _eventos(institucion)) == 1


async def test_case_of_another_institution_is_refused(client, institucion, make_user):
    async with SessionLocal() as s:
        otra = Entidad(nombre=f"Otra {uuid.uuid4().hex[:6]}", nivel=Alcance.nacional,
                       origen=Origen.manual)  # fmt: skip
        s.add(otra)
        await s.commit()
    ajeno = await _caso(otra)
    p = await _propuesta(institucion)
    await _analista(client, make_user)
    r = await client.post(
        f"/api/propuestas/{p.id}/corregir",
        json={"correccion": {"caso_id": str(ajeno.id)}, "motivo": "probando"},
    )
    assert r.status_code == 422
    assert await _eventos(institucion) == []


async def test_crear_caso_opens_a_conflict_with_the_known_organization(
    client, institucion, make_user
):
    sigla = uuid.uuid4().hex[:6].upper()
    async with SessionLocal() as s:
        org = Organizacion(nombre_normalizado=f"Federación Única {sigla}", sigla=sigla,
                           origen=Origen.manual)  # fmt: skip
        s.add(org)
        await s.commit()
    p = await _propuesta(institucion, organizacion=f"FEDERACION UNICA {sigla.lower()}")
    await _analista(client, make_user)
    r = await client.post(
        f"/api/propuestas/{p.id}/corregir",
        json={"correccion": {"crear_caso": True}, "motivo": "caso nuevo"},
    )
    assert r.status_code == 200, r.text
    async with SessionLocal() as s:
        caso = await s.scalar(
            select(Caso).where(
                Caso.institucion_propietaria_id == institucion.id,
                Caso.titulo == "Regantes bloquean la carretera a Caranavi",
            )
        )
        actores = list(await s.scalars(select(CasoActor).where(CasoActor.caso_id == caso.id)))
    assert caso.tipo_origen == TipoOrigen.conflicto and caso.estado == "conflicto"
    assert caso.municipio_ine == CARANAVI and caso.origen == Origen.ia
    assert caso.calidad.value == "validado"
    assert [a.organizacion_id for a in actores] == [org.id]
    (ev,) = await _eventos(institucion, caso.id)
    assert ev.origen == Origen.ia


async def test_crear_caso_never_creates_organizations(client, institucion, make_user):
    p = await _propuesta(institucion, organizacion=f"Grupo {uuid.uuid4().hex}")
    await _analista(client, make_user)
    r = await client.post(
        f"/api/propuestas/{p.id}/corregir",
        json={"correccion": {"crear_caso": True}, "motivo": "caso nuevo"},
    )
    assert r.status_code == 200
    async with SessionLocal() as s:
        caso = await s.scalar(select(Caso).where(Caso.institucion_propietaria_id == institucion.id))
        assert list(await s.scalars(select(CasoActor).where(CasoActor.caso_id == caso.id))) == []


async def test_failed_extraction_only_rejects_or_full_correction(client, institucion, make_user):
    p = await _propuesta(institucion, evento=None)
    await _analista(client, make_user)
    r = await client.post(f"/api/propuestas/{p.id}/aprobar")
    assert r.status_code == 422 and "rechace" in r.json()["detail"].lower()
    r = await client.post(
        f"/api/propuestas/{p.id}/corregir",
        json={"correccion": {"tipo_evento": "bloqueo", "estado": "activo"}, "motivo": "faltan"},
    )
    assert r.status_code == 422  # no place and no case
    assert await _eventos(institucion) == []
    r = await client.post(
        f"/api/propuestas/{p.id}/corregir",
        json={
            "correccion": {"tipo_evento": "bloqueo", "estado": "activo", "municipio_ine": CARANAVI},
            "motivo": "lo completé a mano",
        },
    )
    assert r.status_code == 200
    (ev,) = await _eventos(institucion)
    assert ev.municipio_ine == CARANAVI and ev.fuentes == URLS
    q = await _propuesta(institucion, evento=None)
    assert (await client.post(f"/api/propuestas/{q.id}/rechazar", json={})).status_code == 200


async def test_inbox_and_detail_are_scoped_by_institution(client, institucion, make_user):
    p = await _propuesta(institucion)
    await _analista(client, make_user)
    lista = (await client.get("/api/propuestas?tipo=evento_medios&limit=200")).json()
    fila = next(i for i in lista["items"] if i["id"] == str(p.id))
    assert fila["resumen"] == "Regantes bloquean la carretera a Caranavi"
    async with SessionLocal() as s:
        otra = Entidad(nombre=f"Otra {uuid.uuid4().hex[:6]}", nivel=Alcance.nacional,
                       origen=Origen.manual)  # fmt: skip
        s.add(otra)
        await s.commit()
    ajeno = await make_user(Rol.analista, institucion_id=otra.id)
    await login(client, ajeno.email)
    lista = (await client.get("/api/propuestas?tipo=evento_medios&limit=200")).json()
    assert str(p.id) not in [i["id"] for i in lista["items"]]
    assert (await client.get(f"/api/propuestas/{p.id}")).status_code == 404
    assert (await client.post(f"/api/propuestas/{p.id}/aprobar")).status_code == 404


async def test_detail_context_has_notes_case_and_municipio(client, institucion, make_user):
    caso = await _caso(institucion)
    p = await _propuesta(institucion, caso=caso)
    await _analista(client, make_user)
    r = (await client.get(f"/api/propuestas/{p.id}")).json()
    ctx = r["contexto"]
    assert [n["url"] for n in ctx["notas"]] == URLS
    assert ctx["caso_sugerido"]["id"] == str(caso.id)
    assert ctx["caso_sugerido"]["codigo"] == caso.codigo and ctx["caso_sugerido"]["motivo"] == "m"
    assert ctx["municipio"] == "Caranavi"


async def _fuente(**extra) -> FuenteMedio:
    host = f"q{uuid.uuid4().hex[:8]}.test"
    async with SessionLocal() as s:
        f = FuenteMedio(nombre=host, url_base=f"https://{host}", estrategia="rss",
                        url_listado=f"https://{host}/feed", **extra)  # fmt: skip
        s.add(f)
        await s.commit()
        return f


async def test_fuentes_api_is_admin_only_and_audited(client, make_user, duena):
    f = await _fuente()
    analista = await make_user(Rol.analista)
    await login(client, analista.email)
    assert (await client.get("/api/medios/fuentes")).status_code == 403
    assert (
        await client.patch(f"/api/medios/fuentes/{f.id}", json={"activa": False})
    ).status_code == 403
    admin = await make_user(Rol.admin)
    await login(client, admin.email)
    fila = next(x for x in (await client.get("/api/medios/fuentes")).json() if x["id"] == str(f.id))
    assert fila["nombre"] == f.nombre and fila["activa"] is True and fila["ultimo_error"] is None
    r = await client.patch(f"/api/medios/fuentes/{f.id}", json={"activa": False})
    assert r.status_code == 200 and r.json()["activa"] is False
    async with SessionLocal() as s:
        assert (await s.get(FuenteMedio, f.id)).activa is False
        a = await s.scalar(
            select(Auditoria).where(
                Auditoria.objeto_id == str(f.id), Auditoria.usuario_id == admin.id,
                Auditoria.accion == "actualizar",
            )
        )  # fmt: skip
    assert a is not None
    assert (
        await client.patch(f"/api/medios/fuentes/{uuid.uuid4()}", json={"activa": True})
    ).status_code == 404


async def _noticia(fuente, estado=EstadoNoticia.nueva, hace=timedelta(0), cuerpo="texto"):
    async with SessionLocal() as s:
        n = Noticia(fuente_id=fuente.id, url=f"{fuente.url_base}/{uuid.uuid4().hex}",
                    titulo="t", cuerpo=cuerpo, estado=estado,
                    created_at=ahora() - hace)  # fmt: skip
        s.add(n)
        await s.commit()
        return n


async def test_calidad_medios_counts(client, make_user, duena):
    await login(client, (await make_user(Rol.analista)).email)
    antes = (await client.get("/api/calidad/medios")).json()
    sana, rota, muda = await _fuente(), await _fuente(ultimo_error="HTTP 404"), await _fuente()
    await _noticia(sana)
    await _noticia(sana, EstadoNoticia.detectada)
    await _noticia(sana, EstadoNoticia.otro_ministerio)
    await _noticia(muda, hace=timedelta(days=3))
    despues = (await client.get("/api/calidad/medios")).json()
    assert despues["activas"] - antes["activas"] == 3
    assert despues["con_error"] - antes["con_error"] == 1
    assert despues["sin_notas_24h"] - antes["sin_notas_24h"] == 1  # muda; rota counts as error
    assert despues["notas_hoy"] - antes["notas_hoy"] == 3
    assert despues["detectadas_hoy"] - antes["detectadas_hoy"] == 1
    assert despues["otro_ministerio_hoy"] - antes["otro_ministerio_hoy"] == 1
    problema = next(x for x in despues["fuentes_con_problema"] if x["id"] == str(rota.id))
    assert problema["nombre"] == rota.nombre and problema["ultimo_error"] == "HTTP 404"
    assert problema["ultima_lectura"] is None
    assert problema["motivo"] == "error"  # error wins over silence
    mudo = next(x for x in despues["fuentes_con_problema"] if x["id"] == str(muda.id))
    assert mudo["motivo"] == "sin_notas" and mudo["ultimo_error"] is None
    assert str(sana.id) not in {x["id"] for x in despues["fuentes_con_problema"]}
    assert set(despues) == {
        "activas", "con_error", "sin_notas_24h", "notas_hoy", "detectadas_hoy",
        "otro_ministerio_hoy", "fuentes_con_problema", "en_espera", "vencidas_hoy",
        "sin_presupuesto", "activo",  # B5-55: whether the monitor is switched on
    }  # fmt: skip


async def test_calidad_medios_follows_the_validar_guard(client, make_user):
    await login(client, (await make_user(Rol.consulta)).email)
    assert (await client.get("/api/calidad/medios")).status_code == 403


async def test_cleanup_nulls_old_filtered_bodies_only():
    f = await _fuente()
    vieja = await _noticia(f, EstadoNoticia.descartada_filtro, timedelta(days=31))
    reciente = await _noticia(f, EstadoNoticia.descartada_filtro, timedelta(days=5))
    detectada = await _noticia(f, EstadoNoticia.detectada, timedelta(days=60))
    async with SessionLocal() as s:
        assert await medios.limpiar(s, ahora()) >= 1
        await s.commit()
    async with SessionLocal() as s:
        assert (await s.get(Noticia, vieja.id)).cuerpo is None
        assert (await s.get(Noticia, reciente.id)).cuerpo == "texto"
        assert (await s.get(Noticia, detectada.id)).cuerpo == "texto"
        a = await s.scalars(
            select(Auditoria).where(
                Auditoria.objeto_tipo == "noticia", Auditoria.accion == "limpiar"
            )
        )
        assert any(str(vieja.id) in str(x.despues) for x in a)


def test_beat_runs_the_cleanup_daily_at_0430():
    e = celery_app.conf.beat_schedule["medios-limpiar"]
    assert e["task"] == "medios.limpiar"
    assert e["schedule"].hour == {4} and e["schedule"].minute == {30}


async def test_correction_with_explicit_closed_case_is_refused(client, institucion, make_user):
    cerrado = await _caso(institucion, estado="cerrado")
    p = await _propuesta(institucion)
    await _analista(client, make_user)
    r = await client.post(
        f"/api/propuestas/{p.id}/corregir",
        json={"correccion": {"caso_id": str(cerrado.id)}, "motivo": "ese caso"},
    )
    assert r.status_code == 422 and r.json()["detail"] == "El caso está cerrado."
    assert await _eventos(institucion) == []


async def test_stale_closed_suggestion_leaves_the_event_loose(client, institucion, make_user):
    cerrado = await _caso(institucion, estado="cerrado")
    p = await _propuesta(institucion, caso=cerrado)
    await _analista(client, make_user)
    assert (await client.post(f"/api/propuestas/{p.id}/aprobar")).status_code == 200
    (ev,) = await _eventos(institucion)
    assert ev.caso_id is None


async def test_double_approval_is_409(client, institucion, make_user):
    p = await _propuesta(institucion)
    await _analista(client, make_user)
    assert (await client.post(f"/api/propuestas/{p.id}/aprobar")).status_code == 200
    assert (await client.post(f"/api/propuestas/{p.id}/aprobar")).status_code == 409
    assert len(await _eventos(institucion)) == 1


@pytest.mark.parametrize("campo", ["tipo_evento", "estado"])
async def test_explicit_null_in_correction_is_refused(client, institucion, make_user, campo):
    p = await _propuesta(institucion)
    await _analista(client, make_user)
    r = await client.post(
        f"/api/propuestas/{p.id}/corregir", json={"correccion": {campo: None}, "motivo": "nulo"}
    )
    assert r.status_code == 422
    assert await _eventos(institucion) == []


async def test_long_first_url_never_breaks_the_event(client, institucion, make_user):
    p = await _propuesta(institucion)
    largo = "https://a.test/" + "x" * 600
    async with SessionLocal() as s:
        fila = await s.get(Propuesta, p.id)
        c = dict(fila.contenido)
        c["notas"] = [{**c["notas"][0], "url": largo}, c["notas"][1]]
        fila.contenido = c
        await s.commit()
    await _analista(client, make_user)
    assert (await client.post(f"/api/propuestas/{p.id}/aprobar")).status_code == 200
    (ev,) = await _eventos(institucion)
    assert ev.fuentes == [largo, URLS[1]]


async def test_crear_caso_with_invalid_type_leaves_no_case(client, institucion, make_user):
    p = await _propuesta(institucion)
    await _analista(client, make_user)
    r = await client.post(
        f"/api/propuestas/{p.id}/corregir",
        json={"correccion": {"crear_caso": True, "tipo_evento": "inventado"}, "motivo": "x"},
    )
    assert r.status_code == 422
    async with SessionLocal() as s:
        assert (
            await s.scalar(select(Caso).where(Caso.institucion_propietaria_id == institucion.id))
        ) is None
    assert await _eventos(institucion) == []


async def test_calidad_today_counts_only_active_sources_and_follows_la_paz_day():
    from datetime import datetime

    from app.core.dates import LA_PAZ

    f = await _fuente()
    inactiva = await _fuente(activa=False)
    creada = datetime(2026, 3, 10, 23, 58, tzinfo=LA_PAZ)
    for fuente in (f, inactiva):
        async with SessionLocal() as s:
            s.add(Noticia(fuente_id=fuente.id, url=f"{fuente.url_base}/{uuid.uuid4().hex}",
                          titulo="t", estado=EstadoNoticia.detectada,
                          created_at=creada))  # fmt: skip
            await s.commit()

    async def hoy(cuando):
        async with SessionLocal() as s:
            r = await medios.estado_fuentes(s, cuando)
            return r["notas_hoy"], r["detectadas_hoy"]

    dentro = await hoy(datetime(2026, 3, 10, 23, 59, tzinfo=LA_PAZ))
    fuera = await hoy(datetime(2026, 3, 11, 0, 1, tzinfo=LA_PAZ))
    assert dentro == (fuera[0] + 1, fuera[1] + 1)  # the inactive source's note is not counted


async def test_fuentes_api_is_the_owner_institutions_only(client, make_user, duena):
    f = await _fuente()
    async with SessionLocal() as s:
        otra = Entidad(nombre=f"Otra {uuid.uuid4().hex[:6]}", nivel=Alcance.nacional,
                       origen=Origen.manual)  # fmt: skip
        s.add(otra)
        await s.commit()
    await login(client, (await make_user(Rol.admin, institucion_id=otra.id)).email)
    assert (await client.get("/api/medios/fuentes")).status_code == 404
    r = await client.patch(f"/api/medios/fuentes/{f.id}", json={"activa": False})
    assert r.status_code == 404


async def test_source_whose_articles_all_fail_extraction_is_silent(client, make_user, duena):
    f = await _fuente()
    await _noticia(f, EstadoNoticia.error_extraccion)
    await login(client, (await make_user(Rol.analista)).email)
    r = (await client.get("/api/calidad/medios")).json()
    fila = next(x for x in r["fuentes_con_problema"] if x["id"] == str(f.id))
    assert fila["motivo"] == "sin_notas"


async def test_calidad_uses_the_reading_columns(client, make_user, duena):
    ayer = ahora() - timedelta(days=2)
    f = await _fuente(ultimo_error="HTTP 500", ultima_lectura=ayer, notas_ultima_lectura=0)
    await login(client, (await make_user(Rol.analista)).email)
    r = (await client.get("/api/calidad/medios")).json()
    fila = next(x for x in r["fuentes_con_problema"] if x["id"] == str(f.id))
    assert fila["ultima_lectura"] == ayer.isoformat()
    admin = await make_user(Rol.admin)
    await login(client, admin.email)
    fila = next(x for x in (await client.get("/api/medios/fuentes")).json() if x["id"] == str(f.id))
    assert fila["ultima_lectura"] == ayer.isoformat() and fila["notas_ultima_lectura"] == 0


async def test_cleanup_goes_in_batches(monkeypatch):
    monkeypatch.setattr(medios, "LOTE_LIMPIEZA", 2)
    f = await _fuente()
    viejas = [
        await _noticia(f, EstadoNoticia.descartada_filtro, timedelta(days=40)) for _ in range(5)
    ]
    async with SessionLocal() as s:
        assert await medios.limpiar(s, ahora()) >= 5
        await s.commit()
    async with SessionLocal() as s:
        for n in viejas:
            assert (await s.get(Noticia, n.id)).cuerpo is None
        filas = list(
            await s.scalars(
                select(Auditoria).where(
                    Auditoria.objeto_tipo == "noticia", Auditoria.accion == "limpiar"
                )
            )
        )
    ids = {str(n.id) for n in viejas}
    assert sum(1 for a in filas if ids & set(a.despues["ids"])) >= 3


async def test_other_ministry_blockade_is_out_of_the_inbox_but_reachable_and_approvable(
    client, institucion, make_user
):
    await _analista(client, make_user)
    propia = await _propuesta(institucion)
    fuera = await _propuesta(institucion, fuera_competencia=True, ministerio="educacion")
    for url in ("/api/propuestas?tipo=evento_medios&limit=200",
                "/api/propuestas?tipo=evento_medios&por_revisar=true&limit=200"):  # fmt: skip
        r = (await client.get(url)).json()
        ids = {i["id"] for i in r["items"]}
        assert str(propia.id) in ids and str(fuera.id) not in ids
    por_tipo = (await client.get("/api/propuestas?por_revisar=true")).json()["por_tipo"]
    total = por_tipo.get("evento_medios", 0)
    await _propuesta(institucion, fuera_competencia=True, ministerio=None)
    por_tipo = (await client.get("/api/propuestas?por_revisar=true")).json()["por_tipo"]
    assert por_tipo.get("evento_medios", 0) == total  # the badge ignores them too
    assert (await client.get(f"/api/propuestas/{fuera.id}")).status_code == 200
    assert (await client.post(f"/api/propuestas/{fuera.id}/aprobar")).status_code == 200


async def test_approved_event_keeps_people_estimate(client, institucion, make_user):
    p = await _propuesta(institucion, personas=250)
    await _analista(client, make_user)
    assert (await client.post(f"/api/propuestas/{p.id}/aprobar")).status_code == 200
    (ev,) = await _eventos(institucion)
    assert ev.personas_estimadas == 250
