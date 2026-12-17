import uuid

from sqlalchemy import select

from app.agents.classifier import tasks
from app.agents.classifier.casos import reclasificar
from app.core.db import SessionLocal
from app.models import Auditoria, Caso
from app.services import riesgo_cola
from tests.test_clasificador_casos import (  # noqa: F401
    MARCA,
    TIPO,
    _caso,
    _props,
    duena,
    fake,
    limpio,
)
from tests.test_escalamiento import T0, H, _escenario, _run


async def test_climb_enqueues_reclassification(institucion, monkeypatch):
    cola = []
    monkeypatch.setattr(tasks.clasificar_casos, "delay", lambda *a, **k: cola.append((a, k)))
    caso, *_ = await _escenario(institucion)
    await _run(T0)  # opens at rung 0: not a climb
    assert not any(str(caso.id) in a[0] for a, _ in cola)
    await _run(T0 + 24 * H)  # climbs (other leftover cases may climb in the same run)
    assert any(str(caso.id) in a[0] and k == {"motivo": "escalamiento"} for a, k in cola)


async def test_no_enqueue_on_rollback(monkeypatch):
    cola = []
    monkeypatch.setattr(tasks.clasificar_casos, "delay", lambda *a, **k: cola.append(a))
    async with SessionLocal() as s:
        await s.execute(select(1))  # opens the transaction, as real work would
        riesgo_cola.marcar_reclasificacion(s, uuid.uuid4())
        await s.rollback()
        await s.commit()
    assert cola == []


async def _reclasificar(caso_id, fase):
    async with SessionLocal() as s:
        await reclasificar(s, [caso_id], fake({**_VALIDA, "fase": fase}))


from tests.test_clasificador_casos import VALIDA as _VALIDA  # noqa: E402


async def test_lower_phase_never_proposed(duena):  # noqa: F811
    caso = await _caso(duena, sector_id="riego", fase="confrontacion")
    await _reclasificar(caso, "latente")
    (p,) = await _props(caso)
    assert p.contenido["clasificacion"]["fase"] is None and p.contenido["motivo"] == "escalamiento"
    caso2 = await _caso(duena, sector_id="riego", fase="confrontacion")
    await _reclasificar(caso2, "confrontacion")  # equal is dropped too
    assert (await _props(caso2))[0].contenido["clasificacion"]["fase"] is None


async def test_higher_phase_is_proposed_and_applied_with_audit(duena):  # noqa: F811
    caso = await _caso(duena, sector_id="riego", fase="manifiesta")
    await _reclasificar(caso, "violencia")
    (p,) = await _props(caso)
    assert p.contenido["clasificacion"]["fase"] == "violencia"
    assert p.estado.value == "aprobada" and p.aprobada_por_sistema  # applied at creation
    async with SessionLocal() as s:
        assert (await s.get(Caso, caso)).fase == "violencia"
        antes = await s.scalars(
            select(Auditoria).where(
                Auditoria.objeto_id == str(caso), Auditoria.objeto_tipo == "caso"
            )
        )
        assert any(a.antes and a.antes.get("fase") == "manifiesta" for a in antes)


async def test_other_fields_still_fill_empty_only(duena):  # noqa: F811
    caso = await _caso(duena, sector_id="recursos_hidricos", fase="manifiesta")
    await _reclasificar(caso, "violencia")
    async with SessionLocal() as s:
        assert (await s.get(Caso, caso)).sector_id == "recursos_hidricos"  # proposal said riego


async def test_other_institution_case_is_skipped(duena):  # noqa: F811
    from app.models import Entidad
    from app.models.base import Alcance, Origen

    async with SessionLocal() as s:
        ajena = Entidad(nombre=f"Ajena {uuid.uuid4().hex[:6]}", nivel=Alcance.nacional,
                        origen=Origen.manual)  # fmt: skip
        s.add(ajena)
        await s.commit()
    caso = await _caso(ajena, sector_id="riego", fase="manifiesta")
    async with SessionLocal() as s:
        assert await reclasificar(s, [caso], fake({**_VALIDA, "fase": "violencia"})) == 0
    assert await _props(caso) == []
