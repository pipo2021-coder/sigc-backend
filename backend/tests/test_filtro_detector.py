import uuid

import pytest
from sqlalchemy import delete, func, select
from sqlalchemy.exc import IntegrityError

from app.core.config import settings
from app.core.dates import hoy_la_paz
from app.core.db import SessionLocal
from app.models import Auditoria, Caso, CasoHdr, Entidad, Propuesta
from app.models.aprendizaje import Configuracion
from app.models.base import Alcance, Origen, Rol
from app.models.caso import TipoOrigen
from app.models.propuesta import EstadoPropuesta
from app.models.staging import StagingCodiceDocumento
from app.services import aprobacion_automatica, filtro_detector
from app.services.carga_simat import CargaError
from app.services.propuestas import RevisionError, aprobar_lote, revisar
from tests.conftest import codigo_caso

INTENTAR = aprobacion_automatica.intentar  # the real one, before the marker switches it off


@pytest.fixture(autouse=True)
async def _limpio():
    async def borrar():
        async with SessionLocal() as s:
            await s.execute(
                delete(Configuracion).where(Configuracion.clave.like("detector_palabras%"))
            )
            await s.execute(delete(Propuesta).where(Propuesta.objeto_tipo == "filtro_detector"))
            await s.commit()

    await borrar()
    yield
    await borrar()


async def _ruido(referencia, n=1):
    """Documents of no case: not pliegos."""
    async with SessionLocal() as s:
        for _ in range(n):
            s.add(StagingCodiceDocumento(archivo="codice2", id_fuente=uuid.uuid4().hex,
                                         hash_registro="h",
                                         payload={"nur": f"R-{uuid.uuid4().hex}",
                                                  "referencia": referencia}))  # fmt: skip
        await s.commit()


async def _perdidos(institucion, referencia, n=3):
    for _ in range(n):
        await _perdido(institucion, referencia)


async def _perdido(institucion, referencia):
    """A manual case whose only HDR document the keyword filter drops."""
    nur = f"NUR-{uuid.uuid4().hex[:8]}"
    async with SessionLocal() as s:
        c = Caso(
            id=uuid.uuid4(), codigo=codigo_caso(), tipo_origen=TipoOrigen.pliego, titulo="x",
            estado="acuerdo", alcance=Alcance.departamental, origen=Origen.manual,
            institucion_propietaria_id=institucion.id,
        )  # fmt: skip
        s.add(c)
        await s.flush()
        s.add(CasoHdr(caso_id=c.id, fuente="codice2", nur=nur, origen="manual"))
        s.add(StagingCodiceDocumento(archivo="codice2", id_fuente=uuid.uuid4().hex,
                                     hash_registro="h",
                                     payload={"nur": nur, "referencia": referencia}))  # fmt: skip
        await s.commit()


@pytest.fixture
def ministerio(institucion, monkeypatch):
    monkeypatch.setattr(settings, "admin_institucion", institucion.nombre)
    return institucion


async def _sugeridas():
    async with SessionLocal() as s:
        return dict(await filtro_detector.sugerir(s))


async def _proponer():
    async with SessionLocal() as s:
        return await filtro_detector.proponer(s)


async def _config():
    async with SessionLocal() as s:
        return await s.scalar(
            select(Configuracion.valor).where(Configuracion.clave == "detector_palabras")
        )


async def test_db_list_overrides_env():
    async with SessionLocal() as s:
        assert await filtro_detector.palabras_activas(s) == settings.detector_palabras.split(",")
        s.add(Configuracion(clave="detector_palabras", valor="uno,dos"))
        await s.commit()
        assert await filtro_detector.palabras_activas(s) == ["uno", "dos"]


async def test_blank_db_value_falls_back_to_env():
    async with SessionLocal() as s:
        s.add(Configuracion(clave="detector_palabras", valor=" , "))
        await s.commit()
        assert await filtro_detector.palabras_activas(s) == settings.detector_palabras.split(",")


async def test_suggests_words_from_missed_pliegos(ministerio):
    await _perdidos(ministerio, "Solicitud kiwichada sobre")
    s = await _sugeridas()
    assert s.get("kiwicha") == 3 and "sobre" not in s


async def test_needs_three_missed_pliegos(ministerio):
    await _perdidos(ministerio, "Solicitud kiwichada", n=2)
    assert "kiwicha" not in await _sugeridas()


async def test_punctuation_does_not_hide_words(ministerio):
    await _perdidos(ministerio, "(Asunto: kiwichada.)")
    assert "kiwicha" in await _sugeridas()


async def test_generic_stems_are_never_suggested(ministerio):
    await _perdidos(ministerio, "Solicitamos proyectos contrarios")
    s = await _sugeridas()
    assert not {"solici", "proyect", "contrar"} & set(s)  # stems of 7 chars or the whole word


async def test_active_words_and_their_stems_are_excluded(ministerio):
    async with SessionLocal() as db:
        db.add(Configuracion(clave="detector_palabras", valor="zapallos"))
        await db.commit()
    await _perdidos(ministerio, "zapallo kiwichada")  # the stem is inside an active word
    s = await _sugeridas()
    assert "zapallo" not in s and "kiwicha" in s


async def test_stem_common_in_other_documents_is_dropped_or_ranked_last(ministerio):
    await _perdidos(ministerio, "ordinaria kiwichada tamarindo")
    await _ruido("tamarindo diario", n=16)  # noise above 5x its 3 misses
    await _ruido("kiwichada", n=1)
    s = await _sugeridas()
    assert "tamarin" not in s and "kiwicha" in s


async def test_ties_prefer_fewer_non_pliego_hits(ministerio):
    await _perdidos(ministerio, "zanahoria zapallos")
    await _ruido("zapallos", n=4)
    orden = [w for w, _ in await _sugeridas_lista()]
    assert orden.index("zanahor") < orden.index("zapallo")


async def _sugeridas_lista():
    async with SessionLocal() as s:
        return await filtro_detector.sugerir(s)


async def test_single_pending_filter_proposal(ministerio):
    await _perdidos(ministerio, "Solicitud kiwichada sobre")
    assert (await _proponer()).objeto_tipo == "filtro_detector"
    assert await _proponer() is None


async def test_database_refuses_a_second_pending_proposal():
    async with SessionLocal() as s:
        for _ in range(2):
            s.add(Propuesta(agente="detector", objeto_tipo="filtro_detector", contenido={}))
        with pytest.raises(IntegrityError):
            await s.commit()


async def test_evidence_counts_distinct_pliegos(ministerio):
    await _perdidos(ministerio, "kiwichada zapallos", n=3)
    p = await _proponer()
    assert p.contenido["evidencia"] == 3  # not 3 per stem


@pytest.mark.usefixtures("sin_aplicacion_automatica")
async def test_only_admin_applies_filter(ministerio, make_user):
    await _perdidos(ministerio, "Solicitud kiwichada sobre")
    p = await _proponer()
    analista, admin = await make_user(), await make_user(Rol.admin)
    async with SessionLocal() as s:
        with pytest.raises(RevisionError) as e:
            await revisar(s, p.id, analista, EstadoPropuesta.aprobada)
        assert e.value.status_code == 403
    assert await _config() is None
    async with SessionLocal() as s:
        await revisar(s, p.id, admin, EstadoPropuesta.aprobada)
    async with SessionLocal() as s:
        palabras = (await _config()).split(",")
        assert "kiwicha" in palabras and "pliego" in palabras  # existing words stay
        assert len(palabras) == len(set(palabras))
        a = await s.scalar(  # this test's row: other tests' filters apply as the system
            select(Auditoria)
            .where(Auditoria.objeto_tipo == "filtro_detector")
            .order_by(Auditoria.fecha.desc())
            .limit(1)
        )
        assert a.usuario_id == admin.id and "kiwicha" in a.despues["palabras"]
        assert "kiwicha" not in a.antes["palabras"]


@pytest.mark.usefixtures("sin_aplicacion_automatica")
async def test_other_institution_cannot_see_or_apply(ministerio, make_user):
    await _perdidos(ministerio, "Solicitud kiwichada sobre")
    p = await _proponer()
    async with SessionLocal() as s:
        ajena = Entidad(nombre="Otra", nivel=Alcance.nacional, origen=Origen.manual)
        s.add(ajena)
        await s.commit()
    admin_ajeno = await make_user(Rol.admin, institucion_id=ajena.id)
    async with SessionLocal() as s:
        with pytest.raises(RevisionError) as e:
            await revisar(s, p.id, admin_ajeno, EstadoPropuesta.aprobada)
        assert e.value.status_code == 404
    assert await _config() is None


@pytest.mark.usefixtures("sin_aplicacion_automatica")
async def test_rejecting_leaves_configuration_untouched(ministerio, make_user):
    await _perdidos(ministerio, "Solicitud kiwichada sobre")
    p = await _proponer()
    admin = await make_user(Rol.admin)
    async with SessionLocal() as s:
        await revisar(s, p.id, admin, EstadoPropuesta.rechazada)
    assert await _config() is None


@pytest.mark.parametrize(
    "contenido",
    [{}, {"agregar": "kiwicha"}, {"agregar": []}, {"agregar": ["a,b"]}, {"agregar": ["ab"]},
     {"agregar": ["Kiwicha"]}, {"agregar": [1]}, {"agregar": ["kiwicha"] * 21},
     {"agregar": ["x" * 41]}, {"agregar": ["kiwi cha"]}],
)  # fmt: skip
async def test_invalid_content_is_422_not_500(contenido, make_user, ministerio):
    admin = await make_user(Rol.admin)
    async with SessionLocal() as s:
        p = Propuesta(agente="detector", objeto_tipo="filtro_detector", contenido=contenido)
        s.add(p)
        await s.commit()
    async with SessionLocal() as s:
        with pytest.raises(RevisionError) as e:
            await revisar(s, p.id, admin, EstadoPropuesta.aprobada)
        assert e.value.status_code == 422
    assert await _config() is None


@pytest.mark.usefixtures("sin_aplicacion_automatica")
async def test_batch_and_auto_approval_refuse_the_type(ministerio, make_user):
    await _perdidos(ministerio, "Solicitud kiwichada sobre")
    p = await _proponer()
    admin = await make_user(Rol.admin)
    r = await aprobar_lote(SessionLocal, [p.id], admin)
    assert r[0]["error"]["status"] == 422
    assert await _config() is None
    async with SessionLocal() as s:  # B5-59: the system never applies the filter by itself
        assert await INTENTAR(s, await s.get(Propuesta, p.id)) is False
    assert await _config() is None


async def _diario(monkeypatch, sugerir):
    from app.workers import etiquetas_tasks

    async def etiquetar(session):
        async with SessionLocal() as s2:  # a label-side effect that must survive
            s2.add(Auditoria(accion="marca", objeto_tipo="t7_diario"))
            await s2.commit()
        return {}

    monkeypatch.setattr("app.services.etiquetas.etiquetar_todo", etiquetar)
    monkeypatch.setattr(filtro_detector, "sugerir", sugerir)
    await etiquetas_tasks._diario()


@pytest.mark.usefixtures("sin_aplicacion_automatica")
async def test_daily_run_creates_at_most_one_pending_proposal(monkeypatch):
    async def sugerir(session):
        return [("kiwicha", 3)]

    await _diario(monkeypatch, sugerir)
    await _diario(monkeypatch, sugerir)
    async with SessionLocal() as s:
        n = await s.scalar(
            select(func.count())
            .select_from(Propuesta)
            .where(Propuesta.objeto_tipo == "filtro_detector")
        )
    assert n == 1


async def test_daily_suggestion_failure_is_logged_and_never_raises(monkeypatch):
    async def roto(session):
        raise RuntimeError("boom")

    await _diario(monkeypatch, roto)  # must not raise
    async with SessionLocal() as s:
        assert (
            await s.scalar(
                select(func.count())
                .select_from(Auditoria)
                .where(Auditoria.objeto_tipo == "t7_diario")
            )
            >= 1
        )


# --- Final review: reachable from Validación -----------------------------------------------------


@pytest.mark.usefixtures("sin_aplicacion_automatica")
async def test_admin_lists_opens_and_approves_through_the_inbox(client, make_user, ministerio):
    from tests.conftest import login

    await _perdidos(ministerio, "Solicitud kiwichada sobre")
    p = await _proponer()
    await login(client, (await make_user(Rol.admin)).email)
    lista = (await client.get("/api/propuestas", params={"tipo": "filtro_detector"})).json()
    assert [i["id"] for i in lista["items"]] == [str(p.id)]
    assert (await client.get("/api/propuestas")).json()["total"] >= 1
    d = (await client.get(f"/api/propuestas/{p.id}")).json()
    assert d["contenido"]["agregar"] == ["kiwicha"]
    assert d["contenido"]["por_palabra"] == {"kiwicha": 3}  # missed pliegos per word
    r = await client.post(
        f"/api/propuestas/{p.id}/corregir", json={"correccion": {"agregar": ["x"]}, "motivo": "no"}
    )
    assert r.status_code == 422
    r = await client.post(f"/api/propuestas/{p.id}/aprobar")
    assert r.status_code == 200, r.text
    assert "kiwicha" in (await _config()).split(",")


async def test_analyst_never_sees_the_filter_proposal(client, make_user, ministerio):
    from tests.conftest import login

    await _perdidos(ministerio, "Solicitud kiwichada sobre")
    p = await _proponer()
    await login(client, (await make_user(Rol.analista)).email)
    r = await client.get("/api/propuestas", params={"tipo": "filtro_detector"})
    assert r.status_code == 200 and r.json()["items"] == []
    assert str(p.id) not in {i["id"] for i in (await client.get("/api/propuestas")).json()["items"]}
    assert (await client.get(f"/api/propuestas/{p.id}")).status_code == 404


async def test_filter_suggestion_waits_for_the_administrator(ministerio):
    """B5-59 (ruling 12/11/2026): the daily suggestion is never applied by the system."""
    await _perdidos(ministerio, "Solicitud kiwichada sobre")
    p = await _proponer()
    assert p.estado == EstadoPropuesta.pendiente and not p.aprobada_por_sistema
    assert await _config() is None


# --- B5-59: who added each word, and the administrator takes one out ------------------------------


async def _aprobada_por(usuario, referencia="Solicitud kiwichada sobre"):
    """The filter after `usuario` applied a suggestion (the system did, before the ruling)."""
    p = await _proponer()
    async with SessionLocal() as s:
        p = await s.get(Propuesta, p.id)
        await filtro_detector.aplicar(s, p, usuario)
        p.estado = EstadoPropuesta.aprobada
        await s.commit()


async def _detalle():
    async with SessionLocal() as s:
        return {x["palabra"]: x for x in await filtro_detector.detalle(s)}


async def _descartar(palabra, admin):
    async with SessionLocal() as s:
        await filtro_detector.descartar(s, palabra, admin)
        await s.commit()


async def test_words_say_who_added_them_and_when(ministerio, make_user):
    await _perdidos(ministerio, "Solicitud kiwichada sobre")
    async with SessionLocal() as s:
        sistema = await aprobacion_automatica.usuario_sistema(s)
        await s.commit()
    await _aprobada_por(sistema)
    d = await _detalle()
    assert d["kiwicha"] == {
        "palabra": "kiwicha", "origen": "sistema", "fecha": hoy_la_paz().isoformat()
    }  # fmt: skip
    assert d["pliego"] == {"palabra": "pliego", "origen": "base", "fecha": None}
    await _descartar("kiwicha", await make_user(Rol.admin))
    await _perdidos(ministerio, "Solicitud zapallos sobre")
    await _aprobada_por(await make_user(Rol.admin))
    assert (await _detalle())["zapallo"]["origen"] == "administrador"


async def test_admin_takes_out_an_added_word_and_it_is_not_suggested_again(ministerio, make_user):
    await _perdidos(ministerio, "Solicitud kiwichada sobre")
    admin = await make_user(Rol.admin)
    await _aprobada_por(admin)
    await _descartar("kiwicha", admin)
    assert "kiwicha" not in (await _config()).split(",")
    assert "pliego" in (await _config()).split(",")
    assert "kiwicha" not in await _sugeridas()  # three missed pliegos still use it
    async with SessionLocal() as s:
        assert await filtro_detector.descartadas(s) == ["kiwicha"]
        a = await s.scalar(
            select(Auditoria)
            .where(Auditoria.objeto_tipo == "filtro_detector")
            .order_by(Auditoria.fecha.desc())
            .limit(1)
        )
        assert a.usuario_id == admin.id  # rule 5
        assert "kiwicha" in a.antes["palabras"] and "kiwicha" not in a.despues["palabras"]
        assert a.despues["descartadas"] == ["kiwicha"]


async def test_initial_word_is_not_taken_out(ministerio, make_user):
    admin = await make_user(Rol.admin)
    with pytest.raises(CargaError) as e:
        await _descartar("pliego", admin)
    assert e.value.status == 409
    with pytest.raises(CargaError) as e:
        await _descartar("Kiwi cha", admin)
    assert e.value.status == 422
    with pytest.raises(CargaError) as e:
        await _descartar("kiwicha", await make_user())
    assert e.value.status == 403
    assert await _config() is None


async def test_discarded_suggestion_is_skipped_on_approval(ministerio, make_user):
    await _perdidos(ministerio, "kiwichada zapallos")
    admin = await make_user(Rol.admin)
    p = await _proponer()
    assert set(p.contenido["agregar"]) == {"kiwicha", "zapallo"}
    await _descartar("zapallo", admin)  # never in the list: only out of the suggestions
    assert await _config() is None  # the list itself is untouched: still the env one
    async with SessionLocal() as s:
        await revisar(s, p.id, admin, EstadoPropuesta.aprobada)
    palabras = (await _config()).split(",")
    assert "kiwicha" in palabras and "zapallo" not in palabras


async def test_allowed_again_is_suggested_again(ministerio, make_user):
    await _perdidos(ministerio, "Solicitud kiwichada sobre")
    admin = await make_user(Rol.admin)
    await _descartar("kiwicha", admin)
    assert "kiwicha" not in await _sugeridas()
    async with SessionLocal() as s:
        await filtro_detector.permitir(s, "kiwicha", admin)
        await s.commit()
    assert "kiwicha" in await _sugeridas()


# --- Review round of B5-59 -----------------------------------------------------------------------


async def test_approving_only_discarded_words_says_so_and_writes_nothing(ministerio, make_user):
    await _perdidos(ministerio, "Solicitud kiwichada sobre")
    admin = await make_user(Rol.admin)
    p = await _proponer()
    for w in p.contenido["agregar"]:
        await _descartar(w, admin)

    async def filas():
        async with SessionLocal() as s:
            return await s.scalar(
                select(func.count())
                .select_from(Auditoria)
                .where(Auditoria.objeto_tipo == "filtro_detector")
            )

    antes = await filas()
    async with SessionLocal() as s:
        with pytest.raises(RevisionError) as e:
            await revisar(s, p.id, admin, EstadoPropuesta.aprobada)
    assert e.value.status_code == 409 and "ninguna palabra por agregar" in e.value.detail
    assert await filas() == antes and await _config() is None
    async with SessionLocal() as s:
        assert (await s.get(Propuesta, p.id)).estado == EstadoPropuesta.pendiente


async def test_two_administrators_changing_the_lists_at_once_lose_nothing(ministerio, make_user):
    import asyncio

    admin = await make_user(Rol.admin)

    async def descartar(palabra, antes, despues):
        await asyncio.sleep(antes)
        async with SessionLocal() as s:
            await filtro_detector.descartar(s, palabra, admin)
            await asyncio.sleep(despues)  # still inside the transaction
            await s.commit()

    await asyncio.gather(descartar("kiwicha", 0, 0.4), descartar("zapallo", 0.15, 0))
    async with SessionLocal() as s:
        assert sorted(await filtro_detector.descartadas(s)) == ["kiwicha", "zapallo"]
