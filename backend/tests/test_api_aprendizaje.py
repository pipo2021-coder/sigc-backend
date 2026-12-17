import uuid
from datetime import UTC, datetime

import pytest
from sqlalchemy import delete, select

from app.agents.detector.agent import VERSIONES_VIGENTES
from app.agents.normalizer import config as normalizer_config
from app.core.config import settings
from app.core.dates import hoy_la_paz
from app.core.db import SessionLocal, engine
from app.models import (
    AprobacionAutomatica,
    Caso,
    Demanda,
    Entidad,
    Etiqueta,
    MuestraRevision,
    Propuesta,
)
from app.models.aprendizaje import FuenteEtiqueta
from app.models.base import Alcance, Origen, Rol
from app.models.propuesta import EstadoPropuesta
from app.services import aprobacion_automatica as aa
from tests.conftest import login
from tests.test_aprobacion_automatica import _caso, _riesgo, _Siempre
from tests.test_carga_codice import duena  # noqa: F401 (fixture)

PREC = "/api/aprendizaje/precision"
_ERRORES: list[uuid.UUID] = []  # labelled errors to drop: they would skew other tests' precision
MOTIVO = "No corresponde al caso"
VIGENTE = sorted(VERSIONES_VIGENTES)[-1]


@pytest.fixture(autouse=True)
async def limpio():
    await engine.dispose()
    yield
    async with SessionLocal() as s:
        await s.execute(delete(AprobacionAutomatica))
        await s.execute(delete(Propuesta).where(Propuesta.id.in_(_ERRORES)))
        _ERRORES.clear()
        await s.commit()


async def _en_muestra(institucion, **extra) -> Propuesta:
    """A risk proposal the system approved, drawn into the sample."""
    async with SessionLocal() as s:
        p = await _riesgo(s, await _caso(s, institucion), **extra)
        assert await aa.intentar(s, p, _Siempre())
        await s.commit()
        return p


async def _como(client, make_user, rol, **extra):
    u = await make_user(rol, **extra)
    await login(client, u.email)
    return u


async def test_roles(client, make_user, institucion):
    pid = uuid.uuid4()
    llamadas = [
        ("get", PREC, None, {Rol.admin, Rol.analista}),
        ("get", f"{PREC}/riesgo/riesgo_caso/errores", None, {Rol.admin}),
        ("post", "/api/aprendizaje/automatica/riesgo/riesgo_caso", {"activa": False}, {Rol.admin}),
        ("get", "/api/aprendizaje/muestra", None, {Rol.admin, Rol.analista}),
        ("post", f"/api/aprendizaje/muestra/{pid}", {"acierto": True}, {Rol.admin, Rol.analista}),
        ("post", f"/api/propuestas/{pid}/revertir", {"motivo": MOTIVO}, {Rol.admin, Rol.analista}),
        ("get", "/api/aprendizaje/detector", None, {Rol.admin}),
        ("post", "/api/aprendizaje/detector/palabras/kiwicha/descartar", None, {Rol.admin}),
        ("post", "/api/aprendizaje/detector/palabras/kiwicha/permitir", None, {Rol.admin}),
    ]  # fmt: skip
    for rol in (Rol.admin, Rol.analista, Rol.consulta, Rol.autoridad):
        await _como(client, make_user, rol)
        for metodo, url, cuerpo, permitidos in llamadas:
            r = await client.request(metodo, url, json=cuerpo)
            assert (r.status_code == 403) == (rol not in permitidos), (rol, url, r.status_code)


async def test_precision_separates_live_and_historical(client, make_user):
    await _como(client, make_user, Rol.admin)
    r = await client.get("/api/aprendizaje/precision")
    assert r.status_code == 200
    for fila in r.json():
        assert set(fila) == {
            "agente", "objeto_tipo", "vivas", "historicas", "n", "aciertos", "precision",
            "elegible", "activa", "apagada_motivo", "motivo_no_elegible", "puede_cambiar",
            "siempre_persona", "fuentes", "tendencia", "muestra", "esperan",
        }  # fmt: skip
        assert set(fila["muestra"]) == {
            "n", "aciertos", "precision", "minimo", "ventana", "umbral", "pendientes",
        }  # fmt: skip
        assert set(fila["tendencia"]) == {"dias", "reciente", "anterior"}
        assert set(fila["vivas"]) == set(fila["historicas"]) == {"n", "aciertos", "precision"}


async def _con_error(institucion, texto, historica=False):
    async with SessionLocal() as s:
        caso = await _caso(s, institucion)
        d = Demanda(caso_id=caso.id, numero=1, texto=texto, origen=Origen.manual)
        s.add(d)
        await s.flush()
        p = Propuesta(
            agente="competencia", objeto_tipo="competencia_demanda", objeto_id=d.id,
            contenido={"caso_id": str(caso.id), "cargo_id": None, "fuera_de_competencia": False},
            historica=historica,
        )  # fmt: skip
        s.add(p)
        await s.flush()
        s.add(Etiqueta(propuesta_id=p.id, fuente=FuenteEtiqueta.analista, correcta=False))
        await s.commit()
        _ERRORES.append(p.id)
        return p


async def test_admin_and_analyst_see_the_contacts(  # admin since 04/11/2026
    client, make_user, institucion
):
    await _con_error(institucion, "Llamar al 71234567 o a juan@example.com por el agua")
    url = "/api/aprendizaje/precision/competencia/competencia_demanda/errores"
    await _como(client, make_user, Rol.admin)
    admin = (await client.get(url)).json()
    assert any("71234567" in e["entrada"] and "juan@example.com" in e["entrada"] for e in admin)
    assert set(admin[0]) == {
        "propuesta_id", "objeto_id", "entrada", "justificacion", "propuso", "motivo", "fuente",
        "fecha", "caso_id", "caso_codigo",
    }  # fmt: skip
    await _como(client, make_user, Rol.analista)  # B1-18: only the admin screen reads this
    assert (await client.get(url)).status_code == 403


async def test_errors_skip_historical_and_other_institutions(client, make_user, institucion):
    hist = await _con_error(institucion, "Texto historico", historica=True)
    async with SessionLocal() as s:
        otra = Entidad(
            nombre=f"Otra {uuid.uuid4().hex[:6]}", nivel=Alcance.nacional, origen=Origen.manual
        )
        s.add(otra)
        await s.commit()
    ajena = await _con_error(otra, "Texto de otra institucion")
    await _como(client, make_user, Rol.admin)
    url = "/api/aprendizaje/precision/competencia/competencia_demanda/errores"
    ids = {e["propuesta_id"] for e in (await client.get(url)).json()}
    assert str(hist.id) not in ids and str(ajena.id) not in ids


@pytest.fixture
def ministerio(institucion, monkeypatch):
    """`institucion` owns the SIMAT: its administrator holds the switch (B5-62)."""
    monkeypatch.setattr(settings, "admin_institucion", institucion.nombre)
    return institucion


async def test_switch_belongs_to_the_simat_owner(client, make_user, institucion, monkeypatch):
    """B5-62 (ruling 12/11/2026): another institution's administrator reads the figures and
    switches nothing, as with Medios and the detector."""
    async with SessionLocal() as s:
        await _riesgo(s, await _caso(s, institucion))
        await s.commit()
    url = "/api/aprendizaje/automatica/riesgo/riesgo_caso"
    await _como(client, make_user, Rol.admin)  # `institucion` is not the SIMAT owner yet
    assert (await client.post(url, json={"activa": False})).status_code == 404
    async with SessionLocal() as s:
        assert not await aa.apagado(s, "riesgo", "riesgo_caso")
    filas = (await client.get(PREC)).json()
    assert filas and not any(f["puede_cambiar"] for f in filas)
    monkeypatch.setattr(settings, "admin_institucion", institucion.nombre)
    await _como(client, make_user, Rol.analista)
    assert not any(f["puede_cambiar"] for f in (await client.get(PREC)).json())
    await _como(client, make_user, Rol.admin)
    assert all(f["puede_cambiar"] for f in (await client.get(PREC)).json())
    assert (await client.post(url, json={"activa": False})).status_code == 200


async def test_switch_on_needs_no_eligibility_and_off(client, make_user, ministerio):
    institucion = ministerio
    async with SessionLocal() as s:  # the endpoint only knows types that have proposals
        await _riesgo(s, await _caso(s, institucion))
        await s.commit()
    await _como(client, make_user, Rol.admin)
    url = "/api/aprendizaje/automatica/riesgo/riesgo_caso"
    assert (await client.post(url, json={"activa": True})).status_code == 200
    r = await client.post(url, json={"activa": False})
    assert r.status_code == 200
    assert r.json()["activa"] is False and r.json()["apagada_motivo"]


@pytest.fixture
def sin_historia(monkeypatch):
    """The switch-off rule reads every suite's reviewed samples: keep it out of these answers."""

    async def nunca(session, agente, objeto_tipo):
        return False

    monkeypatch.setattr(aa, "evaluar_apagado", nunca)


async def test_sample_requires_reason_when_wrong(client, make_user, institucion, sin_historia):
    p = await _en_muestra(institucion)
    await _como(client, make_user, Rol.analista, institucion_id=institucion.id)
    url = f"/api/aprendizaje/muestra/{p.id}"
    assert (await client.post(url, json={"acierto": False})).status_code == 422
    assert (await client.post(url, json={"acierto": False, "motivo": "corto"})).status_code == 422
    lista = (await client.get("/api/aprendizaje/muestra")).json()
    item = next(i for i in lista if i["propuesta_id"] == str(p.id))
    assert item["agente"] == "riesgo" and item["objeto_tipo"] == "riesgo_caso"
    r = await client.post(url, json={"acierto": False, "motivo": MOTIVO})
    assert r.status_code == 200 and r.json() == {
        "propuesta_id": str(p.id), "acierto": False, "revertida": True, "detalle": None,
        "caso_id": str(p.objeto_id), "apagado": None,
    }  # fmt: skip
    async with SessionLocal() as s:
        assert (await s.get(Propuesta, p.id)).estado == EstadoPropuesta.rechazada
    lista = (await client.get("/api/aprendizaje/muestra")).json()
    assert all(i["propuesta_id"] != str(p.id) for i in lista)


async def test_right_sample_needs_no_reason(client, make_user, institucion, sin_historia):
    p = await _en_muestra(institucion)
    await _como(client, make_user, Rol.analista)
    r = await client.post(f"/api/aprendizaje/muestra/{p.id}", json={"acierto": True})
    assert r.status_code == 200 and r.json()["apagado"] is None


async def test_revert_only_system_approved(client, make_user, institucion):
    p = await _en_muestra(institucion)
    async with SessionLocal() as s:
        manual = await _riesgo(s, await _caso(s, institucion))
        manual.estado, manual.aprobada_por_sistema = EstadoPropuesta.aprobada, False
        await s.commit()
    await _como(client, make_user, Rol.analista)
    r = await client.post(f"/api/propuestas/{manual.id}/revertir", json={"motivo": MOTIVO})
    assert r.status_code == 409
    r = await client.post(f"/api/propuestas/{p.id}/revertir", json={"motivo": MOTIVO})
    assert r.status_code == 200 and r.json() == {"id": str(p.id), "estado": "rechazada"}


async def test_other_institution_cannot_review_sample_or_revert(client, make_user, institucion):
    p = await _en_muestra(institucion)
    async with SessionLocal() as s:
        otra = Entidad(
            nombre=f"Otra {uuid.uuid4().hex[:6]}", nivel=Alcance.nacional, origen=Origen.manual
        )
        s.add(otra)
        await s.commit()
    await _como(client, make_user, Rol.analista, institucion_id=otra.id)
    r = await client.post(
        f"/api/aprendizaje/muestra/{p.id}", json={"acierto": False, "motivo": MOTIVO}
    )
    assert r.status_code == 404
    assert (
        await client.post(f"/api/propuestas/{p.id}/revertir", json={"motivo": MOTIVO})
    ).status_code == 404
    assert all(
        i["propuesta_id"] != str(p.id)
        for i in (await client.get("/api/aprendizaje/muestra")).json()
    )
    async with SessionLocal() as s:
        assert (await s.get(Propuesta, p.id)).estado == EstadoPropuesta.aprobada
        assert not (await s.get(MuestraRevision, p.id)).revisada


async def test_historical_never_in_sample_or_reverted(client, make_user, institucion):
    p = await _en_muestra(institucion)
    async with SessionLocal() as s:
        (await s.get(Propuesta, p.id)).historica = True
        await s.commit()
    await _como(client, make_user, Rol.analista)
    assert all(
        i["propuesta_id"] != str(p.id)
        for i in (await client.get("/api/aprendizaje/muestra")).json()
    )
    assert (
        await client.post(f"/api/propuestas/{p.id}/revertir", json={"motivo": MOTIVO})
    ).status_code == 404
    r = await client.post(f"/api/aprendizaje/muestra/{p.id}", json={"acierto": True})
    assert r.status_code == 404


async def test_detector_only_for_ministry_admin(client, make_user, institucion, monkeypatch):
    await _como(client, make_user, Rol.admin)
    assert (await client.get("/api/aprendizaje/detector")).status_code == 404
    monkeypatch.setattr(settings, "admin_institucion", institucion.nombre)
    await _como(client, make_user, Rol.admin)
    r = await client.get("/api/aprendizaje/detector")
    assert r.status_code == 200
    j = r.json()
    assert set(j) == {
        "falsos_negativos", "palabras_activas", "sugerencias", "palabras", "descartadas",
        "propuesta_pendiente",
    }  # fmt: skip
    assert all(set(p) == {"palabra", "origen", "fecha"} for p in j["palabras"])
    assert [p["palabra"] for p in j["palabras"]] == j["palabras_activas"]
    assert set(j["falsos_negativos"]) == {"total", "ultimos"}


async def test_cargo_codice_oficina_editable(client, make_user):
    await _como(client, make_user, Rol.admin)
    r = await client.post("/api/cargos", json={"nombre": "Dir", "nivel": "direccion"})
    assert r.status_code == 201, r.text
    cid = r.json()["id"]
    r = await client.patch(f"/api/cargos/{cid}", json={"codice_oficina_id": 77})
    assert r.status_code == 200 and r.json()["codice_oficina_id"] == 77


async def test_manual_revert_counts_as_error_and_closes_sample(client, make_user, institucion):
    p = await _en_muestra(institucion)
    await _como(client, make_user, Rol.analista)
    r = await client.post(f"/api/propuestas/{p.id}/revertir", json={"motivo": MOTIVO})
    assert r.status_code == 200
    async with SessionLocal() as s:
        e = await s.scalar(select(Etiqueta).where(Etiqueta.propuesta_id == p.id))
        m = await s.get(MuestraRevision, p.id)
        assert e.correcta is False and e.fuente == FuenteEtiqueta.analista
        assert m.revisada and m.acierto is False


async def test_manual_revert_keeps_codice_label(client, make_user, institucion):
    p = await _en_muestra(institucion)
    async with SessionLocal() as s:
        s.add(Etiqueta(propuesta_id=p.id, fuente=FuenteEtiqueta.desenlace, correcta=True))
        await s.commit()
    await _como(client, make_user, Rol.analista)
    assert (
        await client.post(f"/api/propuestas/{p.id}/revertir", json={"motivo": MOTIVO})
    ).status_code == 200
    async with SessionLocal() as s:
        e = await s.scalar(select(Etiqueta).where(Etiqueta.propuesta_id == p.id))
        assert e.fuente == FuenteEtiqueta.desenlace and e.correcta is True


async def test_errors_scoped_before_limit_and_free_text_masked(client, make_user, institucion):
    async with SessionLocal() as s:
        otra = Entidad(
            nombre=f"Otra {uuid.uuid4().hex[:6]}", nivel=Alcance.nacional, origen=Origen.manual
        )
        s.add(otra)
        await s.commit()
    propia = await _con_error(institucion, "Mia")
    async with SessionLocal() as s:
        (await s.get(Propuesta, propia.id)).justificacion = "Llame al 71234567"
        await s.commit()
    for _ in range(6):  # newer errors of another institution must not crowd mine out
        await _con_error(otra, "Ajena")
    url = "/api/aprendizaje/precision/competencia/competencia_demanda/errores"
    await _como(client, make_user, Rol.admin)
    out = (await client.get(url)).json()
    assert [e["propuesta_id"] for e in out] == [str(propia.id)]
    assert "71234567" in out[0]["justificacion"]  # admin sees contacts since 04/11/2026


async def test_blank_reason_is_refused(client, make_user, institucion):
    p = await _en_muestra(institucion)
    await _como(client, make_user, Rol.analista)
    blanco = " " * 12
    r = await client.post(
        f"/api/aprendizaje/muestra/{p.id}", json={"acierto": False, "motivo": blanco}
    )
    assert r.status_code == 422
    r = await client.post(f"/api/propuestas/{p.id}/revertir", json={"motivo": blanco})
    assert r.status_code == 422


async def test_detector_newest_first(client, make_user, institucion, monkeypatch):
    from app.services import etiquetas

    async with SessionLocal() as s:
        viejo, nuevo = await _caso(s, institucion), await _caso(s, institucion)
        viejo.created_at = datetime(2020, 1, 1, tzinfo=UTC)
        await s.commit()

    async def falsos(session, inst, palabras=None):
        return [
            {"caso_id": viejo.id, "nur": "1", "referencia": "a"},
            {"caso_id": nuevo.id, "nur": "2", "referencia": "b"},
        ]

    monkeypatch.setattr(etiquetas, "falsos_negativos", falsos)
    monkeypatch.setattr(settings, "admin_institucion", institucion.nombre)
    await _como(client, make_user, Rol.admin)
    ult = (await client.get("/api/aprendizaje/detector")).json()["falsos_negativos"]["ultimos"]
    assert [u["nur"] for u in ult] == ["2", "1"]


async def test_applied_risk_out_of_inbox_flag_in_detail(client, make_user, institucion):
    p = await _en_muestra(institucion)
    await _como(client, make_user, Rol.admin)
    r = await client.get("/api/propuestas", params={"tipo": "riesgo_caso", "estado": "aprobada"})
    assert str(p.id) not in {i["id"] for i in r.json()["items"]}  # applied: corrected on the case
    assert (await client.get(f"/api/propuestas/{p.id}")).json()["aprobada_por_sistema"] is True


async def test_precision_reports_types_on_by_default(client, make_user):
    await _como(client, make_user, Rol.admin)
    filas = (await client.get(PREC)).json()
    assert filas
    for f in filas:
        assert "nunca_automatica" not in f
        assert (f["motivo_no_elegible"] is None) == f["elegible"]
    async with SessionLocal() as s:
        con_fila = {
            (f.agente, f.objeto_tipo) for f in await s.scalars(select(AprobacionAutomatica))
        }
    for f in filas:  # a type with no switch row reports on
        if (f["agente"], f["objeto_tipo"]) not in con_fila:
            assert f["activa"] is True


async def test_switch_unknown_type_404(client, make_user, ministerio):
    await _como(client, make_user, Rol.admin)
    url = f"/api/aprendizaje/automatica/nada{uuid.uuid4().hex[:6]}/{'x' * 80}"
    assert (await client.post(url, json={"activa": True})).status_code == 404


async def test_admin_can_open_sample(client, make_user):
    await _como(client, make_user, Rol.admin)
    assert (await client.get("/api/aprendizaje/muestra")).status_code == 200


async def test_detector_rows_carry_origin_and_la_paz_date(
    client, make_user, institucion, monkeypatch
):
    from app.services import etiquetas

    async with SessionLocal() as s:
        caso = await _caso(s, institucion)
        caso.created_at = datetime(2026, 3, 2, 2, 0, tzinfo=UTC)  # still Mar 1 in La Paz (UTC-4)
        await s.commit()

    async def falsos(session, inst, palabras=None):
        return [{"caso_id": caso.id, "nur": "1", "referencia": "a"}]

    monkeypatch.setattr(etiquetas, "falsos_negativos", falsos)
    monkeypatch.setattr(settings, "admin_institucion", institucion.nombre)
    await _como(client, make_user, Rol.admin)
    fila = (await client.get("/api/aprendizaje/detector")).json()["falsos_negativos"]["ultimos"][0]
    assert fila["origen"] == "cargado a mano"  # _caso builds Origen.manual
    assert fila["fecha"] == "2026-03-01"


async def test_sample_items_name_their_case(client, make_user, institucion):
    p = await _en_muestra(institucion)
    await _como(client, make_user, Rol.analista)
    item = next(
        i for i in (await client.get("/api/aprendizaje/muestra")).json()
        if i["propuesta_id"] == str(p.id)
    )  # fmt: skip
    async with SessionLocal() as s:
        caso = await s.get(Caso, p.objeto_id)
    assert (item["caso_codigo"], item["caso_titulo"]) == (caso.codigo, caso.titulo)


async def _muestra_de(institucion, agente, objeto_tipo, contenido, objeto_id=None) -> Propuesta:
    """A system-approved proposal of any type, drawn into the sample."""
    async with SessionLocal() as s:
        caso = await _caso(s, institucion)
        p = Propuesta(
            agente=agente, objeto_tipo=objeto_tipo, objeto_id=objeto_id or caso.id,
            contenido={"caso_id": str(caso.id), **contenido}, estado=EstadoPropuesta.aprobada,
            aprobada_por_sistema=True, revisado_at=datetime.now(UTC),
        )  # fmt: skip
        s.add(p)
        await s.flush()
        s.add(MuestraRevision(propuesta_id=p.id))
        await s.commit()
        return p


async def _resumen(client, p) -> str:
    items = (await client.get("/api/aprendizaje/muestra")).json()
    return next(i for i in items if i["propuesta_id"] == str(p.id))["resumen"]


async def test_sample_items_carry_a_plain_spanish_summary(
    client, make_user, institucion, monkeypatch
):
    from app.models import Cargo
    from app.models.cargo import NivelCargo

    monkeypatch.setattr(settings, "admin_institucion", institucion.nombre)  # the classifier's owner

    cls = await _muestra_de(institucion, "classifier", "clasificacion_caso_existente", {
        "clasificacion": {"sector": "riego", "fase": "manifiesta",
                          "organizaciones": ["Regantes"], "demandas": ["Represa", "Canal"]},
        "municipio_ine": "031601",
    })  # fmt: skip
    async with SessionLocal() as s:
        cargo = Cargo(nombre="Dirección de Riego", nivel=NivelCargo.direccion,
                      institucion_id=institucion.id)  # fmt: skip
        s.add(cargo)
        await s.commit()
    cmp = await _muestra_de(institucion, "competencia", "competencia_demanda",
                            {"cargo_id": str(cargo.id), "fuera_de_competencia": False},
                            objeto_id=uuid.uuid4())  # fmt: skip
    fuera = await _muestra_de(institucion, "competencia", "competencia_demanda",
                              {"cargo_id": None, "fuera_de_competencia": True},
                              objeto_id=uuid.uuid4())  # fmt: skip
    rsg = await _muestra_de(institucion, "riesgo", "riesgo_caso",
                            {"calculo": {"nivel": "critico"}, "numero": 0.42})  # fmt: skip
    await _como(client, make_user, Rol.analista)
    assert await _resumen(client, cls) == (
        "Sector: Riego · Fase: Manifiesta · Municipio: Tiraque · 2 demandas nuevas · "
        "1 organización"
    )
    assert await _resumen(client, cmp) == "Dirección de Riego"
    assert await _resumen(client, fuera) == "Fuera de competencia"
    assert await _resumen(client, rsg) == "Nivel: Crítico"


async def test_sample_lists_priority_first_with_case_id(client, make_user, institucion):
    normal = await _en_muestra(institucion)
    async with SessionLocal() as s:
        baja = await _riesgo(s, await _caso(s, institucion), confianza=0.3)
        assert await aa.intentar(s, baja, _Siempre())
        await s.commit()
    await _como(client, make_user, Rol.analista, institucion_id=institucion.id)
    lista = (await client.get("/api/aprendizaje/muestra")).json()
    ids = [i["propuesta_id"] for i in lista]
    assert ids.index(str(baja.id)) < ids.index(str(normal.id))
    a, b = (next(i for i in lista if i["propuesta_id"] == str(x.id)) for x in (baja, normal))
    assert (a["prioridad"], a["aplicada"], a["caso_id"]) == (
        "Confianza baja",
        True,
        str(baja.objeto_id),
    )
    assert b["prioridad"] is None and b["aplicada"] is True
    assert a["estado"] == b["estado"] == EstadoPropuesta.aprobada.value


@pytest.mark.parametrize("tipo", ["organizacion", "actor_posible_persona"])
async def test_ministry_wide_sample_belongs_to_the_simat_owner(
    tipo,
    client,
    make_user,
    duena,  # noqa: F811
):
    """Rule 8: an organization (or possible person) has no case: it is the SIMAT owner's."""
    async with SessionLocal() as s:
        otra = Entidad(
            nombre=f"Otra {uuid.uuid4().hex[:6]}", nivel=Alcance.nacional, origen=Origen.manual
        )
        p = Propuesta(
            agente="normalizer",
            version_prompt=normalizer_config.VERSION,
            objeto_tipo=tipo,
            objeto_id=uuid.uuid4(),
            contenido={},
        )
        s.add_all([otra, p])
        await s.flush()
        s.add(MuestraRevision(propuesta_id=p.id))
        await s.commit()
    url = f"/api/aprendizaje/muestra/{p.id}"
    await _como(client, make_user, Rol.admin, institucion_id=otra.id)
    assert (await client.post(url, json={"acierto": True})).status_code == 404
    assert all(
        i["propuesta_id"] != str(p.id)
        for i in (await client.get("/api/aprendizaje/muestra")).json()
    )
    await _como(client, make_user, Rol.admin, institucion_id=duena.id)
    lista = (await client.get("/api/aprendizaje/muestra")).json()
    assert any(i["propuesta_id"] == str(p.id) for i in lista)


async def test_admin_reviews_own_institution_sample_only(client, make_user, institucion):
    p = await _en_muestra(institucion)
    async with SessionLocal() as s:
        otra = Entidad(
            nombre=f"Otra {uuid.uuid4().hex[:6]}", nivel=Alcance.nacional, origen=Origen.manual
        )
        s.add(otra)
        await s.commit()
    url = f"/api/aprendizaje/muestra/{p.id}"
    await _como(client, make_user, Rol.admin, institucion_id=otra.id)
    assert (await client.post(url, json={"acierto": True})).status_code == 404
    assert all(
        i["propuesta_id"] != str(p.id)
        for i in (await client.get("/api/aprendizaje/muestra")).json()
    )
    await _como(client, make_user, Rol.admin, institucion_id=institucion.id)
    assert (await client.post(url, json={"acierto": True})).status_code == 200


async def test_applied_caso_codice_in_the_sample_shows_the_case_it_created(
    client,
    make_user,
    institucion,
    duena,  # noqa: F811
):
    nur = f"E-{uuid.uuid4().hex[:6]}/2026"
    async with SessionLocal() as s:
        caso = await _caso(s, institucion, codice_expediente=f"codice2:{nur}")
        p = Propuesta(
            agente="detector", objeto_tipo="caso_codice", objeto_id=uuid.uuid4(),
            version_prompt=VIGENTE, estado=EstadoPropuesta.aprobada, aprobada_por_sistema=True,
            contenido={"nur": nur, "fuente": "codice2", "deteccion": {"tipo": "pliego"}},
        )  # fmt: skip
        s.add(p)
        await s.flush()
        s.add(MuestraRevision(propuesta_id=p.id))
        await s.commit()
    await _como(client, make_user, Rol.analista, institucion_id=institucion.id)
    item = next(
        i
        for i in (await client.get("/api/aprendizaje/muestra")).json()
        if i["propuesta_id"] == str(p.id)
    )
    assert item["caso_id"] == str(caso.id)
    assert item["caso_codigo"] == caso.codigo and item["caso_titulo"] == "Bloqueo"


async def test_ministry_admin_discards_and_allows_a_detector_word(  # B5-59
    client, make_user, institucion, monkeypatch
):
    from app.models.aprendizaje import Configuracion

    url = "/api/aprendizaje/detector/palabras"
    await _como(client, make_user, Rol.admin)  # an administrator, but not of the SIMAT owner
    assert (await client.post(f"{url}/kiwicha/descartar")).status_code == 404
    monkeypatch.setattr(settings, "admin_institucion", institucion.nombre)
    await _como(client, make_user, Rol.admin)
    try:
        r = await client.post(f"{url}/kiwicha/descartar")
        assert r.status_code == 200, r.text
        assert r.json()["descartadas"] == ["kiwicha"]
        assert "kiwicha" in (await client.get("/api/aprendizaje/detector")).json()["descartadas"]
        assert (await client.post(f"{url}/pliego/descartar")).status_code == 409  # initial word
        assert (await client.post(f"{url}/kiwicha/permitir")).json()["descartadas"] == []
    finally:
        async with SessionLocal() as s:
            await s.execute(
                delete(Configuracion).where(Configuracion.clave.like("detector_palabras%"))
            )
            await s.commit()


async def _fila(client, agente) -> dict:
    (f,) = [f for f in (await client.get(PREC)).json() if f["agente"] == agente]
    return f


async def test_a_type_with_no_labels_still_has_its_row(client, make_user):
    """B5-61: the system applies it from the first proposal, so the switch is there from then."""
    agente = f"a-{uuid.uuid4().hex[:6]}"
    async with SessionLocal() as s:
        for tipo in ("organizacion", "staging_simat_caso", "filtro_detector"):
            s.add(Propuesta(agente=agente, objeto_tipo=tipo, objeto_id=uuid.uuid4(), contenido={},
                            estado=EstadoPropuesta.aprobada))  # fmt: skip
        await s.commit()
    await _como(client, make_user, Rol.admin)
    f = await _fila(client, agente)  # one row: the other two types are never applied alone
    assert f["objeto_tipo"] == "organizacion"
    assert (f["n"], f["precision"], f["activa"], f["siempre_persona"]) == (0, None, True, False)
    assert f["muestra"]["n"] == 0 and f["muestra"]["precision"] is None


async def test_row_shows_the_sample_that_decides_the_switch_and_what_waits(client, make_user):
    """B5-64: every label right, 20 samples reviewed with 2 wrong: the 90 % is on the row."""
    agente, tipo = f"a-{uuid.uuid4().hex[:6]}", "competencia_demanda"
    ahora = datetime.now(UTC)
    async with SessionLocal() as s:
        for i in range(20):
            p = Propuesta(agente=agente, objeto_tipo=tipo, objeto_id=uuid.uuid4(), contenido={},
                          estado=EstadoPropuesta.aprobada, aprobada_por_sistema=True)  # fmt: skip
            s.add(p)
            await s.flush()
            s.add(MuestraRevision(propuesta_id=p.id, revisada=True, acierto=i >= 2,
                                  revisada_at=ahora))  # fmt: skip
        await s.commit()
    await _como(client, make_user, Rol.admin)
    f = await _fila(client, agente)
    assert f["muestra"] == {
        "n": 20, "aciertos": 18, "precision": 0.9, "minimo": 20, "ventana": 50, "umbral": 0.95,
        "pendientes": 0,
    }  # fmt: skip


async def test_row_counts_what_waits_in_the_readers_own_inbox(client, make_user, institucion):
    """B5-68: the count beside the switch is what the link to Validación will list (rule 8)."""

    async def esperan():  # no row yet when this test runs alone
        filas = (await client.get(PREC)).json()
        return sum(f["esperan"] for f in filas if f["agente"] == "competencia")

    await _como(client, make_user, Rol.admin)
    async with SessionLocal() as s:
        caso = await _caso(s, institucion)
        await s.commit()
        antes = await esperan()
        P, contenido = EstadoPropuesta, {"caso_id": str(caso.id)}
        for estado in (P.pendiente, P.pendiente, P.aprobada):
            s.add(Propuesta(agente="competencia", objeto_tipo="competencia_demanda", estado=estado,
                            objeto_id=uuid.uuid4(), contenido=contenido))  # fmt: skip
        await s.commit()
    assert await esperan() == antes + 2
    async with SessionLocal() as s:
        otra = Entidad(
            nombre=f"Otra {uuid.uuid4().hex[:6]}", nivel=Alcance.nacional, origen=Origen.manual
        )
        s.add(otra)
        await s.commit()
    await _como(client, make_user, Rol.admin, institucion_id=otra.id)
    assert await esperan() == 0  # another institution's proposals are not its to decide


async def test_error_says_what_was_proposed_who_said_no_and_on_which_case(
    client, make_user, institucion
):
    """B5-69: the text is the case as it is today, so the row also carries what the AI proposed,
    the reviewer's reason, where the verdict came from and the case to open."""
    p = await _con_error(institucion, "Piden agua potable")
    async with SessionLocal() as s:
        (await s.get(Propuesta, p.id)).motivo = "Es de otra área"
        await s.commit()
        caso = await s.get(Caso, uuid.UUID(p.contenido["caso_id"]))
    await _como(client, make_user, Rol.admin)
    url = "/api/aprendizaje/precision/competencia/competencia_demanda/errores"
    (e,) = [e for e in (await client.get(url)).json() if e["propuesta_id"] == str(p.id)]
    assert (e["propuso"], e["motivo"], e["fuente"]) == (
        "Sin área asignada", "Es de otra área", "analista",
    )  # fmt: skip
    assert (e["caso_id"], e["caso_codigo"]) == (str(caso.id), caso.codigo)
    assert e["fecha"] == hoy_la_paz().isoformat()


async def test_pending_sample_count_is_the_readers_own(client, make_user, institucion):
    """Review of B5-64: «N esperan revisión» links to /muestreo, which is scoped (rule 8)."""
    p = await _en_muestra(institucion)

    async def pendientes():
        return sum(
            f["muestra"]["pendientes"]
            for f in (await client.get(PREC)).json()
            if (f["agente"], f["objeto_tipo"]) == (p.agente, p.objeto_tipo)
        )

    await _como(client, make_user, Rol.analista)
    assert await pendientes() >= 1
    lista = (await client.get("/api/aprendizaje/muestra")).json()
    assert await pendientes() == sum(x["objeto_tipo"] == p.objeto_tipo for x in lista)
    async with SessionLocal() as s:
        otra = Entidad(
            nombre=f"Otra {uuid.uuid4().hex[:6]}", nivel=Alcance.nacional, origen=Origen.manual
        )
        s.add(otra)
        await s.commit()
    await _como(client, make_user, Rol.analista, institucion_id=otra.id)
    assert await pendientes() == 0
