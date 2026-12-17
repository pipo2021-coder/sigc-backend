"""Block 4, Tablero + Matriz: findings of the independent review round (12/11/2026)."""

import uuid
from datetime import datetime, timedelta

from sqlalchemy import event, select, update

from app.core.dates import LA_PAZ, hoy_la_paz
from app.core.db import SessionLocal, engine
from app.models import (
    Acuerdo,
    Alerta,
    Auditoria,
    Caso,
    Compromiso,
    Demanda,
    Entidad,
    Evento,
    Propuesta,
    Seguimiento,
)
from app.models.alerta import NivelAlerta, TipoAlerta
from app.models.base import Alcance, Origen, Rol
from app.models.caso import TipoOrigen
from app.models.demanda import EstadoCompromiso, EstadoDemanda
from app.models.escalamiento import Aviso
from app.models.propuesta import EstadoPropuesta
from app.services import matriz
from app.services.reversion import MARCA
from tests.conftest import login
from tests.test_carga_codice import duena  # noqa: F401 (fixture)
from tests.test_matriz_b4 import _caso_clasificado_por_sistema
from tests.test_panorama import _limpiar  # noqa: F401  (autouse: drops its PRISMA test projects)
from tests.test_tablero import _guardar, _nuevo_caso

# --- R3: the AI mark of the matrix in a fixed number of queries


async def _consultas_de_la_marca(institucion, n: int) -> tuple[int, int]:
    """Statements `puesto_por_ia` runs for `n` cases whose phase the system put through a
    proposal (the costly path: audit mark, validation, follow-ups), and how many it marks."""
    ids = []
    for _ in range(n):
        caso, sistema, fila = await _caso_clasificado_por_sistema(institucion, uuid.uuid4().hex[:6])
        p = Propuesta(
            id=uuid.uuid4(), agente="classifier", version_prompt="v1", objeto_tipo="caso",
            objeto_id=caso.id, contenido={"clasificacion": {"fase": "crisis"}},
            estado=EstadoPropuesta.aprobada, aprobada_por_sistema=True,
        )  # fmt: skip
        await _guardar(p)
        await _guardar(
            Auditoria(
                usuario_id=sistema.id, accion=MARCA, objeto_tipo="propuesta",
                objeto_id=str(p.id), despues={"auditoria": [str(fila)]},
            )
        )  # fmt: skip
        ids.append(caso.id)
    cuenta = 0

    def contar(*_):
        nonlocal cuenta
        cuenta += 1

    async with SessionLocal() as s:
        casos = list(await s.scalars(select(Caso).where(Caso.id.in_(ids))))
        event.listen(engine.sync_engine, "before_cursor_execute", contar)
        try:
            marcas = await matriz.puesto_por_ia(s, casos)
        finally:
            event.remove(engine.sync_engine, "before_cursor_execute", contar)
    return cuenta, sum(m["fase"] for m in marcas.values())


async def test_ai_mark_costs_the_same_for_two_cases_as_for_six(institucion):
    dos, marcadas_2 = await _consultas_de_la_marca(institucion, 2)
    seis, marcadas_6 = await _consultas_de_la_marca(institucion, 6)
    assert (marcadas_2, marcadas_6) == (2, 6)
    assert dos == seis <= 8


# --- R4: the matrix pages by a stable order


async def test_matrix_order_does_not_move_when_a_case_is_touched(client, institucion, make_user):
    """Offset paging: a case updated between two requests must not jump to another page."""
    marca = uuid.uuid4().hex[:6]
    casos = [_nuevo_caso(institucion.id, TipoOrigen.pliego, "conflicto", "crisis") for _ in "abc"]
    for c in casos:
        c.titulo, c.tendencia = f"Orden {marca}", "crece"
    await _guardar(*casos)
    await login(client, (await make_user(Rol.analista)).email)

    async def orden():
        r = await client.get("/api/casos", params={"q": f"Orden {marca}", "orden": "matriz"})
        return [i["id"] for i in r.json()["items"]]

    antes = await orden()
    async with SessionLocal() as s:  # the last one of the list is edited now
        await s.execute(
            update(Caso)
            .where(Caso.id == uuid.UUID(antes[-1]))
            .values(updated_at=datetime.now(LA_PAZ) + timedelta(minutes=5))
        )
        await s.commit()
    assert await orden() == antes


# --- R6: «Cumplimiento por entidad» adds up


async def test_cumplimiento_columns_add_up_and_match_the_overdue_figures(
    client, institucion, make_user
):
    """Cumplidos + en curso + vencidos = total. A rejected point is not «en curso», an answered
    one counts by its open fulfilment commitments, nothing pending of a closed case counts, and
    the overdue ones of an enlace's row are his two overdue figures."""
    hoy = hoy_la_paz()
    vencido, pronto = hoy - timedelta(days=2), hoy + timedelta(days=5)
    async with SessionLocal() as s:
        ent = Entidad(nombre="Unidad suma B4", nivel=Alcance.nacional, origen=Origen.manual)
        s.add(ent)
        await s.flush()
        vivo = _nuevo_caso(institucion.id, TipoOrigen.pliego, "en_atencion")
        cerrado = _nuevo_caso(institucion.id, TipoOrigen.pliego, "cerrado")
        s.add_all([vivo, cerrado])
        await s.flush()
        cumpl = Acuerdo(
            id=uuid.uuid4(), caso_id=vivo.id, es_cumplimiento=True, origen=Origen.manual
        )
        s.add(cumpl)
        await s.flush()

        def punto(caso, n, plazo, estado=EstadoDemanda.pendiente):
            return Demanda(
                id=uuid.uuid4(), caso_id=caso.id, numero=n, texto=f"D{n}", plazo=plazo,
                estado=estado, entidad_responsable_id=ent.id, origen=Origen.manual,
            )  # fmt: skip

        atendida = punto(vivo, 4, vencido, EstadoDemanda.atendida)
        s.add_all(
            [
                punto(vivo, 1, vencido),  # vencido
                punto(vivo, 2, pronto),  # en curso
                punto(vivo, 3, vencido, EstadoDemanda.cumplida),  # cumplido
                atendida,  # counts by its fulfilment commitments
                punto(vivo, 5, vencido, EstadoDemanda.rechazada),  # in no column
                punto(cerrado, 1, vencido),  # pending of a closed case: in no column
                punto(cerrado, 2, vencido, EstadoDemanda.cumplida),  # fulfilled stays fulfilled
            ]
        )
        await s.flush()
        s.add_all(
            [
                Compromiso(
                    acuerdo_id=cumpl.id, demanda_id=atendida.id, texto="Promesa vencida",
                    fecha_limite=vencido, entidad_responsable_id=ent.id, origen=Origen.manual,
                ),
                Compromiso(
                    acuerdo_id=cumpl.id, demanda_id=atendida.id, texto="Promesa hecha",
                    fecha_limite=vencido, estado=EstadoCompromiso.cumplido,
                    entidad_responsable_id=ent.id, origen=Origen.manual,
                ),
            ]
        )  # fmt: skip
        await s.commit()
    await login(client, (await make_user(Rol.entidad, entidad_id=ent.id)).email)
    t = (await client.get("/api/tablero")).json()
    (fila,) = t["cumplimiento_por_entidad"]
    assert fila == {
        "entidad": "Unidad suma B4", "total": 5, "cumplidos": 2, "en_curso": 1, "vencidos": 2,
    }  # fmt: skip
    i = t["indicadores"]
    assert fila["vencidos"] == i["demandas_vencidas"] + i["compromisos_vencidos"] == 2


# --- R7: «Alertas» with a departamento keeps every alert of its cases


async def test_departamento_keeps_alerts_of_notices_followups_proposals_and_loose_blockades(
    client, institucion, make_user
):
    potosi = _nuevo_caso(institucion.id, TipoOrigen.pliego, "en_atencion", municipio="050101")
    sucre = _nuevo_caso(institucion.id, TipoOrigen.pliego, "en_atencion", municipio="010101")
    await _guardar(potosi, sucre)
    analista = await make_user(Rol.analista)

    def de(caso):
        return [
            Aviso(id=uuid.uuid4(), caso_id=caso.id, canal="email", destino="x@b4.test", texto="t"),
            Seguimiento(id=uuid.uuid4(), caso_id=caso.id, situacion="s", origen=Origen.manual),
            Propuesta(
                id=uuid.uuid4(), agente="riesgo", version_prompt="v1", objeto_tipo="riesgo",
                objeto_id=caso.id, contenido={}, estado=EstadoPropuesta.pendiente,
            ),
            Propuesta(
                id=uuid.uuid4(), agente="detector", version_prompt="v1", objeto_tipo="respuesta",
                contenido={"caso_id": str(caso.id)}, estado=EstadoPropuesta.pendiente,
            ),
        ]  # fmt: skip

    def suelto(ine):
        return Evento(
            id=uuid.uuid4(), tipo_evento_id="bloqueo", estado="activo", origen=Origen.manual,
            institucion_id=institucion.id, municipio_ine=ine,
        )  # fmt: skip

    de_potosi, de_sucre = [*de(potosi), suelto("050101")], [*de(sucre), suelto("010101")]
    await _guardar(*de_potosi, *de_sucre)
    tipos = ("aviso", "seguimiento", "propuesta", "propuesta", "evento")

    def alertas(objetos):
        return [
            Alerta(
                tipo=TipoAlerta.alerta_conflicto, nivel=NivelAlerta.advertencia, objeto_tipo=tipo,
                objeto_id=o.id, destinatarios=[{"usuario_id": str(analista.id)}],
            )
            for tipo, o in zip(tipos, objetos, strict=True)
        ]  # fmt: skip

    await _guardar(*alertas(de_potosi), *alertas(de_sucre))
    await login(client, analista.email)
    t = (await client.get("/api/tablero", params={"departamento": "Potosí"})).json()
    assert sorted(a["objeto_tipo"] for a in t["alertas_recientes"]) == sorted(tipos)
    todas = (await client.get("/api/tablero")).json()
    assert len(todas["alertas_recientes"]) == 10
