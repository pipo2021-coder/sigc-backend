"""Histórico SIMAT (10/11/2026): analysts need the whole SIMAT history at hand, migrated or not.
Read-only screen over staging_simat_*; the live SIMAT is never touched."""

import hashlib
import uuid

import pytest
from sqlalchemy import select, update

from app.agents.normalizer import config as normalizer_config
from app.agents.normalizer.agent import AGENTE as NORMALIZER
from app.core import dates
from app.core.audit import audit_bulk
from app.core.config import settings
from app.core.db import SessionLocal
from app.models import (
    Entidad,
    Propuesta,
    SimatVinculo,
    StagingSimatCaso,
    StagingSimatPunto,
    StagingSimatPuntoSeguimiento,
    StagingSimatSeguimiento,
)
from app.models.base import Alcance, Origen, Rol
from tests.conftest import login
from tests.test_asignacion import _caso


@pytest.fixture(autouse=True)
def _duena(institucion, monkeypatch):
    """B5-15: the history belongs to the institution that owns the SIMAT."""
    monkeypatch.setattr(settings, "admin_institucion", institucion.nombre)


def _fila(model, archivo: str, payload: dict):
    return model(
        archivo=archivo,
        id_fuente=str(payload["id"]),
        payload=payload,
        hash_registro=hashlib.sha256(repr(payload).encode()).hexdigest(),
    )


async def _simat(institucion=None, descripcion="Pliego de la comunidad", tipo="Demanda",
                 activo="Activo", fecha="2024-03-01", seguimientos=(), puntos=()):  # fmt: skip
    """A SIMAT case in staging with case follow-ups and demand points (with their follow-ups)."""
    sid = int(uuid.uuid4().hex[:7], 16)  # unique in the shared test DB
    async with SessionLocal() as s:
        s.add(_fila(StagingSimatCaso, "simat:principal", {
            "id": sid, "tipo": tipo, "activo": activo, "fechatipo": fecha,
            "descripcion": descripcion, "detallecda": "Detalle del caso",
            "institucion": institucion or settings.simat_institucion_propia,
            "ActorDemandante": "Comunidad Ã‘uflo", "ActorDemandado": "MDPyEP",
        }))  # fmt: skip
        for n, seg in enumerate(seguimientos, start=1):
            s.add(_fila(StagingSimatSeguimiento, "simat:seguimiento",
                        {"id": sid * 10 + n, "idprincipal": sid, "fase": "Latente",
                         "contacto_fuente": "77712345", **seg}))  # fmt: skip
        for n, punto in enumerate(puntos, start=1):
            pid = sid * 100 + n
            s.add(
                _fila(
                    StagingSimatPunto,
                    "simat:demandapunto",
                    {
                        "id": pid,
                        "idprincipal": sid,
                        "puntonro": str(n),
                        "descripcionpto": punto["texto"],
                        "fechaplazo": punto.get("plazo"),
                    },
                )
            )
            for m, seg in enumerate(punto.get("seguimientos", ()), start=1):
                s.add(
                    _fila(
                        StagingSimatPuntoSeguimiento,
                        "simat:demandaseguimiento",
                        {"id": pid * 10 + m, "idpunto": pid, "idprincipal": sid, **seg},
                    )
                )
        await s.commit()
    return sid


async def _lista(client, **params):
    r = await client.get("/api/simat/historico", params=params)
    assert r.status_code == 200, r.text
    return r.json()


async def test_the_list_shows_each_case_with_its_counts_and_its_sigc_case(
    client, make_user, institucion
):
    await login(client, (await make_user(Rol.analista)).email)
    sid = await _simat(
        seguimientos=[{"fechaseg": "2024-04-01", "situacionactual": "Reunión"}],
        puntos=[
            {
                "texto": "Agua potable",
                "seguimientos": [{"fechasegdem": "2024-05-01", "estado": "EN PROCESO"}],
            }
        ],
    )
    migrado, _, _ = await _caso(institucion, estado="en_atencion", simat_id=sid)
    suelto = await _simat(descripcion="Sin migrar")

    items = {i["simat_id"]: i for i in (await _lista(client, limit=500))["items"]}
    assert items[sid]["descripcion"] == "Pliego de la comunidad"
    assert items[sid]["actor_demandante"] == "Comunidad Ñuflo"  # mojibake fixed on display
    assert items[sid]["seguimientos"] == 2 and items[sid]["puntos"] == 1
    assert items[sid]["caso"] == {"id": str(migrado.id), "codigo": migrado.codigo}
    assert items[suelto]["caso"] is None and items[suelto]["seguimientos"] == 0


async def test_search_and_filters(client, make_user):
    await login(client, (await make_user(Rol.analista)).email)
    marca = f"Yotala{uuid.uuid4().hex[:6]}"
    activo = await _simat(descripcion=f"Tanque de leche {marca}")
    atendido = await _simat(descripcion=f"Camino {marca}", tipo="Convenio", activo="Atendido")

    todos = await _lista(client, q=marca)
    assert {i["simat_id"] for i in todos["items"]} == {activo, atendido} and todos["total"] == 2
    assert [i["simat_id"] for i in (await _lista(client, q=marca, tipo="Convenio"))["items"]] == [
        atendido
    ]
    assert [i["simat_id"] for i in (await _lista(client, q=marca, activo="Activo"))["items"]] == [
        activo
    ]
    assert [
        i["simat_id"] for i in (await _lista(client, q="leche", tipo="Convenio"))["items"]
    ] == []


async def test_the_detail_merges_case_and_point_follow_ups_in_date_order(
    client, make_user, institucion
):
    await login(client, (await make_user(Rol.analista)).email)
    sid = await _simat(
        seguimientos=[
            {"fechaseg": "2024-06-01", "situacionactual": "Bloqueo", "fuente": "Prensa"},
            {"fechaseg": "0000-00-00", "situacionactual": "Sin fecha"},
        ],
        puntos=[
            {
                "texto": "Agua potable",
                "plazo": "2024-12-31",
                "seguimientos": [
                    {
                        "fechasegdem": "2024-05-01",
                        "estado": "EN PROCESO",
                        "seguimiento": "Se licitó",
                    },
                    {
                        "fechasegdem": "2024-07-01",
                        "estado": "CONCLUIDO",
                        "seguimiento": "Entregado",
                    },
                ],
            }
        ],
    )
    migrado, _, _ = await _caso(institucion, estado="en_atencion", simat_id=sid)

    r = await client.get(f"/api/simat/historico/{sid}")
    assert r.status_code == 200, r.text
    d = r.json()
    assert d["caso"]["simat_id"] == sid and d["caso"]["detalle"] == "Detalle del caso"
    assert d["caso"]["sigc"] == {"id": str(migrado.id), "codigo": migrado.codigo}
    assert [(p["numero"], p["texto"], p["estado"], p["plazo"]) for p in d["puntos"]] == [
        (1, "Agua potable", "CONCLUIDO", "2024-12-31")
    ]
    linea = [
        (s["fecha"], s["texto"], s["punto"] and s["punto"]["numero"]) for s in d["seguimientos"]
    ]
    assert linea == [
        ("2024-05-01", "Se licitó", 1),
        ("2024-06-01", "Bloqueo", None),
        ("2024-07-01", "Entregado", 1),
        (None, "Sin fecha", None),  # a SIMAT zero date is shown as no date, last
    ]
    assert (
        d["seguimientos"][1]["fuente"] == "Prensa"
        and d["seguimientos"][1]["contacto"] == "77712345"
    )
    assert d["seguimientos"][0]["estado"] == "EN PROCESO"


async def test_unknown_case_is_404(client, make_user):
    await login(client, (await make_user(Rol.analista)).email)
    assert (await client.get("/api/simat/historico/1")).status_code == 404


async def test_another_institutions_simat_case_is_hidden(client, make_user):
    await login(client, (await make_user(Rol.admin)).email)
    ajeno = await _simat(institucion="Ministerio de Salud", descripcion="Hospital")
    todas = await _simat(institucion="TODAS", descripcion="Paro nacional")
    vistos = {i["simat_id"] for i in (await _lista(client, limit=500))["items"]}
    assert ajeno not in vistos and todas in vistos  # "TODAS": the SIMAT marks it for everyone
    assert (await client.get(f"/api/simat/historico/{ajeno}")).status_code == 404


async def test_only_analysts_and_admins_see_it(client, make_user):
    for rol in (Rol.autoridad, Rol.pantalla):  # an entidad user needs a unit; same matrix
        await login(client, (await make_user(rol)).email)
        assert (await client.get("/api/simat/historico")).status_code == 403, rol


async def test_another_sigc_institution_gets_nothing(client, make_user):
    """B5-15 (rule 8): not the list, not the detail with its source contacts; 404, not 403."""
    sid = await _simat(seguimientos=[{"fechaseg": "2024-04-01", "fuente": "Dirigente"}])
    async with SessionLocal() as s:
        otra = Entidad(
            nombre=f"Otra {uuid.uuid4().hex[:6]}", nivel=Alcance.nacional, origen=Origen.manual
        )
        s.add(otra)
        await s.commit()
    for rol in (Rol.analista, Rol.admin):
        await login(client, (await make_user(rol, institucion_id=otra.id)).email)
        assert (await client.get("/api/simat/historico")).status_code == 404, rol
        assert (await client.get(f"/api/simat/historico/{sid}")).status_code == 404, rol


async def test_demand_and_agreement_points_with_the_same_id_keep_their_own_follow_ups(
    client, make_user
):
    """B5-16: `demandapunto` and `conveniopunto` number their rows on their own."""
    await login(client, (await make_user(Rol.analista)).email)
    sid = await _simat()
    pid = sid * 100 + 7
    async with SessionLocal() as s:
        s.add(
            _fila(
                StagingSimatPunto,
                "simat:demandapunto",
                {"id": pid, "idprincipal": sid, "puntonro": "1", "descripcionpto": "Agua"},
            )
        )
        s.add(
            _fila(
                StagingSimatPunto,
                "simat:conveniopunto",
                {"id": pid, "idprincipal": sid, "puntonro": "1", "descripcionpunto": "Obra"},
            )
        )
        s.add(
            _fila(
                StagingSimatPuntoSeguimiento,
                "simat:demandaseguimiento",
                {
                    "id": pid,
                    "idpunto": pid,
                    "idprincipal": sid,
                    "estado": "CONCLUIDO",
                    "fechasegdem": "2024-01-01",
                    "seguimiento": "Demanda concluida",
                },
            )
        )
        s.add(
            _fila(
                StagingSimatPuntoSeguimiento,
                "simat:convenioseguimiento",
                {
                    "id": pid,
                    "idpunto": pid,
                    "idprincipal": sid,
                    "estado": "NO ATENDIDO",
                    "fechasegconv": "2024-02-01",
                    "seguimientocumplimiento": "Sin avance",
                },
            )
        )
        await s.commit()  # fmt: skip

    d = (await client.get(f"/api/simat/historico/{sid}")).json()
    assert {(p["clase"], p["estado"], p["seguimientos"]) for p in d["puntos"]} == {
        ("demanda", "CONCLUIDO", 1),
        ("compromiso", "NO ATENDIDO", 1),
    }
    assert [(x["texto"], x["punto"]["clase"]) for x in d["seguimientos"]] == [
        ("Demanda concluida", "demanda"),
        ("Sin avance", "compromiso"),
    ]
    claves = [x["clave"] for x in d["seguimientos"]]  # same id in two tables: unique row keys
    assert len(set(claves)) == 2


async def test_an_undated_point_follow_up_does_not_decide_the_state(client, make_user):
    """B5-25: as in the migrated case (`carga_simat._ultimo_estado`), no date sorts first."""
    await login(client, (await make_user(Rol.analista)).email)
    sid = await _simat(
        puntos=[
            {
                "texto": "Riego",
                "seguimientos": [
                    {"fechasegdem": "2024-05-01", "estado": "CONCLUIDO"},
                    {"fechasegdem": "0000-00-00", "estado": "EN PROCESO"},
                ],
            }
        ]
    )
    d = (await client.get(f"/api/simat/historico/{sid}")).json()
    assert d["puntos"][0]["estado"] == "CONCLUIDO"


async def test_a_case_carrying_the_viceministry_acronym_is_the_ministrys(client, make_user):
    """B5-26: the SIMAT shows a case to whoever's name its `institucion` contains."""
    await login(client, (await make_user(Rol.analista)).email)
    vice = await _simat(institucion=f"{settings.simat_institucion_propia} - VDAYA")
    todas = await _simat(institucion="TODAS")
    propio = await _simat()
    items = {i["simat_id"]: i for i in (await _lista(client, limit=500))["items"]}
    assert items[vice]["institucion"] == f"{settings.simat_institucion_propia} - VDAYA"
    assert items[todas]["institucion"] == "TODAS"
    assert items[propio]["institucion"] is None  # nothing to tell apart: the ministry itself
    assert (await client.get(f"/api/simat/historico/{vice}")).status_code == 200


async def test_a_principal_the_sigc_wrote_links_to_its_case(client, make_user, institucion):
    """B5-18: the sender writes one `principal` per type and keeps only one in `caso.simat_id`."""
    await login(client, (await make_user(Rol.analista)).email)
    caso, _, _ = await _caso(institucion, estado="en_atencion")
    sid = await _simat(tipo="Convenio")
    async with SessionLocal() as s:
        s.add(
            SimatVinculo(
                caso_id=caso.id,
                objeto_tipo="caso",
                objeto_id=caso.id,
                tabla="principal",
                simat_tipo="ACUERDO",
                simat_id=sid,
                origen="sigc",
            )
        )
        await s.commit()  # fmt: skip
    enlace = {"id": str(caso.id), "codigo": caso.codigo}
    items = {i["simat_id"]: i for i in (await _lista(client, limit=500))["items"]}
    assert items[sid]["caso"] == enlace
    assert (await client.get(f"/api/simat/historico/{sid}")).json()["caso"]["sigc"] == enlace


async def test_the_list_names_every_state_and_tells_empty_from_no_match(client, make_user):
    """B5-22 and B5-23: «reactivo» is a state too; a filter without matches is not an empty
    history."""
    await login(client, (await make_user(Rol.analista)).email)
    marca = f"Tarata{uuid.uuid4().hex[:6]}"
    reactivo = await _simat(descripcion=f"Riego {marca}", activo="Reactivo")
    r = await _lista(client, q=marca, activo="reactivo")
    assert [i["simat_id"] for i in r["items"]] == [reactivo]
    assert "REACTIVO" in r["estados"]
    vacio = await _lista(client, q=f"nadie-{uuid.uuid4().hex}")
    assert vacio["total"] == 0 and vacio["en_historico"] >= 1


async def test_the_list_says_when_the_simat_was_last_read(client, make_user):
    """B5-23: the copy has a date; a later failed read is said too."""
    await login(client, (await make_user(Rol.analista)).email)
    async with SessionLocal() as s:
        audit_bulk(s, "staging_simat_caso", {"archivo": "simat:principal", "leidos": 1})
        await s.commit()
    e = (await _lista(client, limit=1))["extraccion"]
    assert e["ultima"] is not None and e["fallo"] is None
    async with SessionLocal() as s:
        audit_bulk(s, "staging_simat_caso", {"error": "timeout"}, accion="carga_fallida")
        await s.commit()
    e = (await _lista(client, limit=1))["extraccion"]
    assert e["ultima"] is not None and e["fallo"] is not None and e["fallo"] > e["ultima"]


async def _normalizado(model, id_fuente, archivo, **contenido):
    async with SessionLocal() as s:
        fila = await s.scalar(
            select(model).where(model.id_fuente == str(id_fuente), model.archivo == archivo)
        )
        s.add(
            Propuesta(
                agente=NORMALIZER,
                version_prompt=normalizer_config.VERSION,
                objeto_tipo=model.__tablename__,
                objeto_id=fila.id,
                contenido={"limpio": {}, "cambios": [], "excluir": False, **contenido},
            )
        )
        await s.commit()  # fmt: skip


async def test_the_history_marks_what_the_normalizer_excluded_or_corrected(client, make_user):
    """B5-24: the history is raw on purpose; what the migration leaves out or fixes is marked."""
    await login(client, (await make_user(Rol.analista)).email)
    basura = await _simat(descripcion="FASDFASDFASD")
    corregido = await _simat(seguimientos=[{"fechaseg": "1995-03-01", "situacionactual": "x"}])
    limpio = await _simat()
    await _normalizado(StagingSimatCaso, basura, "simat:principal", excluir=True,
                       motivo_exclusion="Registro de prueba")  # fmt: skip
    await _normalizado(StagingSimatCaso, limpio, "simat:principal")
    await _normalizado(
        StagingSimatSeguimiento, corregido * 10 + 1, "simat:seguimiento",
        cambios=[{"campo": "fechaseg", "antes": "1995-03-01", "despues": None, "regla": "fecha"}],
    )  # fmt: skip

    items = {i["simat_id"]: i for i in (await _lista(client, limit=500))["items"]}
    assert items[basura]["normalizador"] == {
        "estado": "excluido", "motivo": "Registro de prueba", "campos": [],
    }  # fmt: skip
    assert items[limpio]["normalizador"] is None and items[corregido]["normalizador"] is None
    d = (await client.get(f"/api/simat/historico/{basura}")).json()
    assert d["caso"]["normalizador"]["estado"] == "excluido"
    d = (await client.get(f"/api/simat/historico/{corregido}")).json()
    assert d["seguimientos"][0]["normalizador"] == {
        "estado": "corregido", "motivo": None, "campos": ["fechaseg"],
    }  # fmt: skip


async def test_what_the_simat_deleted_stays_marked_and_out_of_the_counts(client, make_user):
    """B5-17 (ruling 7): «ya no está en el SIMAT»; the columns count what the SIMAT has."""
    await login(client, (await make_user(Rol.analista)).email)
    sid = await _simat(
        seguimientos=[
            {"fechaseg": "2024-04-01", "situacionactual": "Sigue"},
            {"fechaseg": "2024-04-02", "situacionactual": "Borrado"},
        ],
        puntos=[
            {
                "texto": "Agua",
                "seguimientos": [
                    {"fechasegdem": "2024-05-01", "estado": "EN PROCESO"},
                    {"fechasegdem": "2024-06-01", "estado": "CONCLUIDO"},
                ],
            }
        ],
    )
    borrado = await _simat(descripcion="Caso borrado")
    ahora = dates.ahora()
    async with SessionLocal() as s:
        for model, id_fuente in (
            (StagingSimatSeguimiento, sid * 10 + 2),
            (StagingSimatPuntoSeguimiento, (sid * 100 + 1) * 10 + 2),
            (StagingSimatCaso, borrado),
        ):
            await s.execute(
                update(model).where(model.id_fuente == str(id_fuente)).values(ausente_desde=ahora)
            )
        await s.commit()

    items = {i["simat_id"]: i for i in (await _lista(client, limit=500))["items"]}
    assert items[sid]["seguimientos"] == 2 and items[sid]["ausente_desde"] is None
    assert items[borrado]["ausente_desde"] is not None
    d = (await client.get(f"/api/simat/historico/{sid}")).json()
    assert d["puntos"][0]["estado"] == "EN PROCESO" and d["puntos"][0]["seguimientos"] == 1
    marcados = {
        x["texto"] or x["estado"]: x["ausente_desde"] is not None for x in d["seguimientos"]
    }
    assert marcados == {"Sigue": False, "Borrado": True, "EN PROCESO": False, "CONCLUIDO": True}
    d = (await client.get(f"/api/simat/historico/{borrado}")).json()
    assert d["caso"]["ausente_desde"] is not None


async def test_any_role_of_another_institution_gets_404(client, make_user):
    """Review round, item 7: the institution is checked before the permission, so a role
    without the permission learns nothing either. (A TV login is 403 on every non-TV route of
    the API, before any route's own checks.)"""
    async with SessionLocal() as s:
        otra = Entidad(
            nombre=f"Otra {uuid.uuid4().hex[:6]}", nivel=Alcance.nacional, origen=Origen.manual
        )
        s.add(otra)
        await s.commit()
    for rol in (Rol.autoridad, Rol.consulta):
        await login(client, (await make_user(rol, institucion_id=otra.id)).email)
        assert (await client.get("/api/simat/historico")).status_code == 404, rol
        assert (await client.get("/api/simat/historico/1")).status_code == 404, rol
    await login(client, (await make_user(Rol.autoridad)).email)  # own institution: no permission
    assert (await client.get("/api/simat/historico")).status_code == 403


async def test_the_list_says_why_the_read_failed_and_whether_the_simat_is_configured(
    client, make_user, monkeypatch
):
    """Review round, items 2 and 3: the plain reason travels with the date; a server without
    SIMAT_DB_HOST says so instead of «todavía no se leyó»."""
    await login(client, (await make_user(Rol.analista)).email)
    async with SessionLocal() as s:
        audit_bulk(
            s,
            "staging_simat_caso",
            {"error": "LecturaVacia", "motivo": "el SIMAT no devolvió ningún caso"},
            accion="carga_fallida",
        )
        await s.commit()
    monkeypatch.setattr(settings, "simat_db_host", None)
    e = (await _lista(client, limit=1))["extraccion"]
    assert e["fallo"] is not None and e["motivo"] == "el SIMAT no devolvió ningún caso"
    assert e["configurado"] is False
    monkeypatch.setattr(settings, "simat_db_host", "simat.invalid")
    assert (await _lista(client, limit=1))["extraccion"]["configurado"] is True
