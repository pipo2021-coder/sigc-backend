import json
from datetime import timedelta

from sqlalchemy import select

from app.core.config import settings
from app.core.db import SessionLocal
from app.models import Municipio, Persona, RecomendacionCaso
from app.models.base import Origen, Rol
from app.models.caso import CasoActor, RolActor, TipoOrigen
from app.services import sala, tablero_diario
from tests.test_recomendaciones_api import CONTENIDO
from tests.test_sala_bloqueos import _medios, _propuesta
from tests.test_tablero import _nuevo_caso
from tests.test_urgencias import AHORA, HOY, _add, _dem, _ev

CLAVES = {"fecha", "institucion", "cifras", "departamentos", "puntos_bloqueo", "casos",
          "bloqueos", "vence", "prensa", "caso_del_dia", "actores"}  # fmt: skip


async def _armar(user):
    async with SessionLocal() as s:
        return await tablero_diario.armar(s, user, AHORA)


async def _muni_la_paz() -> str:
    async with SessionLocal() as s:
        return await s.scalar(
            select(Municipio.codigo_ine).where(Municipio.departamento == "La Paz").limit(1)
        )


async def _caso(inst, riesgo=None, municipio=None, vencido=False):
    c = _nuevo_caso(inst.id, TipoOrigen.conflicto, "conflicto", "confrontacion", municipio)
    c.riesgo_calculado = riesgo
    async with SessionLocal() as s:
        s.add(c)
        await s.commit()
    if vencido:
        await _add(_dem(c, HOY - timedelta(days=2)))
    return c


async def test_cifras_match_sala(institucion, make_user):
    u = await make_user(Rol.autoridad)
    caso = await _caso(institucion, vencido=True)
    await _add(_ev(institucion, caso, inicio=AHORA - timedelta(hours=3)))
    async with SessionLocal() as s:
        base = await sala.cifras_sala(s, u)
    r = await _armar(u)
    assert r["cifras"]["bloqueos_activos"] == base["bloqueos_activos"] >= 1
    assert r["cifras"]["compromisos_vencidos"] == base["compromisos_vencidos"]


async def test_empty_institution(institucion, make_user):
    r = await _armar(await make_user(Rol.autoridad))
    assert set(r) == CLAVES
    assert len(r["departamentos"]) == 9 and all(d["nivel"] is None for d in r["departamentos"])
    for k in ("casos", "bloqueos", "vence", "prensa"):
        assert r[k]["items"] == [] and r[k]["total"] == 0
    assert r["caso_del_dia"] is None and r["actores"] == [] and r["puntos_bloqueo"] == []


async def test_department_level_is_highest_risk(institucion, make_user):
    u = await make_user(Rol.autoridad)
    ine = await _muni_la_paz()
    await _caso(institucion, 0.6, ine)  # alto
    await _caso(institucion, 0.9, ine)  # critico
    lp = next(d for d in (await _armar(u))["departamentos"] if d["nombre"] == "La Paz")
    assert lp["nivel"] == "critico" and lp["casos"] == 2


async def test_abc_blockade_without_case(institucion, make_user):
    u = await make_user(Rol.autoridad)
    await _add(_ev(institucion, None, inicio=AHORA - timedelta(hours=1),
                   confirmado_abc_at=AHORA, tramo_texto="Ruta ABC sin caso"))  # fmt: skip
    r = await _armar(u)
    [b] = [b for b in r["bloqueos"]["items"] if b["caso"] is None]
    assert b["id"] not in [p["id"] for p in r["puntos_bloqueo"]]


async def test_proposal_blockade_department_from_ine(institucion, make_user):
    u = await make_user(Rol.autoridad)
    ine = await _muni_la_paz()
    await _propuesta(institucion, *_medios(ine, estado="activo"))
    r = await _armar(u)
    lp = next(d for d in r["departamentos"] if d["nombre"] == "La Paz")
    assert lp["bloqueos"] == 1
    assert [b["departamento"] for b in r["bloqueos"]["items"]] == ["La Paz"]
    assert [p["departamento"] for p in r["puntos_bloqueo"]] == ["La Paz"]


async def test_caps(institucion, make_user):
    u = await make_user(Rol.autoridad)
    for _ in range(8):
        await _caso(institucion, vencido=True)
    r = await _armar(u)
    assert len(r["casos"]["items"]) == 5 and r["casos"]["total"] == 8
    assert r["caso_del_dia"]["id"] == r["casos"]["items"][0]["id"]


async def test_no_contacts(institucion, make_user):
    u = await make_user(Rol.autoridad)
    caso = await _caso(institucion, vencido=True)
    async with SessionLocal() as s:
        p = Persona(nombre="Juan Dirigente", nombre_normalizado="juan dirigente",
                    origen=Origen.manual)  # fmt: skip
        s.add(p)
        await s.flush()
        s.add(CasoActor(caso_id=caso.id, persona_id=p.id, rol=RolActor.demandante))
        await s.commit()
    d = _dem(caso, HOY - timedelta(days=3), 2)
    d.texto = "Llamar al 71234567 o a x@y.test"
    await _add(d)
    r = await _armar(u)
    assert any(a["nombre"] == "Juan Dirigente" for a in r["actores"])
    s = json.dumps(r)
    assert "71234567" not in s and "x@y.test" not in s


async def test_other_institution_hidden(institucion, make_user):
    from app.models import Entidad
    from app.models.base import Alcance

    u = await make_user(Rol.autoridad)
    async with SessionLocal() as s:
        otra = Entidad(nombre="Otra inst tablero", nivel=Alcance.nacional, origen=Origen.manual)
        s.add(otra)
        await s.commit()
    caso = await _caso(otra, 0.9, await _muni_la_paz(), vencido=True)
    await _add(_ev(otra, caso, inicio=AHORA - timedelta(hours=3)))
    r = await _armar(u)
    assert r["cifras"]["casos_abiertos"] == 0 and r["casos"]["total"] == 0
    assert r["bloqueos"]["total"] == 0 and all(d["casos"] == 0 for d in r["departamentos"])


async def test_no_recommendation_when_off(institucion, make_user, monkeypatch):
    monkeypatch.setattr(settings, "recomendador_activo", False)
    u = await make_user(Rol.autoridad)
    caso = await _caso(institucion, vencido=True)
    await _add(RecomendacionCaso(caso_id=caso.id, huella="h", version_prompt="v1",
                                 contenido=CONTENIDO, decision_confirmada_at=AHORA))  # fmt: skip
    assert (await _armar(u))["caso_del_dia"]["se_recomienda"] is None
