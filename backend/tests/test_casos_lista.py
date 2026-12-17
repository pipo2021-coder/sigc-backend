"""Case list (screen option A): risk, demanding organization, deadlines and quick filters."""

import uuid
from datetime import timedelta

from app.agents.riesgo import rubrica
from app.core.dates import hoy_la_paz
from app.core.db import SessionLocal
from app.models import Acuerdo, CasoActor, Compromiso, Demanda, Entidad, Organizacion, Seguimiento
from app.models.base import Alcance, Origen, Rol
from app.models.caso import RolActor, TipoOrigen
from app.models.demanda import EstadoCompromiso, EstadoDemanda
from tests.conftest import login
from tests.test_tablero import _nuevo_caso


async def _datos(institucion):
    """A case in conflict with one overdue and one due-soon demand, and a closed one."""
    hoy = hoy_la_paz()
    marca = uuid.uuid4().hex[:6]
    async with SessionLocal() as s:
        conflicto = _nuevo_caso(institucion.id, TipoOrigen.pliego, "conflicto", "confrontacion")
        conflicto.titulo = f"Represa {marca}"
        cerrado = _nuevo_caso(institucion.id, TipoOrigen.pliego, "cerrado")
        cerrado.titulo = f"Pozo {marca}"
        org = Organizacion(nombre_normalizado=f"Regantes {marca}", alias=[], origen=Origen.manual)
        ent = Entidad(nombre=f"Ent {marca}", nivel=Alcance.nacional, origen=Origen.manual)
        s.add_all([conflicto, cerrado, org, ent])
        await s.flush()
        s.add_all([
            CasoActor(caso_id=conflicto.id, organizacion_id=org.id, rol=RolActor.demandante),
            Demanda(caso_id=conflicto.id, numero=1, texto="Vencida", plazo=hoy - timedelta(days=3),
                    entidad_responsable_id=ent.id, origen=Origen.manual),
            Demanda(caso_id=conflicto.id, numero=2, texto="Pronto", plazo=hoy + timedelta(days=2),
                    entidad_responsable_id=ent.id, origen=Origen.manual),
        ])  # fmt: skip
        await s.commit()
        return marca, conflicto.id, cerrado.id


async def test_listado_trae_riesgo_organizacion_y_plazos(client, institucion, make_user):
    marca, conflicto, _ = await _datos(institucion)
    await login(client, (await make_user(Rol.analista)).email)
    r = (await client.get("/api/casos", params={"q": f"Represa {marca}"})).json()
    (item,) = r["items"]
    assert item["id"] == str(conflicto)
    assert item["organizacion"] == f"Regantes {marca}"
    assert item["riesgo"] == 0.6  # from the phase (confrontación), nothing calculated yet
    assert item["plazos"] == {"vencidos": 1, "por_vencer": 1}


async def test_filtros_rapidos_y_conteos(client, institucion, make_user):
    marca, conflicto, cerrado = await _datos(institucion)
    await login(client, (await make_user(Rol.analista)).email)

    async def ids(**p):
        r = (await client.get("/api/casos", params={"q": marca, **p})).json()
        return {i["id"] for i in r["items"]}, r["conteos"]

    activos, conteos = await ids(activos="true")
    assert activos == {str(conflicto)}  # a closed case is not active
    assert (await ids(vencidos="true"))[0] == {str(conflicto)}
    assert (await ids(estado="cerrado"))[0] == {str(cerrado)}
    # Counts follow the search but ignore the quick filter, so every chip keeps its number.
    assert conteos == {"activos": 1, "vencidos": 1, "conflicto": 1, "vigilancia": 0, "cerrado": 1}


async def _matriz(institucion):
    """Four active cases with phase, trend, start date and follow-ups, for the matrix."""
    hoy = hoy_la_paz()
    marca = uuid.uuid4().hex[:6]
    datos = [  # (fase, tendencia, days since it started)
        ("manifiesta", "crece", 10),
        ("crisis", "decrece", 40),
        ("crisis", "crece", 5),
        (None, None, 200),
    ]
    async with SessionLocal() as s:
        casos = []
        for fase, tendencia, dias in datos:
            c = _nuevo_caso(institucion.id, TipoOrigen.pliego, "conflicto", fase)
            c.titulo, c.tendencia = f"Matriz {marca}", tendencia
            c.fecha_inicio = hoy - timedelta(days=dias)
            casos.append(c)
        s.add_all(casos)
        await s.flush()
        s.add_all([
            Seguimiento(caso_id=casos[0].id, fecha=hoy - timedelta(days=9), situacion="Carta",
                        origen=Origen.manual),
            Seguimiento(caso_id=casos[0].id, fecha=hoy - timedelta(days=2), situacion="Marcha",
                        origen=Origen.manual),
            Seguimiento(caso_id=casos[0].id, fecha=None, situacion="Sin fecha",
                        origen=Origen.manual),
        ])  # fmt: skip
        await s.commit()
        return marca, [str(c.id) for c in casos], hoy


async def test_matriz_ordena_por_fase_y_tendencia_y_trae_ultimo_seguimiento(
    client, institucion, make_user
):
    marca, (manif, crisis_baja, crisis_sube, sin_fase), hoy = await _matriz(institucion)
    await login(client, (await make_user(Rol.analista)).email)
    r = (await client.get("/api/casos", params={"q": f"Matriz {marca}", "orden": "matriz"})).json()
    assert [i["id"] for i in r["items"]] == [crisis_sube, crisis_baja, manif, sin_fase]
    primero = next(i for i in r["items"] if i["id"] == manif)
    # The latest dated follow-up wins; an undated one never hides it.
    assert primero["ultimo_seguimiento"] == {
        "fecha": (hoy - timedelta(days=2)).isoformat(),
        "situacion": "Marcha",
    }
    assert r["items"][0]["ultimo_seguimiento"] is None


async def test_matriz_filtra_por_tendencia_y_fechas(client, institucion, make_user):
    marca, (manif, crisis_baja, crisis_sube, sin_fase), hoy = await _matriz(institucion)
    await login(client, (await make_user(Rol.analista)).email)

    async def ids(**p):
        r = await client.get("/api/casos", params={"q": f"Matriz {marca}", **p})
        assert r.status_code == 200, r.text
        return {i["id"] for i in r.json()["items"]}

    assert await ids(tendencia="crece") == {manif, crisis_sube}
    desde = (hoy - timedelta(days=30)).isoformat()
    assert await ids(desde=desde) == {manif, crisis_sube}
    assert await ids(hasta=(hoy - timedelta(days=30)).isoformat()) == {crisis_baja, sin_fase}
    assert await ids(desde=desde, hasta=(hoy - timedelta(days=7)).isoformat()) == {manif}
    r = await client.get("/api/casos", params={"tendencia": "inventada"})
    assert r.status_code == 422  # closed catalogs


async def test_filtra_por_municipio(client, institucion, make_user):
    marca = uuid.uuid4().hex[:6]
    async with SessionLocal() as s:
        sucre = _nuevo_caso(institucion.id, TipoOrigen.pliego, "conflicto", None, "010101")
        otro = _nuevo_caso(institucion.id, TipoOrigen.pliego, "conflicto", None, "030101")
        sucre.titulo = otro.titulo = f"Municipio {marca}"
        s.add_all([sucre, otro])
        await s.commit()
    await login(client, (await make_user(Rol.analista)).email)
    r = await client.get("/api/casos", params={"q": marca, "municipio": "010101"})
    assert [i["id"] for i in r.json()["items"]] == [str(sucre.id)]
    assert (await client.get("/api/casos", params={"municipio": "999999"})).status_code == 422


async def test_listado_trae_nivel_del_agente(client, institucion, make_user):
    marca = uuid.uuid4().hex[:6]
    agente = _nuevo_caso(institucion.id, TipoOrigen.pliego, "conflicto", "latente")
    agente.titulo = f"Nivel {marca} a"
    agente.riesgo_calculado, agente.riesgo_nivel, agente.riesgo_estado = 0.62, "alto", "validado"
    formula = _nuevo_caso(institucion.id, TipoOrigen.pliego, "conflicto", "latente")
    formula.titulo = f"Nivel {marca} b"
    manual = _nuevo_caso(institucion.id, TipoOrigen.pliego, "conflicto", "latente")
    manual.titulo = f"Nivel {marca} c"
    manual.riesgo_calculado, manual.riesgo_nivel, manual.riesgo_estado = 0.62, "alto", "validado"
    manual.riesgo_manual = 0.1
    async with SessionLocal() as s:
        s.add_all([agente, formula, manual])
        await s.commit()
    await login(client, (await make_user(Rol.analista)).email)
    r = (await client.get("/api/casos", params={"q": f"Nivel {marca}"})).json()
    niveles = {i["titulo"][-1]: i["riesgo_nivel"] for i in r["items"]}
    # In words like the ficha: manual priority and formula-only cases take the rubric's level.
    assert niveles == {"a": "alto", "b": rubrica.nivel_de(0.2), "c": rubrica.nivel_de(0.1)}


async def test_el_caso_tocado_mas_recientemente_va_primero(client, institucion, make_user):
    """orden=movimiento: a case born days ago but touched a minute ago leads."""
    hoy = hoy_la_paz()
    marca = uuid.uuid4().hex[:6]
    async with SessionLocal() as s:
        nuevo = _nuevo_caso(institucion.id, TipoOrigen.pliego, "derivado")
        nuevo.titulo, nuevo.fecha_inicio = f"Flujo {marca} nuevo", hoy
        viejo = _nuevo_caso(institucion.id, TipoOrigen.pliego, "conflicto")
        viejo.titulo, viejo.fecha_inicio = f"Flujo {marca} viejo", hoy - timedelta(days=10)
        s.add_all([nuevo, viejo])
        await s.flush()
        viejo.updated_at = nuevo.updated_at + timedelta(minutes=1)
        await s.commit()
    await login(client, (await make_user(Rol.analista)).email)
    params = {"q": f"Flujo {marca}", "orden": "movimiento"}
    r = (await client.get("/api/casos", params=params)).json()
    assert [c["titulo"] for c in r["items"]] == [f"Flujo {marca} viejo", f"Flujo {marca} nuevo"]


async def test_enlace_cuenta_solo_su_unidad(client, institucion, make_user):
    """A liaison sees only its own unit's deadlines in the list, the chip and its filter."""
    hoy = hoy_la_paz()
    marca = uuid.uuid4().hex[:6]
    async with SessionLocal() as s:
        caso = _nuevo_caso(institucion.id, TipoOrigen.pliego, "en_atencion")
        caso.titulo = f"Enlace {marca}"
        a = Entidad(nombre=f"Unidad A {marca}", nivel=Alcance.nacional, origen=Origen.manual)
        b = Entidad(nombre=f"Unidad B {marca}", nivel=Alcance.nacional, origen=Origen.manual)
        s.add_all([caso, a, b])
        await s.flush()
        propia = Demanda(caso_id=caso.id, numero=1, texto="De A", plazo=hoy - timedelta(days=2),
                         entidad_responsable_id=a.id, origen=Origen.manual)  # fmt: skip
        s.add_all([
            propia,
            Demanda(caso_id=caso.id, numero=2, texto="De B", plazo=hoy - timedelta(days=2),
                    entidad_responsable_id=b.id, origen=Origen.manual),
        ])  # fmt: skip
        await s.commit()
    enlace = await make_user(Rol.entidad, entidad_id=a.id)
    analista = await make_user(Rol.analista)

    async def lista(email, **p):
        await login(client, email)
        return (await client.get("/api/casos", params={"q": f"Enlace {marca}", **p})).json()

    r = await lista(enlace.email)
    assert r["items"][0]["plazos"]["vencidos"] == 1
    assert r["conteos"]["vencidos"] == 1
    assert [i["id"] for i in (await lista(enlace.email, vencidos="true"))["items"]] == [
        str(caso.id)
    ]
    async with SessionLocal() as s:
        (await s.get(Demanda, propia.id)).estado = EstadoDemanda.cumplida
        await s.commit()
    r = await lista(enlace.email, vencidos="true")
    assert r["items"] == [] and r["conteos"]["vencidos"] == 0
    r = await lista(analista.email, vencidos="true")
    assert [i["id"] for i in r["items"]] == [str(caso.id)]
    assert r["items"][0]["plazos"]["vencidos"] == 1


async def _un_caso(institucion, prefijo, **campos):
    marca = f"{prefijo} {uuid.uuid4().hex[:6]}"
    caso = _nuevo_caso(institucion.id, TipoOrigen.pliego, "en_atencion")
    caso.titulo = marca
    for k, v in campos.items():
        setattr(caso, k, v)
    async with SessionLocal() as s:
        s.add(caso)
        await s.commit()
    return marca, caso


async def test_riesgo_nivel_con_prioridad_manual(client, institucion, make_user):
    marca, caso = await _un_caso(institucion, "Manual", riesgo_manual=0.3, riesgo_nivel="alto",
                                 riesgo_calculado=0.8, riesgo_estado="validado")  # fmt: skip
    await login(client, (await make_user(Rol.analista)).email)
    (item,) = (await client.get("/api/casos", params={"q": marca})).json()["items"]
    assert item["riesgo_nivel"] == rubrica.nivel_de(0.3)
    ficha = (await client.get(f"/api/casos/{caso.id}")).json()
    assert ficha["riesgo"]["nivel"] == item["riesgo_nivel"]


async def test_riesgo_nivel_solo_formula(client, institucion, make_user):
    marca, _ = await _un_caso(institucion, "Formula", riesgo_calculado=0.75)
    await login(client, (await make_user(Rol.analista)).email)
    (item,) = (await client.get("/api/casos", params={"q": marca})).json()["items"]
    assert item["riesgo_nivel"] == rubrica.nivel_de(0.75)


async def test_orden_mas_recientes_por_creacion(client, institucion, make_user):
    """Newest first means created last; the last touched leads only with orden=movimiento."""
    marca = f"Recientes {uuid.uuid4().hex[:6]}"
    async with SessionLocal() as s:
        viejo = _nuevo_caso(institucion.id, TipoOrigen.pliego, "en_atencion")
        nuevo = _nuevo_caso(institucion.id, TipoOrigen.pliego, "en_atencion")
        viejo.titulo, nuevo.titulo = f"{marca} viejo", f"{marca} nuevo"
        s.add_all([viejo, nuevo])
        await s.flush()
        viejo.created_at = nuevo.created_at - timedelta(days=3)
        viejo.updated_at = nuevo.updated_at + timedelta(minutes=1)
        await s.commit()
    await login(client, (await make_user(Rol.analista)).email)

    async def titulos(**p):
        r = (await client.get("/api/casos", params={"q": marca, **p})).json()
        return [c["titulo"] for c in r["items"]]

    assert await titulos() == [f"{marca} nuevo", f"{marca} viejo"]
    assert await titulos(orden="movimiento") == [f"{marca} viejo", f"{marca} nuevo"]


async def test_compromiso_incumplido_vencido_cuenta(client, institucion, make_user):
    """An overdue commitment already marked unfulfilled is still overdue (COMPROMISO_VENCIBLE)."""
    hoy = hoy_la_paz()
    marca = uuid.uuid4().hex[:6]
    async with SessionLocal() as s:
        caso = _nuevo_caso(institucion.id, TipoOrigen.acuerdo, "acuerdo")
        caso.titulo = f"Incumplido {marca}"
        s.add(caso)
        await s.flush()
        acta = Acuerdo(caso_id=caso.id, origen=Origen.manual)
        s.add(acta)
        await s.flush()
        s.add(Compromiso(acuerdo_id=acta.id, texto="Vencido", origen=Origen.manual,
                         fecha_limite=hoy - timedelta(days=5),
                         estado=EstadoCompromiso.incumplido))  # fmt: skip
        await s.commit()
    await login(client, (await make_user(Rol.analista)).email)
    r = (await client.get("/api/casos", params={"q": marca, "vencidos": "true"})).json()
    assert [i["id"] for i in r["items"]] == [str(caso.id)]
    assert r["items"][0]["plazos"]["vencidos"] == 1 and r["conteos"]["vencidos"] == 1
