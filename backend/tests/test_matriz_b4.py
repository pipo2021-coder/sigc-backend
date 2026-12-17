"""Block 4 review fixes on the Matriz (B4-48, B4-52)."""

import uuid
from datetime import datetime, time, timedelta

from app.core.context import user_id_var
from app.core.dates import LA_PAZ, hoy_la_paz
from app.core.db import SessionLocal
from app.models import Auditoria, Caso, Propuesta, Seguimiento
from app.models.base import Origen, Rol
from app.models.caso import TipoOrigen
from app.models.propuesta import EstadoPropuesta
from app.services.aprobacion_automatica import CONFIRMAR_APLICADO, usuario_sistema
from app.services.reversion import MARCA
from tests.conftest import login
from tests.test_tablero import _guardar, _nuevo_caso


async def test_date_filter_falls_back_to_the_registration_day(client, institucion, make_user):
    """B4-48: a case without a start date is filtered by the day it was registered, as on the
    Tablero and the map; it no longer drops out of the matrix without notice."""
    hoy = hoy_la_paz()
    marca = uuid.uuid4().hex[:6]
    sin_fecha = _nuevo_caso(institucion.id, TipoOrigen.pliego, "conflicto", "crisis")
    con_fecha = _nuevo_caso(institucion.id, TipoOrigen.pliego, "conflicto", "crisis")
    sin_fecha.titulo = con_fecha.titulo = f"Fechas {marca}"
    con_fecha.fecha_inicio = hoy - timedelta(days=5)
    # registered at noon of that same day: no midnight of La Paz between `hoy` and the insert
    sin_fecha.created_at = datetime.combine(hoy, time(12), tzinfo=LA_PAZ)
    await _guardar(sin_fecha, con_fecha)
    await login(client, (await make_user(Rol.analista)).email)

    async def ids(**p):
        r = await client.get("/api/casos", params={"q": f"Fechas {marca}", "orden": "matriz", **p})
        return {i["id"] for i in r.json()["items"]}

    ambos = {str(sin_fecha.id), str(con_fecha.id)}
    assert await ids(desde=(hoy - timedelta(days=30)).isoformat()) == ambos
    assert await ids(hasta=(hoy - timedelta(days=1)).isoformat()) == {str(con_fecha.id)}
    assert await ids(desde=hoy.isoformat(), hasta=hoy.isoformat()) == {str(sin_fecha.id)}


async def _caso_clasificado_por_sistema(institucion, marca):
    """A case whose phase the system user put (its audit row says so); the trend is a person's."""
    caso = _nuevo_caso(institucion.id, TipoOrigen.pliego, "conflicto")
    caso.titulo = f"Marca {marca}"
    caso.tendencia = "crece"
    await _guardar(caso)
    async with SessionLocal() as s:
        sistema = await usuario_sistema(s)
        await s.commit()
        token = user_id_var.set(sistema.id)
        try:
            (await s.get(Caso, caso.id)).fase = "crisis"
            await s.commit()
        finally:
            user_id_var.reset(token)
        fila = await s.scalar(
            Auditoria.__table__.select()
            .where(Auditoria.objeto_id == str(caso.id), Auditoria.usuario_id == sistema.id)
            .with_only_columns(Auditoria.id)
        )
    return caso, sistema, fila


async def _marca(client, marca) -> dict:
    r = await client.get("/api/casos", params={"q": f"Marca {marca}", "orden": "matriz"})
    (item,) = r.json()["items"]
    return item["puesto_por_ia"]


async def test_matrix_marks_the_phase_the_system_put(client, institucion, make_user):
    """B4-52 (rule 7): the matrix says which phase / trend nobody reviewed."""
    marca = uuid.uuid4().hex[:6]
    await _caso_clasificado_por_sistema(institucion, marca)
    await login(client, (await make_user(Rol.analista)).email)
    assert await _marca(client, marca) == {"fase": True, "tendencia": False}
    # the case list does not pay for it
    (item,) = (await client.get("/api/casos", params={"q": f"Marca {marca}"})).json()["items"]
    assert "puesto_por_ia" not in item


async def test_mark_goes_when_a_person_changes_the_phase(client, institucion, make_user):
    marca = uuid.uuid4().hex[:6]
    caso, _, _ = await _caso_clasificado_por_sistema(institucion, marca)
    analista = await make_user(Rol.analista)
    async with SessionLocal() as s:
        token = user_id_var.set(analista.id)
        try:
            (await s.get(Caso, caso.id)).fase = "violencia"
            await s.commit()
        finally:
            user_id_var.reset(token)
    await login(client, analista.email)
    assert await _marca(client, marca) == {"fase": False, "tendencia": False}


async def test_mark_goes_when_a_person_confirms_what_the_system_applied(
    client, institucion, make_user
):
    marca = uuid.uuid4().hex[:6]
    caso, sistema, fila = await _caso_clasificado_por_sistema(institucion, marca)
    analista = await make_user(Rol.analista)
    p = Propuesta(
        id=uuid.uuid4(), agente="classifier", version_prompt="v1", objeto_tipo="caso",
        objeto_id=caso.id, contenido={"clasificacion": {"fase": "crisis"}},
        estado=EstadoPropuesta.aprobada, aprobada_por_sistema=True,
    )  # fmt: skip
    await _guardar(p)
    await _guardar(
        Auditoria(
            usuario_id=sistema.id, accion=MARCA, objeto_tipo="propuesta", objeto_id=str(p.id),
            despues={"auditoria": [str(fila)]},
        )
    )  # fmt: skip
    await login(client, analista.email)
    assert (await _marca(client, marca))["fase"] is True  # applied, not yet confirmed
    await _guardar(
        Auditoria(
            usuario_id=analista.id, accion=CONFIRMAR_APLICADO, objeto_tipo="propuesta",
            objeto_id=str(p.id), despues={"objeto_tipo": "caso"},
        )
    )  # fmt: skip
    assert (await _marca(client, marca))["fase"] is False


async def test_mark_goes_when_a_person_reports_the_same_phase(client, institucion, make_user):
    marca = uuid.uuid4().hex[:6]
    caso, _, _ = await _caso_clasificado_por_sistema(institucion, marca)
    analista = await make_user(Rol.analista)
    await _guardar(
        Seguimiento(
            caso_id=caso.id, fecha=hoy_la_paz(), situacion="Sigue la crisis", fase="crisis",
            autor_id=analista.id, origen=Origen.manual,
        )
    )  # fmt: skip
    await login(client, analista.email)
    assert await _marca(client, marca) == {"fase": False, "tendencia": False}
