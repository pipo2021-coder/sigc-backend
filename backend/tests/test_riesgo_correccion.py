"""Task R2: Corregir riesgo teaches the agent, "only if higher" after a person, implicit OK."""

from datetime import date, datetime, timedelta

from sqlalchemy import select

from app.core.dates import LA_PAZ, ahora
from app.core.db import SessionLocal
from app.models import (
    Auditoria,
    Caso,
    CasoActor,
    Conocimiento,
    Demanda,
    Entidad,
    Etiqueta,
    MuestraRevision,
    Organizacion,
    Propuesta,
)
from app.models.aprendizaje import FuenteEtiqueta
from app.models.base import Alcance, Origen, Rol
from app.models.caso import RolActor
from app.models.propuesta import EstadoPropuesta
from app.services import aprobacion_automatica as aa
from app.services import detalle_propuesta, etiquetas
from tests.conftest import login
from tests.test_riesgo_automatico import _riesgo
from tests.test_riesgo_caso import _caso

MOTIVO = "El bloqueo ya se levantó ayer."


async def _aplicada(caso, nivel="alto", numero=0.62) -> Propuesta:
    async with SessionLocal() as s:
        p = await _riesgo(s, caso, nivel, numero)
        assert await aa.intentar(s, p)
        await s.commit()
        return p


async def _corregir(client, caso, nivel, motivo=MOTIVO):
    return await client.patch(
        f"/api/casos/{caso.id}/riesgo-nivel", json={"nivel": nivel, "motivo": motivo}
    )


async def _etiqueta(s, p) -> Etiqueta | None:
    return await s.scalar(select(Etiqueta).where(Etiqueta.propuesta_id == p.id))


async def test_correct_risk_level_labels_current(client, institucion, make_user):
    analista = await make_user(Rol.analista)
    caso = await _caso(institucion)
    vieja = await _aplicada(caso, "medio", 0.45)  # replaced by the next one: never labelled
    actual = await _aplicada(caso, "alto", 0.62)
    await login(client, analista.email)
    assert (await _corregir(client, caso, "bajo", "corto")).status_code == 422
    assert (await _corregir(client, caso, "bajo", "x" * 501)).status_code == 422
    r = await _corregir(client, caso, "bajo")
    assert r.status_code == 200, r.text
    async with SessionLocal() as s:
        k = await s.get(Caso, caso.id)
        p = await s.get(Propuesta, actual.id)
        e = await _etiqueta(s, p)
        assert await _etiqueta(s, await s.get(Propuesta, vieja.id)) is None
        audit = await s.scalar(
            select(Auditoria).where(
                Auditoria.objeto_id == str(caso.id), Auditoria.accion == "corregir_riesgo"
            )
        )
    assert (k.riesgo_nivel_validado, k.riesgo_nivel, k.riesgo_estado) == (
        "bajo",
        "bajo",
        "validado",
    )
    assert (p.estado, p.correccion, p.motivo) == (
        EstadoPropuesta.corregida,
        {"nivel": "bajo"},
        MOTIVO,
    )
    assert (e.fuente, e.correcta) == (FuenteEtiqueta.analista, False)
    assert audit.usuario_id == analista.id and audit.despues["motivo"] == MOTIVO
    body = (await client.get(f"/api/casos/{caso.id}")).json()
    assert body["riesgo_aplicado_por_sistema"] is False  # now the analyst's level

    # A new evaluation at the same level or lower still applies, marked and always reviewed.
    async with SessionLocal() as s:
        q = await _riesgo(s, caso, "bajo", 0.2)
        assert await aa.intentar(s, q)
        assert q.aprobada_por_sistema and q.contenido["revision"] == ["no_sube"]
        assert await s.get(MuestraRevision, q.id) is not None
        await s.rollback()


async def test_same_level_correction_is_409(client, institucion, make_user):
    analista = await make_user(Rol.analista)
    caso = await _caso(institucion)
    await _aplicada(caso, "alto")
    await login(client, analista.email)
    assert (await _corregir(client, caso, "alto")).status_code == 409


async def test_correction_scope_and_roles(client, institucion, make_user):
    caso = await _caso(institucion)
    await _aplicada(caso, "alto")
    autoridad = await make_user(Rol.autoridad)
    await login(client, autoridad.email)
    assert (await _corregir(client, caso, "bajo")).status_code == 403
    async with SessionLocal() as s:  # an analyst of another institution does not see the case
        otra = Entidad(nombre="Otra institución", nivel=Alcance.nacional, origen=Origen.manual)
        s.add(otra)
        await s.commit()
    analista = await make_user(Rol.analista)
    async with SessionLocal() as s:
        u = await s.get(type(analista), analista.id)
        u.institucion_id = otra.id
        await s.commit()
    await login(client, analista.email)
    assert (await _corregir(client, caso, "bajo")).status_code == 404


async def test_agent_lower_risk_after_human_applies_and_is_sampled(client, institucion, make_user):
    analista = await make_user(Rol.analista)
    caso = await _caso(institucion)
    await _aplicada(caso, "medio", 0.45)
    await login(client, analista.email)
    assert (await _corregir(client, caso, "alto")).status_code == 200
    async with SessionLocal() as s:
        q = await _riesgo(s, caso, "medio", 0.45)
        assert await aa.intentar(s, q)
        assert q.aprobada_por_sistema and q.contenido["revision"] == ["no_sube"]
        assert await s.get(MuestraRevision, q.id) is not None
        k = await s.get(Caso, caso.id)
        assert (k.riesgo_nivel_validado, k.riesgo_propuesta_id) == ("medio", q.id)
        await s.rollback()


async def test_agent_higher_risk_after_human_applies(client, institucion, make_user):
    analista = await make_user(Rol.analista)
    caso = await _caso(institucion)
    await _aplicada(caso, "alto")
    await login(client, analista.email)
    assert (await _corregir(client, caso, "medio")).status_code == 200
    async with SessionLocal() as s:
        q = await _riesgo(s, caso, "alto", 0.62)
        assert await aa.intentar(s, q)
        k = await s.get(Caso, caso.id)
        assert (k.riesgo_nivel_validado, q.aprobada_por_sistema) == ("alto", True)
        # Now the level in force came from the system: a lower one applies again.
        r = await _riesgo(s, caso, "bajo", 0.2)
        assert await aa.intentar(s, r)
        await s.rollback()


VIERNES = datetime(2026, 10, 16, 12, tzinfo=LA_PAZ)  # + 7 business days = Tue 27/10
LUNES = datetime(2026, 10, 19, 12, tzinfo=LA_PAZ)  # only 6 business days by then


async def _revisada_el(p, cuando) -> None:
    async with SessionLocal() as s:
        (await s.get(Propuesta, p.id)).revisado_at = cuando
        await s.commit()


async def test_silence_is_not_a_right_answer(institucion, monkeypatch):
    """B5-65 (ruling 12/11/2026): an applied risk nobody touched in 7 business days used to be
    labelled right. Silence is no verdict: the daily run leaves it without a label."""
    monkeypatch.setattr(etiquetas, "hoy_la_paz", lambda: date(2026, 10, 27))
    p = await _aplicada(await _caso(institucion), "alto", 0.62)
    await _revisada_el(p, VIERNES)
    async with SessionLocal() as s:
        await etiquetas.etiquetar_todo(s)
        await s.commit()
    async with SessionLocal() as s:
        assert await _etiqueta(s, await s.get(Propuesta, p.id)) is None


async def test_no_sube_never_points_at_a_historical_evaluation(client, institucion, make_user):
    analista = await make_user(Rol.analista)
    caso = await _caso(institucion)
    aplicada = await _aplicada(caso, "medio", 0.45)
    await login(client, analista.email)
    assert (await _corregir(client, caso, "alto")).status_code == 200
    async with SessionLocal() as s:  # an imported evaluation, newer by every date
        await _riesgo(s, caso, "bajo", 0.2, historica=True, estado=EstadoPropuesta.aprobada,
                          aprobada_por_sistema=True,  # would lift no_sube if it were read
                          revisado_at=ahora() + timedelta(hours=1))  # fmt: skip
        k = await s.get(Caso, caso.id)
        k.riesgo_propuesta_id, k.riesgo_estado = aplicada.id, "validado"  # undo its reflection
        await s.commit()
    async with SessionLocal() as s:
        q = await _riesgo(s, caso, "medio", 0.45)
        assert await aa.intentar(s, q)
        assert q.contenido["revision"] == ["no_sube"]  # read against the person's, not h
        await s.rollback()


async def test_risk_detail_context_has_full_case(institucion):
    caso = await _caso(institucion)
    primera = await _aplicada(caso, "medio", 0.45)
    async with SessionLocal() as s:
        k = await s.get(Caso, caso.id)
        k.fase, k.fecha_inicio = "manifiesta", date(2026, 10, 1)
        org = Organizacion(nombre_normalizado="Federación del Valle", origen=Origen.manual)
        unidad = Entidad(nombre="Unidad de Riego", sigla="UR", nivel=Alcance.nacional,
                         origen=Origen.manual)  # fmt: skip
        s.add_all([org, unidad])
        await s.flush()
        s.add_all(
            [
                CasoActor(caso_id=caso.id, organizacion_id=org.id, rol=RolActor.demandante),
                Conocimiento(
                    tipo="organizacion", nombre=org.nombre_normalizado, clave="fed valle",
                    origen=Origen.ia, estado="investigado", alias=[], datos={}, fuentes=[],
                    campos_corregidos=[], intentos=1, confianza=0.9, resumen="Regantes.",
                    organizacion_id=org.id,
                ),
                Demanda(caso_id=caso.id, numero=1, texto="Riego", origen=Origen.manual,
                        entidad_responsable_id=unidad.id, plazo=date(2026, 12, 1)),
            ]
        )  # fmt: skip
        await s.commit()
    segunda = await _aplicada(caso, "alto", 0.62)
    async with SessionLocal() as s:
        p = await s.get(Propuesta, segunda.id)
        ctx = await detalle_propuesta.contexto(s, p, institucion.id)
        primera_ctx = await detalle_propuesta.contexto(
            s, await s.get(Propuesta, primera.id), institucion.id
        )
    c = ctx["caso_completo"]
    assert set(c) == {
        "codigo", "titulo", "tipo", "estado", "fase", "lugar", "fecha_inicio", "origen", "actor",
        "puntos", "riesgo_anterior", "aplicado_por_sistema", "evaluado_at", "confianza",
    }  # fmt: skip
    assert (c["codigo"], c["titulo"], c["tipo"], c["fase"]) == (
        caso.codigo, "Bloqueo", "pliego", "manifiesta",
    )  # fmt: skip
    assert c["fecha_inicio"] == "2026-10-01" and c["origen"] == "manual"
    assert c["actor"] == {
        "nombre": "Federación del Valle", "tipo": "organizacion", "resumen": "Regantes.",
        "confianza": 0.9,
    }  # fmt: skip
    assert c["puntos"] == [{"numero": 1, "texto": "Riego", "unidad": "UR", "plazo": "2026-12-01"}]
    assert (c["riesgo_anterior"], c["aplicado_por_sistema"]) == ("medio", True)
    assert c["evaluado_at"] == p.created_at.isoformat()
    assert primera_ctx["caso_completo"]["riesgo_anterior"] is None  # the first evaluation
