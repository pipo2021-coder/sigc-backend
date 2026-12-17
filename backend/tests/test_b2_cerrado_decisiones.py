"""B2-08 on the server: a decision by id on a proposal of a closed case, and the Compromisos
writes of one, answer 409 «El caso está cerrado.» and change nothing. A case in vigilancia is
not closed: it keeps working."""

import io
import uuid
from unittest.mock import patch

import pytest
from PIL import Image
from sqlalchemy import func, select, update

from app.core.config import settings
from app.core.db import SessionLocal
from app.models import (
    Auditoria,
    BorradorRespuesta,
    Caso,
    Compromiso,
    Demanda,
    Entidad,
    Etiqueta,
    MuestraRevision,
    Propuesta,
    Sector,
)
from app.models.base import Alcance, Origen, Rol
from app.models.propuesta import EstadoPropuesta
from app.services import aprobacion_automatica as aa
from app.services import reversion
from app.services.propuestas import validar_correccion
from tests.conftest import login
from tests.test_aprobacion_automatica import _caso as _caso_aa
from tests.test_aprobacion_automatica import _clasificacion, _clasificacion_aprobada, _riesgo
from tests.test_asignacion import _caso, _unidad
from tests.test_autonomia_detector import (  # noqa: F401 (fixtures)
    _auto,
    encendido,
    siempre_muestra,
    tipos_apagados,
)
from tests.test_carga_codice import _propuesta, duena, limpio  # noqa: F401 (fixtures)
from tests.test_derivacion import destinos  # noqa: F401 (fixture)

CERRADO = "El caso está cerrado."
MOTIVO = "Motivo suficientemente largo"
TASK = "app.agents.evaluador.tasks.revisar_borrador.delay"


async def _estado(caso_id, estado: str) -> None:
    async with SessionLocal() as s:  # a plain update: no audit row of its own
        await s.execute(update(Caso).where(Caso.id == caso_id).values(estado=estado))
        await s.commit()


async def _analista(client, make_user, **extra):
    u = await make_user(Rol.analista, **extra)
    await login(client, u.email)
    return u


async def _foto(caso_id, pid, usuario_id) -> tuple:
    """Everything a decision could touch: the case, its demands, the proposal, its sample, its
    labels and any audit row of the person."""
    async with SessionLocal() as s:
        c = await s.get(Caso, caso_id)
        p = await s.get(Propuesta, pid)
        m = await s.get(MuestraRevision, pid)
        etiquetas = select(func.count()).select_from(Etiqueta).where(Etiqueta.propuesta_id == pid)
        auditoria = select(func.count()).select_from(Auditoria)
        return (
            c and (c.estado, c.sector_id, c.fase, c.calidad),
            await s.scalar(select(func.count()).where(Demanda.caso_id == caso_id)),
            (p.estado, p.revisor_id, p.motivo),
            m and (m.revisada, m.acierto),
            await s.scalar(etiquetas),
            await s.scalar(auditoria.where(Auditoria.usuario_id == usuario_id)),
        )


DECISIONES = {
    "revertir": lambda pid: (f"/api/propuestas/{pid}/revertir", {"motivo": MOTIVO}),
    "muestra_bien": lambda pid: (f"/api/aprendizaje/muestra/{pid}", {"acierto": True}),
    "muestra_mal": lambda pid: (
        f"/api/aprendizaje/muestra/{pid}",
        {"acierto": False, "motivo": MOTIVO},
    ),
}


@pytest.mark.parametrize("decision", DECISIONES)
@pytest.mark.parametrize("estado", ["cerrado", "vigilancia"])
async def test_decisions_on_what_the_system_applied(client, make_user, duena, estado, decision):  # noqa: F811
    caso, p, *_ = await _clasificacion_aprobada(duena)  # applied and in the sample
    await _estado(caso.id, estado)
    u = await _analista(client, make_user)
    antes = await _foto(caso.id, p.id, u.id)
    ruta, cuerpo = DECISIONES[decision](p.id)
    r = await client.post(ruta, json=cuerpo)
    if estado == "cerrado":
        assert (r.status_code, r.json()["detail"]) == (409, CERRADO)
        assert await _foto(caso.id, p.id, u.id) == antes
    else:  # vigilancia is not closed: works as today
        assert r.status_code == 200, r.text
        assert await _foto(caso.id, p.id, u.id) != antes


@pytest.mark.parametrize("decision", DECISIONES)
async def test_another_institution_still_gets_404(client, make_user, duena, decision):  # noqa: F811
    caso, p, *_ = await _clasificacion_aprobada(duena)
    await _estado(caso.id, "cerrado")
    async with SessionLocal() as s:
        otra = Entidad(nombre=f"Otra {uuid.uuid4().hex[:6]}", nivel=Alcance.nacional,
                       origen=Origen.manual)  # fmt: skip
        s.add(otra)
        await s.commit()
    await _analista(client, make_user, institucion_id=otra.id)
    ruta, cuerpo = DECISIONES[decision](p.id)
    assert (await client.post(ruta, json=cuerpo)).status_code == 404


async def test_undoing_the_case_codice_of_a_closed_case_deletes_nothing(
    client,
    make_user,
    encendido,  # noqa: F811
):
    p, caso = await _auto()
    await _estado(caso.id, "cerrado")
    u = await _analista(client, make_user)
    antes = await _foto(caso.id, p.id, u.id)
    r = await client.post(f"/api/propuestas/{p.id}/revertir", json={"motivo": MOTIVO})
    assert (r.status_code, r.json()["detail"]) == (409, CERRADO)
    r = await client.post(f"/api/propuestas/{p.id}/confirmar")
    assert (r.status_code, r.json()["detail"]) == (409, CERRADO)
    assert await _foto(caso.id, p.id, u.id) == antes  # the case is still there, untouched
    async with SessionLocal() as s:
        assert not await s.scalar(
            select(Auditoria.id).where(
                Auditoria.objeto_id == str(caso.id), Auditoria.accion == reversion.CONFIRMAR
            )
        )


async def _hecho_aplicado(institucion, caso, objeto_tipo, agente) -> Propuesta:
    """A press fact / ABC blockade the system filed under `caso`, in the sample."""
    async with SessionLocal() as s:
        sistema = await aa.usuario_sistema(s)
        p = Propuesta(
            agente=agente, objeto_tipo=objeto_tipo, objeto_id=uuid.uuid4(),
            estado=EstadoPropuesta.aprobada, aprobada_por_sistema=True,
            contenido={"institucion_id": str(institucion.id), "evento": {"tipo": "bloqueo"}},
        )  # fmt: skip
        s.add(p)
        await s.flush()
        fila = Auditoria(
            usuario_id=sistema.id, accion="crear", objeto_tipo="evento",
            objeto_id=str(uuid.uuid4()), despues={"caso_id": str(caso.id)},
        )  # fmt: skip
        s.add(fila)
        await s.flush()
        s.add_all([
            Auditoria(
                usuario_id=sistema.id, accion=reversion.MARCA, objeto_tipo="propuesta",
                objeto_id=str(p.id),
                despues={"aprobada_por_sistema": True, "auditoria": [str(fila.id)]},
            ),
            MuestraRevision(propuesta_id=p.id),
        ])  # fmt: skip
        await s.commit()
        return p


@pytest.mark.parametrize(("objeto_tipo", "agente"), [("evento_medios", "medios"),
                                                     ("bloqueo_abc", "abc")])  # fmt: skip
@pytest.mark.parametrize("estado", ["cerrado", "vigilancia"])
async def test_confirming_a_fact_filed_under_a_closed_case(
    client, make_user, institucion, estado, objeto_tipo, agente
):
    caso, *_ = await _caso(institucion, estado=estado)
    p = await _hecho_aplicado(institucion, caso, objeto_tipo, agente)
    u = await _analista(client, make_user)
    antes = await _foto(caso.id, p.id, u.id)
    r = await client.post(f"/api/propuestas/{p.id}/confirmar")
    if estado == "cerrado":
        assert (r.status_code, r.json()["detail"]) == (409, CERRADO)
        assert await _foto(caso.id, p.id, u.id) == antes
    else:
        assert r.status_code == 200, r.text
        assert await _foto(caso.id, p.id, u.id) != antes  # sample closed, labelled right


async def _pendiente(institucion, estado="cerrado"):
    async with SessionLocal() as s:
        caso = await _caso_aa(s, institucion)
        caso.estado = estado
        p = await _clasificacion(s, caso)
        await s.commit()
        return caso, p


@pytest.mark.parametrize("accion", ["aprobar", "corregir"])
@pytest.mark.parametrize("estado", ["cerrado", "acuerdo"])
async def test_approving_or_correcting_a_pending_proposal_of_a_closed_case(
    client,
    make_user,
    duena,  # noqa: F811
    estado,
    accion,
):
    caso, p = await _pendiente(duena, estado=estado)
    async with SessionLocal() as s:  # a valid correction of its type: another sector
        otro = await s.scalar(select(Sector.codigo).order_by(Sector.codigo.desc()).limit(1))
    correccion = {"sector": otro}
    validar_correccion(p.objeto_tipo, correccion)  # it is the closed case that refuses it
    cuerpo = {"correccion": correccion, "motivo": MOTIVO} if accion == "corregir" else None
    u = await _analista(client, make_user)
    antes = await _foto(caso.id, p.id, u.id)
    r = await client.post(f"/api/propuestas/{p.id}/{accion}", json=cuerpo)
    if estado == "cerrado":
        assert (r.status_code, r.json()["detail"]) == (409, CERRADO)
        assert await _foto(caso.id, p.id, u.id) == antes
    else:  # the same request on an open case is applied
        assert r.status_code == 200, r.text
        assert await _foto(caso.id, p.id, u.id) != antes


async def _riesgo_foto(caso_id, pid) -> tuple:
    async with SessionLocal() as s:
        c = await s.get(Caso, caso_id)
        p = await s.get(Propuesta, pid)
        riesgo = (c.riesgo_calculado, c.riesgo_nivel, c.riesgo_estado, c.riesgo_propuesta_id)
        return riesgo, p.estado


@pytest.mark.parametrize("estado", ["cerrado", "vigilancia"])
async def test_rejecting_a_pending_risk_of_a_closed_case_is_409(
    client, make_user, institucion, estado
):
    """Rejecting a risk rewrites the case's level (riesgo_caso.revertir): not on a closed case."""
    async with SessionLocal() as s:
        caso = await _caso_aa(s, institucion)
        p = await _riesgo(s, caso, nivel="alto", numero=0.8)  # pending, reflected on the case
        caso.estado = estado
        await s.commit()
    await _analista(client, make_user)
    antes = await _riesgo_foto(caso.id, p.id)
    assert antes[0][3] == p.id and antes[1] == EstadoPropuesta.pendiente
    r = await client.post(f"/api/propuestas/{p.id}/rechazar", json={})
    if estado == "cerrado":
        assert (r.status_code, r.json()["detail"]) == (409, CERRADO)
        assert await _riesgo_foto(caso.id, p.id) == antes
    else:
        assert r.status_code == 200, r.text
        assert await _riesgo_foto(caso.id, p.id) != antes


async def test_rejecting_a_pending_proposal_of_a_closed_case_stays_the_way_out(
    client,
    make_user,
    duena,  # noqa: F811
):
    """It writes nothing to the case; «rechace la propuesta» is what a closed case tells."""
    caso, p = await _pendiente(duena)
    await _analista(client, make_user)
    r = await client.post(f"/api/propuestas/{p.id}/rechazar", json={})
    assert r.status_code == 200, r.text
    async with SessionLocal() as s:
        c = await s.get(Caso, caso.id)
        assert (c.estado, c.sector_id, c.fase) == ("cerrado", None, None)


async def test_batch_approval_fails_alone_on_the_closed_case(client, make_user, duena):  # noqa: F811
    abierto, a = await _pendiente(duena, estado="acuerdo")
    cerrado, b = await _pendiente(duena)
    await _analista(client, make_user)
    r = await client.post("/api/propuestas/lote/aprobar", json={"ids": [str(a.id), str(b.id)]})
    assert r.status_code == 200, r.text
    assert r.json()["resultados"] == [
        {"id": str(a.id), "estado": "aprobada"},
        {"id": str(b.id), "error": {"status": 409, "detail": CERRADO}},
    ]
    async with SessionLocal() as s:
        assert (await s.get(Caso, abierto.id)).sector_id is not None
        assert (await s.get(Caso, cerrado.id)).sector_id is None
        assert (await s.get(Propuesta, b.id)).estado == EstadoPropuesta.pendiente


async def test_a_ministry_wide_proposal_is_not_affected(client, make_user, duena):  # noqa: F811
    await _pendiente(duena)  # a closed case of the same institution exists
    pid, _ = await _propuesta()  # a CÓDICE detection: no case yet
    await _analista(client, make_user)
    r = await client.post(f"/api/propuestas/{pid}/aprobar")
    assert r.status_code == 200, r.text


# --- Compromisos -----------------------------------------------------------------------------


@pytest.fixture
def dir_tmp(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "documentos_dir", str(tmp_path))


def _png() -> bytes:
    b = io.BytesIO()
    Image.new("L", (50, 50), 200).save(b, "PNG")
    return b.getvalue() + uuid.uuid4().bytes


async def _foto_items(d_id, k_id, usuario_id) -> tuple:
    async with SessionLocal() as s:
        d = await s.get(Demanda, d_id)
        k = await s.get(Compromiso, k_id)
        borradores = select(func.count()).select_from(BorradorRespuesta)
        auditoria = select(func.count()).select_from(Auditoria)
        return (
            (d.estado, d.entidad_responsable_id, d.devuelto_at),
            (k.estado, k.entidad_responsable_id, k.devuelto_at, k.evidencia_documento_id),
            await s.scalar(borradores.where(BorradorRespuesta.demanda_id == d_id)),
            await s.scalar(auditoria.where(Auditoria.usuario_id == usuario_id)),
        )


@pytest.mark.parametrize("ruta", ["cumplir", "devolver", "borrador"])
@pytest.mark.parametrize("estado", ["cerrado", "vigilancia"])
async def test_compromisos_writes_on_a_closed_case(
    client, make_user, institucion, dir_tmp, estado, ruta
):
    caso, demanda, compromiso = await _caso(institucion, estado=estado)
    unidad = await _unidad(institucion.id)
    async with SessionLocal() as s:
        for modelo, i in ((Demanda, demanda.id), (Compromiso, compromiso.id)):
            (await s.get(modelo, i)).entidad_responsable_id = unidad.id
        await s.commit()
    enlace = await make_user(Rol.entidad, entidad_id=unidad.id)
    await login(client, enlace.email)
    ficha = (await client.get(f"/api/casos/{caso.id}")).json()  # the ficha offers what works
    d, k = ficha["demandas"][0], ficha["acuerdos"][0]["compromisos"][0]
    banderas = (d["puede_devolver"], d["puede_subir_borrador"], k["puede_devolver"])
    assert banderas == (estado != "cerrado",) * 3
    assert d["puede_ver_borradores"]  # reading stays
    antes = await _foto_items(demanda.id, compromiso.id, enlace.id)
    with patch(TASK):
        if ruta == "cumplir":
            r = await client.post(f"/api/compromisos/{compromiso.id}/cumplir", json={})
        elif ruta == "devolver":
            r = await client.post(
                "/api/asignaciones/devolver",
                json={"objeto_tipo": "compromiso", "objeto_id": str(compromiso.id),
                      "motivo": "no_es_competencia"},
            )  # fmt: skip
        else:
            r = await client.post(
                f"/api/demandas/{demanda.id}/borradores",
                files={"archivo": ("b.png", _png(), "image/png")},
            )
    if estado == "cerrado":
        assert (r.status_code, r.json()["detail"]) == (409, CERRADO)
        assert await _foto_items(demanda.id, compromiso.id, enlace.id) == antes
    else:
        assert r.status_code < 300, r.text
        assert await _foto_items(demanda.id, compromiso.id, enlace.id) != antes
