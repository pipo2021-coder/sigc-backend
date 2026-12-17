from datetime import timedelta

import pymysql
import pytest
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core import dates
from app.core.db import SessionLocal
from app.integrations.simat.escritura import connect_escritura
from app.models import Caso, Demanda, SimatDiferencia, SyncSimat
from app.models.base import Rol
from app.services.simat_conciliacion import _solo_lectura, conciliar
from tests.conftest import login
from tests.test_simat_envio import DB, _completo, _enviar, _fila, _q, simat  # noqa: F401


async def _conciliar():
    async with SessionLocal() as s:
        return await conciliar(s, lambda: connect_escritura(DB))


async def _difs(caso_id):
    async with SessionLocal() as s:
        return list(
            await s.scalars(select(SimatDiferencia).where(SimatDiferencia.caso_id == caso_id))
        )


async def _enviado(institucion):
    caso, _ = await _completo(institucion)
    assert await _enviar(await _fila(caso.id)) == "ok"
    return caso


async def test_untouched_sent_case_has_no_differences(institucion, simat):  # noqa: F811
    caso = await _enviado(institucion)
    await _conciliar()
    assert await _difs(caso.id) == []


async def test_edited_column_is_campo_distinto(institucion, simat):  # noqa: F811
    caso = await _enviado(institucion)
    with simat.cursor() as cur:
        cur.execute("UPDATE demandapunto SET descripcionpto = '  Otra   cosa '")
    simat.commit()
    await _conciliar()
    (d,) = await _difs(caso.id)
    assert (d.tipo, d.tabla, d.columna) == ("campo_distinto", "demandapunto", "descripcionpto")
    assert d.valor_simat == "Otra cosa" and d.valor_sigc == "Agua potable para la comunidad"


async def test_deleted_row_is_falta_en_simat(institucion, simat):  # noqa: F811
    caso = await _enviado(institucion)
    with simat.cursor() as cur:
        cur.execute("DELETE FROM demandapunto")
    simat.commit()
    await _conciliar()
    (d,) = await _difs(caso.id)
    assert (d.tipo, d.tabla) == ("falta_en_simat", "demandapunto") and d.simat_id


async def test_pending_sync_is_pendiente_de_envio(institucion, simat):  # noqa: F811
    caso = await _enviado(institucion)
    await _fila(caso.id, "actualizar")
    await _conciliar()
    assert [d.tipo for d in await _difs(caso.id)] == ["pendiente_de_envio"]


async def test_simat_down_keeps_previous_rows(institucion):
    caso, _ = await _completo(institucion)
    async with SessionLocal() as s:
        s.add(
            SimatDiferencia(caso_id=caso.id, tabla="principal", simat_id=1, tipo="falta_en_simat")
        )
        await s.commit()

    def caido():
        raise pymysql.err.OperationalError(2003, "down")

    async with SessionLocal() as s:
        assert await conciliar(s, caido) == {"omitido": 1}
    assert len(await _difs(caso.id)) == 1


async def test_api_scoped_by_institution_and_role(client, institucion, make_user):
    from app.models import Entidad
    from app.models.base import Alcance, Origen

    propio, _ = await _completo(institucion)
    async with SessionLocal() as s:
        otra = Entidad(nombre="Otra inst", nivel=Alcance.nacional, origen=Origen.manual)
        s.add(otra)
        await s.commit()
    ajeno, _ = await _completo(otra)
    async with SessionLocal() as s:
        s.add_all(
            [
                SimatDiferencia(
                    caso_id=c.id, tabla="principal", simat_id=7, tipo="campo_distinto",
                    columna="Actor", valor_sigc="a", valor_simat="b",
                )
                for c in (propio, ajeno)
            ]
        )  # fmt: skip
        await s.commit()
    entidad = await make_user(Rol.entidad, entidad_id=institucion.id)
    await login(client, entidad.email)
    assert (await client.get("/api/calidad/simat")).status_code == 403
    analista = await make_user(Rol.analista)
    await login(client, analista.email)
    r = await client.get("/api/calidad/simat")
    assert r.status_code == 200
    j = r.json()
    assert j["total"] == 1 and j["por_tipo"] == {"campo_distinto": 1}
    (d,) = j["diferencias"]
    assert d["caso"]["id"] == str(propio.id) and d["caso"]["codigo"] == propio.codigo
    assert (d["tabla"], d["columna"], d["valor_sigc"], d["valor_simat"]) == (
        "principal", "Actor", "a", "b",
    )  # fmt: skip
    # B5-53: the card also says whether the comparison ran and what waits in the queue
    assert set(j) == {
        "calculado_at", "total", "por_tipo", "diferencias", "comparacion", "ultimo_intento_at",
        "en_cola",
    }  # fmt: skip


async def test_sigc_edit_after_send_is_not_a_difference(institucion, simat):  # noqa: F811
    caso = await _enviado(institucion)
    async with SessionLocal() as s:
        await s.execute(update(Demanda).where(Demanda.caso_id == caso.id).values(texto="Nuevo"))
        await s.commit()
    await _conciliar()
    assert await _difs(caso.id) == []


async def test_send_day_fallback_date_is_stable(institucion, simat, monkeypatch):  # noqa: F811
    caso = await _enviado(institucion)  # no fecha_inicio: principal.fecha = the send day
    real = dates.ahora
    monkeypatch.setattr(dates, "ahora", lambda: real() + timedelta(days=5))
    await _conciliar()
    assert await _difs(caso.id) == []


async def test_case_never_sent_is_checked_for_existence_only(institucion, simat):  # noqa: F811
    caso = await _enviado(institucion)
    async with SessionLocal() as s:
        await s.execute(
            update(SyncSimat).where(SyncSimat.objeto_id == caso.id).values(estado="base")
        )
        await s.commit()
    with simat.cursor() as cur:
        cur.execute("UPDATE demandapunto SET descripcionpto = 'x'")
    simat.commit()
    await _conciliar()
    assert await _difs(caso.id) == []


def test_simat_connection_is_read_only(simat):  # noqa: F811
    conn = connect_escritura(DB)
    try:
        _solo_lectura(conn)
        with conn.cursor() as cur, pytest.raises(pymysql.err.OperationalError) as e:
            cur.execute("INSERT INTO seguimiento (idprincipal) VALUES (1)")
        assert e.value.args[0] == 1792
    finally:
        conn.close()


async def test_vanished_case_is_skipped(institucion, simat, monkeypatch):  # noqa: F811
    caso = await _enviado(institucion)
    otro = await _enviado(institucion)
    with simat.cursor() as cur:
        cur.execute("UPDATE demandapunto SET descripcionpto = 'x'")
    simat.commit()
    original = AsyncSession.get

    async def get(self, entity, ident, *a, **k):
        return (
            None
            if entity is Caso and ident == caso.id
            else await original(self, entity, ident, *a, **k)
        )

    monkeypatch.setattr(AsyncSession, "get", get)
    await _conciliar()
    assert await _difs(caso.id) == []
    assert len(await _difs(otro.id)) == 1
