from uuid import uuid4

from sqlalchemy import select

from app.core.db import SessionLocal
from app.models.entidad import Entidad
from app.services.codice_unidades import sincronizar_unidades

OFIS = [
    {"id": 1, "padre": 0, "oficina": "DESPACHO MINISTERIAL", "sigla": "MPSMAyA/DM"},
    {"id": 2, "padre": 1, "oficina": "VICEMINISTERIO DE RECURSOS HÍDRICOS", "sigla": "VRHR"},
    {"id": 3, "padre": 2, "oficina": "DIRECCIÓN DE RIEGO", "sigla": "VRHR/DGR"},
    {"id": 4, "padre": 999, "oficina": "UNIDAD HUÉRFANA", "sigla": "UH"},
    {"id": 5, "padre": 1, "oficina": "UNIDAD VIEJA - ANULADO", "sigla": "UV"},
]
MPS = {"id": 1, "entidad": "Ministerio de Producción", "sigla": "MPSMAyA"}


def _fuente():
    return f"t{uuid4().hex[:6]}"


async def _sync(fuente, entidad, ofis, inst, ministerio=True):
    async with SessionLocal() as s:
        r = await sincronizar_unidades(s, fuente, entidad, ofis, inst.id, ministerio)
        await s.commit()
    return r


async def _por_oficina(fuente):
    async with SessionLocal() as s:
        rows = await s.scalars(select(Entidad).where(Entidad.codice_fuente == fuente))
        return {e.codice_oficina_id: e for e in rows}


async def test_builds_tree_under_institution(institucion):
    f = _fuente()
    r = await _sync(f, MPS, OFIS, institucion)
    e = await _por_oficina(f)
    assert r == {"nuevas": 5, "actualizadas": 0, "dadas_de_baja": 0, "cargos_vinculados": 0}
    assert e[1].padre_id == institucion.id
    assert e[2].padre_id == e[1].id
    assert e[3].padre_id == e[2].id
    assert e[4].padre_id == institucion.id
    assert e[5].vigente is False and e[1].vigente is True


async def test_second_run_updates_and_retires(institucion):
    f = _fuente()
    await _sync(f, MPS, OFIS, institucion)
    nuevas = [dict(o) for o in OFIS if o["id"] != 2]
    next(o for o in nuevas if o["id"] == 3)["oficina"] = "DIRECCIÓN DE RIEGO Y DRENAJE"
    r = await _sync(f, MPS, nuevas, institucion)
    e = await _por_oficina(f)
    assert e[3].nombre == "DIRECCIÓN DE RIEGO Y DRENAJE"
    assert e[2].vigente is False
    assert r["dadas_de_baja"] == 1 and r["nuevas"] == 0
    assert r["actualizadas"] >= 1
    assert len(e) == 5


async def test_non_ministry_gets_own_node(institucion):
    f = _fuente()
    emapa = {"id": 9, "entidad": "EMAPA", "sigla": "EMAPA"}
    ofis = [{"id": 10, "padre": 0, "oficina": "GERENCIA GENERAL", "sigla": "GG"}]
    await _sync(f, emapa, ofis, institucion, ministerio=False)
    e = await _por_oficina(f)
    nodo = e[None]
    assert nodo.nombre == "EMAPA" and nodo.padre_id == institucion.id
    assert e[10].padre_id == nodo.id


async def test_cycle_does_not_hang(institucion):
    f = _fuente()
    ofis = [
        {"id": 7, "padre": 8, "oficina": "A", "sigla": "A"},
        {"id": 8, "padre": 7, "oficina": "B", "sigla": "B"},
    ]
    await _sync(f, MPS, ofis, institucion)
    e = await _por_oficina(f)
    assert e[7].padre_id == institucion.id and e[8].padre_id == institucion.id


async def test_children_of_retired_office_are_retired(institucion):
    f = _fuente()
    ofis = OFIS + [
        {"id": 6, "padre": 5, "oficina": "DIRECCIÓN BAJO UNIDAD VIEJA", "sigla": "UV/D"},
        {"id": 7, "padre": 6, "oficina": "UNIDAD NIETA", "sigla": "UV/D/U"},
    ]
    await _sync(f, MPS, ofis, institucion)
    e = await _por_oficina(f)
    assert e[6].vigente is False and e[7].vigente is False
    assert e[3].vigente is True


async def test_excluded_sigla_retires_office_and_descendants(institucion, monkeypatch):
    from app.core.config import settings

    monkeypatch.setattr(settings, "codice_unidades_excluidas", "vrhr, OTRA/SIGLA")
    f = _fuente()
    await _sync(f, MPS, OFIS, institucion)
    e = await _por_oficina(f)
    assert e[2].vigente is False and e[3].vigente is False  # VRHR and its directorate
    assert e[1].vigente is True and e[4].vigente is True


async def test_sync_links_cargos_to_their_office(institucion):
    """The nightly unit sync also links cargos to their CÓDICE office, so a cargo whose unit
    arrives later (or renamed) is assignable without a manual run."""
    from app.models import Cargo
    from app.models.cargo import NivelCargo

    async with SessionLocal() as s:
        s.add(
            Cargo(
                nombre="Director(a) de Riego",
                unidad="Dirección de Riego",
                nivel=NivelCargo.direccion,
                institucion_id=institucion.id,
            )  # fmt: skip
        )
        await s.commit()
    r = await _sync(_fuente(), MPS, OFIS, institucion)
    assert r["cargos_vinculados"] == 1
    async with SessionLocal() as s:
        c = await s.scalar(select(Cargo).where(Cargo.unidad == "Dirección de Riego"))
    assert c.codice_oficina_id == 3


async def test_cargo_oficina_links_both_columns(institucion):
    from app.models import Cargo
    from app.models.base import Alcance, Origen
    from app.models.cargo import NivelCargo
    from app.services.cargo_oficina import vincular

    nombre = f"Dirección Dual {uuid4().hex[:6]}"
    v1, v2 = uuid4().int % 10**9, uuid4().int % 10**9
    async with SessionLocal() as s:
        for kw in ({"codice_oficina_id": v1, "codice_fuente": "t1"}, {"codice_v2_oficina_id": v2}):
            s.add(
                Entidad(
                    nombre=nombre,
                    nivel=Alcance.nacional,
                    origen=Origen.codice,
                    padre_id=institucion.id,
                    **kw,
                )  # fmt: skip
            )
        s.add(
            Cargo(
                nombre="Director",
                unidad=nombre,
                nivel=NivelCargo.direccion,
                institucion_id=institucion.id,
            )  # fmt: skip
        )
        await s.commit()
        assert await vincular(s) >= 1
        await s.commit()
        c = await s.scalar(select(Cargo).where(Cargo.unidad == nombre))
    assert (c.codice_oficina_id, c.codice_v2_oficina_id) == (v1, v2)


def test_oficina_helpers_pick_the_column_by_source():
    from sqlalchemy.sql.elements import True_

    from app.integrations.codice import FUENTE_V2
    from app.services.codice_unidades import columna_oficina, filtro_fuente, oficina_de

    e = Entidad(codice_oficina_id=1, codice_v2_oficina_id=2)
    assert oficina_de(e, FUENTE_V2) == 2 and oficina_de(e, "codice2") == 1
    assert columna_oficina(Entidad, FUENTE_V2).key == "codice_v2_oficina_id"
    assert columna_oficina(Entidad, "codice2").key == "codice_oficina_id"
    assert isinstance(filtro_fuente(FUENTE_V2), True_)
    assert not isinstance(filtro_fuente("codice2"), True_)


async def _sync_v2(ofis, inst):
    from app.services.codice_unidades import sincronizar_unidades_v2

    async with SessionLocal() as s:
        r = await sincronizar_unidades_v2(s, ofis, inst.id)
        await s.commit()
    return r


async def _entidad_v2(oid):
    async with SessionLocal() as s:
        return await s.scalar(select(Entidad).where(Entidad.codice_v2_oficina_id == oid))


async def _v1_unit(inst, nombre, **kw):
    from app.models.base import Alcance, Origen

    async with SessionLocal() as s:
        e = Entidad(
            nombre=nombre, nivel=Alcance.nacional, origen=Origen.codice, padre_id=inst.id, **kw
        )  # fmt: skip
        s.add(e)
        await s.commit()
        return e


async def test_v2_links_by_name_and_creates_the_rest(institucion):
    from app.integrations.codice import FUENTE_V2

    base = uuid4().int % 10**8 * 10
    v1 = base + 6
    dgp = await _v1_unit(
        institucion, "DIRECCIÓN GENERAL DE PLANIFICACIÓN", codice_fuente="codice2",
        codice_entidad_id=1, codice_oficina_id=v1,
    )  # fmt: skip
    ofis = [
        {"id": base + 1, "padre": 0, "oficina": f"DESPACHO {base}", "sigla": "M", "codigo": "M"},
        # child listed before its parent: parents-first ordering must still hang it right
        {"id": base + 3, "padre": base + 2, "oficina": f"UTI {base}", "sigla": "U", "codigo": "x"},
        {"id": base + 2, "padre": base + 1, "oficina": "DIRECCION GENERAL de Planificacion",
         "sigla": "DGP", "codigo": "y"},
        {"id": base + 4, "padre": 99999999999, "oficina": f"HUERFANA {base}", "sigla": "H",
         "codigo": "z"},
    ]  # fmt: skip
    r = await _sync_v2(ofis, institucion)
    assert r == {"vinculadas": 1, "nuevas": 3, "ambiguas": 0, "cargos_vinculados": 0}
    linked = await _entidad_v2(base + 2)
    assert linked.id == dgp.id and linked.codice_oficina_id == v1 and linked.sigla == "DGP"
    uti = await _entidad_v2(base + 3)
    assert uti.padre_id == dgp.id and uti.codice_fuente == FUENTE_V2
    assert uti.codice_oficina_id is None and uti.vigente is True
    assert (await _entidad_v2(base + 1)).padre_id == institucion.id
    assert (await _entidad_v2(base + 4)).padre_id == institucion.id
    assert await _sync_v2(ofis, institucion) == {
        "vinculadas": 0, "nuevas": 0, "ambiguas": 0, "cargos_vinculados": 0,
    }  # fmt: skip


async def test_v2_ambiguous_name_is_left_alone(institucion, caplog):
    base = uuid4().int % 10**8 * 10
    nombre = f"UNIDAD DE EDICIÓN {base}"
    for i in (1, 2):
        await _v1_unit(institucion, nombre, codice_fuente="codice2", codice_oficina_id=base + i)
    ofis = [{"id": base + 5, "padre": 0, "oficina": nombre, "sigla": "UE", "codigo": "UE"}]
    with caplog.at_level("WARNING", logger="sigc.codice"):
        r = await _sync_v2(ofis, institucion)
    assert (r["ambiguas"], r["vinculadas"], r["nuevas"]) == (1, 0, 0)
    assert await _entidad_v2(base + 5) is None
    assert nombre in caplog.text


async def test_v2_never_touches_v1_pairs_or_vigencia(institucion):
    base = uuid4().int % 10**8 * 10
    nombre = f"UNIDAD BAJA {base}"
    e = await _v1_unit(
        institucion, nombre, codice_fuente="codice2", codice_entidad_id=1,
        codice_oficina_id=base + 1, vigente=False, sigla="KEEP",
    )  # fmt: skip
    await _sync_v2([{"id": base + 7, "padre": 0, "oficina": nombre, "sigla": "UB", "codigo": "x"}],
                   institucion)  # fmt: skip
    got = await _entidad_v2(base + 7)
    assert got.id == e.id and got.vigente is False and got.sigla == "KEEP"
    assert (got.codice_fuente, got.codice_entidad_id, got.codice_oficina_id) == (
        "codice2", 1, base + 1,
    )  # fmt: skip


async def test_v2_homonyms_do_not_steal_a_linked_unit(institucion):
    base = uuid4().int % 10**8 * 10
    nombre = f"UNIDAD HOMONIMA {base}"
    unit = await _v1_unit(institucion, nombre, codice_fuente="codice2", codice_oficina_id=base)
    ofis = [
        {"id": base + 1, "padre": 0, "oficina": f"PADRE A {base}", "sigla": "A", "codigo": "a"},
        {"id": base + 2, "padre": 0, "oficina": f"PADRE B {base}", "sigla": "B", "codigo": "b"},
        {"id": base + 3, "padre": base + 1, "oficina": nombre, "sigla": "H1", "codigo": "h1"},
        {"id": base + 4, "padre": base + 2, "oficina": nombre, "sigla": "H2", "codigo": "h2"},
    ]  # fmt: skip
    r = await _sync_v2(ofis, institucion)
    assert (r["vinculadas"], r["nuevas"], r["ambiguas"]) == (1, 3, 0)
    first, second = await _entidad_v2(base + 3), await _entidad_v2(base + 4)
    assert first.id == unit.id and second.id != unit.id
    assert second.padre_id == (await _entidad_v2(base + 2)).id
    assert await _sync_v2(ofis, institucion) == {
        "vinculadas": 0, "nuevas": 0, "ambiguas": 0, "cargos_vinculados": 0,
    }  # fmt: skip


async def test_v2_ignores_homonyms_of_entities_under_tuition(institucion):
    base = uuid4().int % 10**8 * 10
    nombre = f"UNIDAD FINANCIERA {base}"
    propia = await _v1_unit(institucion, nombre, codice_fuente="codice2", codice_oficina_id=base)
    emapa = await _v1_unit(institucion, f"EMAPA {base}", codice_fuente="codice_emapa",
                           bajo_tuicion=True)  # fmt: skip
    async with SessionLocal() as s:  # a unit of EMAPA's tree (b) and a foreign-source one (a)
        from app.models.base import Alcance, Origen

        s.add(Entidad(nombre=nombre, nivel=Alcance.nacional, origen=Origen.codice,
                      padre_id=emapa.id))  # fmt: skip
        await s.commit()
    await _v1_unit(institucion, nombre, codice_fuente="codice_emapa", codice_oficina_id=base + 1)
    r = await _sync_v2(
        [{"id": base + 5, "padre": 0, "oficina": nombre, "sigla": "UF", "codigo": "x"}],
        institucion,
    )
    assert (r["vinculadas"], r["ambiguas"]) == (1, 0)
    assert (await _entidad_v2(base + 5)).id == propia.id


async def test_v2_live_homonym_wins_over_a_dead_one(institucion):
    base = uuid4().int % 10**8 * 10
    nombre = f"ÁREA DE TESORERÍA {base}"
    await _v1_unit(institucion, nombre, codice_fuente="codice2", codice_oficina_id=base,
                   vigente=False)  # fmt: skip
    viva = await _v1_unit(institucion, nombre, codice_fuente="codice2", codice_oficina_id=base + 1)
    r = await _sync_v2(
        [{"id": base + 5, "padre": 0, "oficina": nombre, "sigla": "AT", "codigo": "x"}],
        institucion,
    )
    assert (r["vinculadas"], r["ambiguas"]) == (1, 0)
    assert (await _entidad_v2(base + 5)).id == viva.id
