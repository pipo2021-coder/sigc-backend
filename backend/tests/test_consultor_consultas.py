import uuid
from datetime import timedelta

import pytest
from pydantic import ValidationError

from app.agents.consultor import consultas
from app.agents.consultor.schema import Consulta, Plan
from app.core.db import SessionLocal
from app.models import (
    Cargo,
    CasoActor,
    Entidad,
    Municipio,
    Organizacion,
    Respuesta,
)
from app.models.base import Alcance, Origen, Rol
from app.models.caso import RolActor
from tests.test_asignacion import _unidad
from tests.test_urgencias import AHORA, HOY, _add, _caso, _dem, _ev


async def _run(user, **kw):
    async with SessionLocal() as s:
        return await consultas.ejecutar(s, user, Consulta(**kw), AHORA)


async def _munis(*departamentos):
    # The rows stay in the shared catalog: a name carrying the department ("Muni La Paz") ties with
    # the real one in the normalizer's fuzzy match and makes that place ambiguous for later tests.
    filas = []
    for d in departamentos:
        tag = uuid.uuid4().hex[:5]
        filas.append(Municipio(codigo_ine="T" + tag, nombre=f"Muni {tag}", departamento=d))
    await _add(*filas)
    return filas


def _cargo(inst, **kw):
    return Cargo(nombre="Dirección X", nivel="viceministerio", institucion_id=inst.id,
                 activo=True, por_defecto=True, unidad="Unidad X", titular_nombre="Luis",
                 interno="123", celular="700", **kw)  # fmt: skip


def test_plan_rejects_unknown_query_and_unknown_municipio():
    ctx = {"departamentos": ["Potosí"], "municipios": ["Llallagua"]}
    with pytest.raises(ValidationError):
        Plan.model_validate({"consultas": [{"nombre": "sql"}]}, context=ctx)
    with pytest.raises(ValidationError):
        Plan.model_validate(
            {"consultas": [{"nombre": "bloqueos", "municipio": "Narnia"}]}, context=ctx
        )
    with pytest.raises(ValidationError):
        Plan.model_validate({"consultas": []}, context=ctx)
    p = Plan.model_validate(
        {"consultas": [{"nombre": "bloqueos", "departamento": "potosi"}]}, context=ctx
    )
    assert p.consultas[0].departamento == "Potosí"
    assert Plan.model_validate({"fuera_de_tema": True}, context=ctx).consultas == []


def test_consulta_checks_codigo_and_range():
    assert Consulta(nombre="caso", codigo="sigc-2026-t00012").codigo == "SIGC-2026-T00012"
    with pytest.raises(ValidationError):
        Consulta(nombre="caso", codigo="DROP TABLE")
    with pytest.raises(ValidationError):
        Consulta(nombre="bloqueos", desde=HOY, hasta=HOY - timedelta(days=1))
    assert Consulta(nombre="bloqueos", municipio="Narnia").municipio == "Narnia"  # no context


async def test_bloqueos_query_filters_by_departamento_and_returns_citas(institucion, make_user):
    u = await make_user(Rol.autoridad)
    potosi, paz = await _munis("Potosí", "La Paz")
    caso = await _caso(institucion)
    org = Organizacion(
        nombre_normalizado=f"Cooperativa {uuid.uuid4().hex[:6]}", origen=Origen.manual
    )
    await _add(org)
    await _add(CasoActor(caso_id=caso.id, organizacion_id=org.id, rol=RolActor.demandante))
    ev = _ev(institucion, caso, inicio=AHORA - timedelta(hours=5), municipio_ine=potosi.codigo_ine,
             personas_estimadas=300)  # fmt: skip
    otro = _ev(institucion, None, inicio=AHORA - timedelta(hours=2), municipio_ine=paz.codigo_ine)
    lev = _ev(institucion, caso, "levantado", AHORA - timedelta(days=2),
              fin=AHORA - timedelta(days=1), municipio_ine=potosi.codigo_ine)  # fmt: skip
    await _add(ev, otro, lev)

    r = await _run(u, nombre="bloqueos", departamento="Potosí")
    [f] = [f for f in r["filas"] if f["id"] in {str(ev.id), str(otro.id), str(lev.id)}]
    assert f["id"] == str(ev.id) and f["codigo_caso"] == caso.codigo
    assert (f["horas"], f["personas"], f["departamento"]) == (5.0, 300, "Potosí")
    assert f["organizacion"] == org.nombre_normalizado and f["municipio"] == potosi.nombre
    assert r["citas"] == [{"tipo": "bloqueo", "id": str(ev.id), "codigo": caso.codigo}]
    assert r["consulta"]["nombre"] == "bloqueos"

    r = await _run(u, nombre="bloqueos", estado="levantado", departamento="Potosí")
    assert [f["id"] for f in r["filas"] if f["id"] == str(lev.id)] == [str(lev.id)]
    assert all(f["estado"] == "levantado" for f in r["filas"])
    r = await _run(u, nombre="bloqueos", organizacion=org.nombre_normalizado[:-2].upper())
    assert [f["id"] for f in r["filas"]] == [str(ev.id)]


async def test_bloqueos_organizacion_matches_accented_names(institucion, make_user):
    u = await make_user(Rol.autoridad)
    caso = await _caso(institucion)
    org = Organizacion(nombre_normalizado=f"Federación de Regantes {uuid.uuid4().hex[:6]}",
                       origen=Origen.manual)  # fmt: skip
    await _add(org)
    await _add(CasoActor(caso_id=caso.id, organizacion_id=org.id, rol=RolActor.demandante))
    ev = _ev(institucion, caso, inicio=AHORA - timedelta(hours=1))
    await _add(ev)
    r = await _run(u, nombre="bloqueos", organizacion="federacion de regantes")
    assert str(ev.id) in [f["id"] for f in r["filas"]]
    r = await _run(u, nombre="bloqueos", organizacion="FEDERACIÓN_")  # "_" is literal
    assert str(ev.id) not in [f["id"] for f in r["filas"]]


async def test_plazos_query_filters_by_unidad(institucion, make_user):
    u = await make_user(Rol.autoridad)
    a, b = await _unidad(None), await _unidad(None)
    caso = await _caso(institucion)
    da = _dem(caso, HOY - timedelta(days=3), 1, entidad_responsable_id=a.id)
    db = _dem(caso, HOY - timedelta(days=2), 2, entidad_responsable_id=b.id)
    await _add(da, db)
    r = await _run(u, nombre="plazos", unidad=a.nombre.lower())
    assert [(f["id"], f["dias"], f["entidad"]) for f in r["filas"]] == [(str(da.id), 3, a.nombre)]
    assert r["citas"] == [{"tipo": "caso", "id": str(caso.id), "codigo": caso.codigo}]
    r = await _run(u, nombre="plazos", codigo=caso.codigo, estado="vencido")
    assert {f["id"] for f in r["filas"]} == {str(da.id), str(db.id)}


async def test_caso_query_never_sends_cargo_phones(institucion, make_user):
    caso = await _caso(institucion)
    d1, d2 = _dem(caso, HOY - timedelta(days=1), 1), _dem(caso, HOY + timedelta(days=9), 2)
    await _add(_cargo(institucion), d1, d2)
    await _add(Respuesta(demanda_id=d2.id, fecha=HOY, origen=Origen.manual))
    await _add(_ev(institucion, caso, inicio=AHORA - timedelta(hours=1), tramo_texto="Ruta 1"))

    [f] = (await _run(await make_user(Rol.autoridad), nombre="caso", codigo=caso.codigo))["filas"]
    assert f["lo_tiene"] == {"unidad": "Unidad X", "cargo": "Dirección X", "titular": "Luis"}
    assert [(p["numero"], p["respondido"]) for p in f["puntos"]] == [(1, False), (2, True)]
    assert "123" not in f["puntos"][0]["lo_tiene"] and "Unidad X" in f["puntos"][0]["lo_tiene"]
    assert f["eventos"][0]["donde"] == "Ruta 1"

    [f] = (await _run(await make_user(Rol.analista), nombre="caso", codigo=caso.codigo))["filas"]
    assert not {"interno", "celular"} & set(f["lo_tiene"])


async def test_casos_query_orders_by_risk_and_names_holder(institucion, make_user):
    u = await make_user(Rol.autoridad)
    bajo, alto = await _caso(institucion), await _caso(institucion)
    alto.riesgo_manual, bajo.riesgo_manual = 0.9, 0.2
    async with SessionLocal() as s:
        s.add_all([await s.merge(alto), await s.merge(bajo)])
        await s.commit()
    await _add(_cargo(institucion), _dem(alto, HOY + timedelta(days=3)))
    r = await _run(u, nombre="casos")
    ids = [f["id"] for f in r["filas"]]
    assert ids.index(str(alto.id)) < ids.index(str(bajo.id))
    f = r["filas"][ids.index(str(alto.id))]
    assert f["riesgo"] == 0.9 and f["nivel"] and "Unidad X" in f["lo_tiene"]
    assert "123" not in f["lo_tiene"]
    assert {"tipo": "caso", "id": str(alto.id), "codigo": alto.codigo} in r["citas"]


async def test_tiempos_respuesta_groups_by_unidad_with_total(institucion, make_user):
    u = await make_user(Rol.autoridad)
    unidad = await _unidad(None)
    caso = await _caso(institucion)
    d = _dem(caso, HOY, entidad_responsable_id=unidad.id, asignado_at=AHORA - timedelta(days=4))
    await _add(d)
    await _add(
        Respuesta(demanda_id=d.id, origen=Origen.manual, created_at=AHORA - timedelta(days=2))
    )
    r = await _run(u, nombre="tiempos_respuesta")
    total = {k: v for k, v in r["filas"][0].items() if k != "casos"}
    assert total == {"entidad": "Total", "respuestas": 1, "dias_promedio": 2.0,
                     "en_plazo_pct": 100.0}  # fmt: skip
    assert r["filas"][1]["entidad"] == unidad.nombre
    assert (await _run(u, nombre="tiempos_respuesta", unidad="no existe"))["filas"] == []


def test_decisiones_no_esta_en_catalogo():
    assert "decisiones" not in consultas._CATALOGO
    with pytest.raises(ValidationError):
        Consulta(nombre="decisiones")


async def test_ayer_lists_the_last_24_hours(institucion, make_user):
    u = await make_user(Rol.autoridad)
    caso = await _caso(institucion)  # created now: within 24 h of AHORA (the day before)
    r = await _run(u, nombre="ayer")
    assert any(f["caso"]["id"] == str(caso.id) for f in r["filas"])
    assert {"tipo": "caso", "id": str(caso.id), "codigo": caso.codigo} in r["citas"]


async def test_ayer_flags_truncation(institucion, make_user, monkeypatch):
    pedidos = []

    async def actividad(session, user, n):
        pedidos.append(n)
        return {"items": [{"fecha": AHORA.isoformat(), "caso": None}] * n}

    monkeypatch.setattr(consultas.tablero, "actividad", actividad)
    r = await _run(await make_user(Rol.autoridad), nombre="ayer")
    assert pedidos == [consultas.MAX_FILAS + 1]
    assert r["truncado"] is True and len(r["filas"]) == consultas.MAX_FILAS


async def test_casos_query_filters_by_case_state(institucion, make_user):
    u = await make_user(Rol.autoridad)
    atencion = await _caso(institucion, estado="en_atencion")
    cerrado = await _caso(institucion, estado="cerrado")
    mios = {str(atencion.id), str(cerrado.id)}
    for estado, esperado in (("en_atencion", atencion), ("cerrado", cerrado)):
        r = await _run(u, nombre="casos", estado=estado)
        assert [f["id"] for f in r["filas"] if f["id"] in mios] == [str(esperado.id)], estado
    r = await _run(u, nombre="casos")
    assert [f["id"] for f in r["filas"] if f["id"] in mios] == [str(atencion.id)]


async def test_queries_never_see_other_institutions(institucion, make_user):
    u = await make_user(Rol.analista)
    async with SessionLocal() as s:
        ajena = Entidad(nombre=f"Ajena {uuid.uuid4().hex[:6]}", nivel=Alcance.nacional,
                        origen=Origen.manual)  # fmt: skip
        s.add(ajena)
        await s.commit()
    caso = await _caso(ajena)
    ev = _ev(ajena, caso, inicio=AHORA - timedelta(hours=2))
    await _add(ev, _dem(caso, HOY - timedelta(days=1)))
    propio = await _caso(institucion)
    ev_propio = _ev(institucion, propio, inicio=AHORA - timedelta(hours=2))
    await _add(ev_propio, _dem(propio, HOY - timedelta(days=1)))

    assert (await _run(u, nombre="caso", codigo=caso.codigo))["filas"] == []
    assert (await _run(u, nombre="caso", codigo=propio.codigo))["filas"][0]["id"] == str(propio.id)
    for nombre in ("bloqueos", "casos", "plazos", "ayer"):
        r = await _run(u, nombre=nombre)
        assert str(caso.id) not in str(r) and str(ev.id) not in str(r), nombre
        assert str(propio.id) in str(r) or str(ev_propio.id) in str(r), nombre

    enlace = await make_user(Rol.entidad, entidad_id=(await _unidad(None)).id)
    r = await _run(enlace, nombre="bloqueos")
    assert str(ev.id) not in str(r) and str(caso.id) not in str(r)


async def test_contexto_catalogos_lists_departamentos_and_municipios():
    [m] = await _munis("Potosí")
    from app.core import memo

    memo.limpiar()
    async with SessionLocal() as s:
        ctx = await consultas.contexto_catalogos(s)
    assert "Potosí" in ctx["departamentos"] and m.nombre in ctx["municipios"]
    assert ctx["departamentos"] == sorted(set(ctx["departamentos"]))


async def test_casos_en_conflicto_counts_the_conflict_alert(institucion, make_user):
    """B4-26: «en conflicto» = services/consultas.en_conflicto_sql, like the panel."""
    from app.models import Alerta  # noqa: PLC0415
    from app.models.alerta import NivelAlerta, TipoAlerta  # noqa: PLC0415

    u = await make_user(Rol.autoridad)
    [m] = await _munis("Oruro")
    marcado = await _caso(institucion, m.codigo_ine, estado="en_atencion")
    tranquilo = await _caso(institucion, m.codigo_ine, estado="en_atencion")
    await _add(Alerta(tipo=TipoAlerta.alerta_conflicto, nivel=NivelAlerta.critica,
                      objeto_tipo="caso", objeto_id=marcado.id))  # fmt: skip
    r = await _run(u, nombre="casos", estado="conflicto", municipio=m.nombre)
    assert [f["id"] for f in r["filas"]] == [str(marcado.id)]
    assert str(tranquilo.id) not in str(r)


async def test_plazos_por_vencer_is_48_hours_and_skips_closed_cases(institucion, make_user):
    """B4-26: «por vencer» = 48 h like Hoy; a closed case's pendings are not urgent, a watched
    case's are (caso_no_cerrado_sql)."""
    u = await make_user(Rol.autoridad)
    caso = await _caso(institucion, estado="en_atencion")
    cerrado = await _caso(institucion, estado="cerrado")
    vigilado = await _caso(institucion, estado="vigilancia")
    pronto = _dem(caso, HOY + timedelta(days=2), 1)
    luego = _dem(caso, HOY + timedelta(days=4), 2)
    viejo = _dem(cerrado, HOY - timedelta(days=3), 1)
    visto = _dem(vigilado, HOY - timedelta(days=3), 1)
    await _add(pronto, luego, viejo, visto)
    r = await _run(u, nombre="plazos", estado="por_vencer", codigo=caso.codigo)
    assert [f["id"] for f in r["filas"]] == [str(pronto.id)]
    for k, esperado in ((cerrado, []), (vigilado, [str(visto.id)])):
        r = await _run(u, nombre="plazos", estado="vencido", codigo=k.codigo)
        assert [f["id"] for f in r["filas"]] == esperado, k.estado


async def test_results_carry_the_total_beyond_the_cut(institucion, make_user):
    """B4-26: cut at MAX_FILAS, but the model gets the total («15 de 17»)."""
    u = await make_user(Rol.autoridad)
    [m] = await _munis("Oruro")
    n = consultas.MAX_FILAS + 2
    await _add(*[_ev(institucion, None, inicio=AHORA - timedelta(hours=1),
                     municipio_ine=m.codigo_ine) for _ in range(n)])  # fmt: skip
    r = await _run(u, nombre="bloqueos", municipio=m.nombre)
    assert len(r["filas"]) == consultas.MAX_FILAS and r["total"] == n and r["truncado"]
    for _ in range(n):
        await _caso(institucion, m.codigo_ine, estado="en_atencion")
    r = await _run(u, nombre="casos", municipio=m.nombre)
    assert len(r["filas"]) == consultas.MAX_FILAS and r["total"] == n


async def test_same_named_municipios_are_never_mixed(institucion, make_user):
    """B4-26: the name resolves to INE codes; a repeated name needs the department."""
    u = await make_user(Rol.autoridad)
    nombre = f"Muni rep{uuid.uuid4().hex[:5]}"
    a = Municipio(codigo_ine="T" + uuid.uuid4().hex[:5], nombre=nombre, departamento="Potosí")
    b = Municipio(codigo_ine="T" + uuid.uuid4().hex[:5], nombre=nombre, departamento="La Paz")
    await _add(a, b)
    ea = _ev(institucion, None, inicio=AHORA - timedelta(hours=1), municipio_ine=a.codigo_ine)
    eb = _ev(institucion, None, inicio=AHORA - timedelta(hours=1), municipio_ine=b.codigo_ine)
    await _add(ea, eb)
    r = await _run(u, nombre="bloqueos", municipio=nombre)
    assert r["filas"] == [] and "La Paz" in r["aviso"] and "Potosí" in r["aviso"]
    r = await _run(u, nombre="bloqueos", municipio=nombre, departamento="Potosí")
    assert [f["id"] for f in r["filas"]] == [str(ea.id)]
    assert r["filas"][0]["municipio_ine"] == a.codigo_ine


async def test_tiempos_respuesta_cite_their_cases(institucion, make_user):
    """B4-30: every figure says which cases it comes from."""
    u = await make_user(Rol.autoridad)
    unidad = await _unidad(None)
    caso = await _caso(institucion)
    d = _dem(caso, HOY, entidad_responsable_id=unidad.id, asignado_at=AHORA - timedelta(days=4))
    await _add(d)
    await _add(
        Respuesta(demanda_id=d.id, origen=Origen.manual, created_at=AHORA - timedelta(days=2))
    )
    r = await _run(u, nombre="tiempos_respuesta", unidad=unidad.nombre)
    cita = {"tipo": "caso", "id": str(caso.id), "codigo": caso.codigo}
    assert r["citas"] == [cita]
    assert [f["casos"] for f in r["filas"]] == [[cita], [cita]]  # Total and the unit


async def test_unknown_unidad_is_not_free_text(institucion, make_user):
    """B4-30 (rule 4): the unit resolves to an Entidad of the catalog, with its units below;
    an unknown one is said, never matched as a substring."""
    u = await make_user(Rol.autoridad)
    padre = await _unidad(None)
    hija = await _unidad(padre.id)
    caso = await _caso(institucion)
    d = _dem(caso, HOY - timedelta(days=1), 1, entidad_responsable_id=hija.id)
    await _add(d)
    for nombre in ("plazos", "tiempos_respuesta", "escalamientos"):
        r = await _run(u, nombre=nombre, unidad="Unidad que no existe")
        assert r["filas"] == [] and "No conozco la unidad" in r["aviso"], nombre
    r = await _run(u, nombre="plazos", unidad=padre.nombre.upper())
    assert [f["id"] for f in r["filas"]] == [str(d.id)]
    r = await _run(u, nombre="plazos", unidad=padre.nombre[:-2])  # a fragment is not a unit
    assert r["filas"] == [] and "aviso" in r


async def test_casos_filter_by_sector(institucion, make_user):
    """B4-30: the sector filter of the design, against the closed catalog."""
    from sqlalchemy import select  # noqa: PLC0415

    from app.models import Sector  # noqa: PLC0415

    async with SessionLocal() as s:
        sector = (await s.scalars(select(Sector).order_by(Sector.codigo).limit(1))).one()
    u = await make_user(Rol.autoridad)
    [m] = await _munis("Oruro")
    con = await _caso(institucion, m.codigo_ine, estado="en_atencion")
    sin = await _caso(institucion, m.codigo_ine, estado="en_atencion")
    async with SessionLocal() as s:
        (await s.get(type(con), con.id)).sector_id = sector.codigo
        await s.commit()
    r = await _run(u, nombre="casos", municipio=m.nombre, sector=sector.nombre)
    assert [f["id"] for f in r["filas"]] == [str(con.id)] and str(sin.id) not in str(r)
    ctx = {"departamentos": [], "municipios": [], "sectores": [sector.nombre]}
    with pytest.raises(ValidationError):
        Plan.model_validate({"consultas": [{"nombre": "casos", "sector": "Narnia"}]}, context=ctx)
    p = Plan.model_validate(
        {"consultas": [{"nombre": "casos", "sector": sector.nombre.upper()}]}, context=ctx
    )
    assert p.consultas[0].sector == sector.nombre


async def test_escalamientos_lists_open_ones_with_citas(institucion, make_user):
    """B4-30: the escalations query of the design (no decisions: removed 11/11)."""
    from app.models import Escalamiento  # noqa: PLC0415

    u = await make_user(Rol.autoridad)
    caso = await _caso(institucion, estado="escalado")
    cerrado = await _caso(institucion, estado="cerrado")
    d, dc = _dem(caso, HOY - timedelta(days=9)), _dem(cerrado, HOY - timedelta(days=9))
    await _add(d, dc)

    def _esc(k, obj, **kw):
        return Escalamiento(caso_id=k.id, objeto_tipo="demanda", objeto_id=obj.id,
                            motivo="plazo_vencido", escalon=2,
                            iniciado_at=AHORA - timedelta(days=3), **kw)  # fmt: skip

    abierto = _esc(caso, d)
    await _add(abierto, _esc(cerrado, dc))
    r = await _run(u, nombre="escalamientos", codigo=caso.codigo)
    [f] = r["filas"]
    assert (f["id"], f["caso_codigo"], f["escalon"], f["dias"]) == (
        str(abierto.id),
        caso.codigo,
        2,
        3,
    )
    assert f["en_gabinete"] is False
    assert r["citas"] == [{"tipo": "caso", "id": str(caso.id), "codigo": caso.codigo}]
    assert (await _run(u, nombre="escalamientos", codigo=cerrado.codigo))["filas"] == []


async def test_bloqueos_activos_use_the_shared_definition(institucion, make_user):
    """B4-26: a closed case's measure is not an active blockade (bloqueo_activo_sql)."""
    u = await make_user(Rol.autoridad)
    [m] = await _munis("Oruro")
    cerrado = await _caso(institucion, estado="cerrado")
    vigilado = await _caso(institucion, estado="vigilancia")
    ev_c = _ev(institucion, cerrado, inicio=AHORA - timedelta(hours=1), municipio_ine=m.codigo_ine)
    ev_v = _ev(institucion, vigilado, "intermitente", AHORA - timedelta(hours=1),
               municipio_ine=m.codigo_ine)  # fmt: skip
    await _add(ev_c, ev_v)
    for estado in ("activo", None):
        r = await _run(u, nombre="bloqueos", estado=estado, municipio=m.nombre)
        assert [f["id"] for f in r["filas"]] == [str(ev_v.id)], estado


async def test_caso_query_counts_answered_like_hoy(institucion, make_user):
    """Review 5: one rule for «respondido» (urgencias): not the reply of a unit that no longer
    holds the point, nor one judged to fall short."""
    import uuid  # noqa: PLC0415

    from app.models import Entidad  # noqa: PLC0415
    from app.models.base import Alcance  # noqa: PLC0415

    caso = await _caso(institucion)
    antes, ahora_ = (
        Entidad(id=uuid.uuid4(), nombre=f"Unidad {n} {uuid.uuid4().hex[:4]}",
                nivel=Alcance.nacional, origen=Origen.manual, padre_id=institucion.id)
        for n in ("anterior", "actual")
    )  # fmt: skip
    await _add(antes, ahora_)
    asignado = AHORA - timedelta(days=10)
    ds = [
        _dem(caso, HOY + timedelta(days=9), n, id=uuid.uuid4(),
             entidad_responsable_id=ahora_.id, asignado_at=asignado)
        for n in (1, 2, 3)
    ]  # fmt: skip
    await _add(*ds)
    dia = HOY - timedelta(days=5)
    await _add(
        Respuesta(demanda_id=ds[0].id, entidad_id=antes.id, fecha=dia, origen=Origen.manual),
        Respuesta(demanda_id=ds[1].id, entidad_id=ahora_.id, fecha=dia, origen=Origen.manual,
                  evaluacion={"resultado": "parcial"}),
        Respuesta(demanda_id=ds[2].id, entidad_id=ahora_.id, fecha=dia, origen=Origen.manual),
    )  # fmt: skip
    [f] = (await _run(await make_user(Rol.autoridad), nombre="caso", codigo=caso.codigo))["filas"]
    assert [(p["numero"], p["respondido"]) for p in f["puntos"]] == [
        (1, False), (2, False), (3, True)
    ]  # fmt: skip
