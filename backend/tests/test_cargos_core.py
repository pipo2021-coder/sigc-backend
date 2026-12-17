import uuid

import pytest
from sqlalchemy import select

from app.core.db import SessionLocal
from app.models import Cargo, Entidad
from app.models.base import Alcance, Origen
from app.services.cargos_core import cargar, construir_arbol


def _u(id, padre, nombre, abrev=None):
    return {"id": id, "padre_id": padre, "nombre": nombre, "abreviatura": abrev}


def _c(nombre, unidad):
    return {"nombre": nombre, "estructura_organizacional_id": unidad}


BASE = [
    _u(1, None, "DESPACHO MINISTERIAL", "DM"),
    _u(6, 1, "DIRECCIÓN GENERAL DE PLANIFICACIÓN", "DGP"),
    _u(7, 6, "ÁREA DE PLANIFICACIÓN ESTRATÉGICA", "DGP/APE"),
    _u(54, 1, "VICEMINISTERIO DE SEGURIDAD HIDRICA", "VSH"),
    _u(58, 54, "DIRECCIÓN GENERAL DE RECURSOS HÍDRICOS Y RIEGO", "DGRHyR"),
    _u(64, 58, "UNIDAD DE GESTIÓN DE RECURSOS HIDRICOS Y RIEGO", "UGRHR"),
]
CARGOS = [
    _c("MINISTRO (A)", 1),
    _c("DIRECTOR GENERAL DE PLANIFICACIÓN", 6),
    _c("VICEMINISTRO DE SEGURIDAD HIDRICA", 54),
    _c("DIRECTOR(A) GENERAL DE RECURSOS HÍDRICOS Y RIEGO", 58),
]


def _por_unidad(arbol):
    return {n["unidad"]: n for n in arbol}


def test_arbol_simple():
    arbol, dudosos = construir_arbol(BASE, CARGOS)
    n = _por_unidad(arbol)
    assert set(n) == {
        "DESPACHO MINISTERIAL",
        "DIRECCIÓN GENERAL DE PLANIFICACIÓN",
        "VICEMINISTERIO DE SEGURIDAD HIDRICA",
        "DIRECCIÓN GENERAL DE RECURSOS HÍDRICOS Y RIEGO",
    }
    assert n["DESPACHO MINISTERIAL"]["nivel"] == "ministro"
    assert n["DESPACHO MINISTERIAL"]["superior"] is None
    assert n["VICEMINISTERIO DE SEGURIDAD HIDRICA"]["nivel"] == "viceministerio"
    assert n["VICEMINISTERIO DE SEGURIDAD HIDRICA"]["superior"] == "DESPACHO MINISTERIAL"
    dg = n["DIRECCIÓN GENERAL DE RECURSOS HÍDRICOS Y RIEGO"]
    assert dg["nivel"] == "direccion"
    assert dg["superior"] == "VICEMINISTERIO DE SEGURIDAD HIDRICA"
    # A dirección hanging straight from the Despacho climbs to the ministro.
    assert n["DIRECCIÓN GENERAL DE PLANIFICACIÓN"]["superior"] == "DESPACHO MINISTERIAL"
    # Parents come before children so the loader can resolve superior_id in one pass.
    orden = [x["unidad"] for x in arbol]
    assert orden.index("DESPACHO MINISTERIAL") < orden.index("VICEMINISTERIO DE SEGURIDAD HIDRICA")
    assert dudosos == []


def test_descarta_niveles_inferiores():
    arbol, _ = construir_arbol(BASE, CARGOS)
    unidades = {n["unidad"] for n in arbol}
    assert "ÁREA DE PLANIFICACIÓN ESTRATÉGICA" not in unidades
    assert "UNIDAD DE GESTIÓN DE RECURSOS HIDRICOS Y RIEGO" not in unidades


def test_nombre_del_cargo_sale_de_la_unidad():
    arbol, _ = construir_arbol(BASE, CARGOS)
    n = _por_unidad(arbol)
    assert n["DESPACHO MINISTERIAL"]["nombre"] == "Ministro(a)"
    vice = n["VICEMINISTERIO DE SEGURIDAD HIDRICA"]
    assert vice["nombre"] == "Viceministro(a) de Seguridad Hidrica"
    assert (
        n["DIRECCIÓN GENERAL DE RECURSOS HÍDRICOS Y RIEGO"]["nombre"]
        == "Director(a) General de Recursos Hídricos y Riego"
    )


def test_duplicado_se_une_y_queda_el_que_cuelga_del_viceministerio():
    unidades = [*BASE, _u(132, 1, "DIRECCIÓN GENERAL DE RECURSOS HÍDRICOS Y RIEGO", "DGRHyR")]
    arbol, dudosos = construir_arbol(unidades, CARGOS)
    dgs = [n for n in arbol if n["unidad"] == "DIRECCIÓN GENERAL DE RECURSOS HÍDRICOS Y RIEGO"]
    assert len(dgs) == 1
    assert dgs[0]["superior"] == "VICEMINISTERIO DE SEGURIDAD HIDRICA"
    assert any(d["core_id"] == 132 and "duplicad" in d["motivo"] for d in dudosos)


def test_duplicado_con_otra_puntuacion():
    unidades = [
        _u(1, None, "DESPACHO MINISTERIAL"),
        _u(31, 0, "VICEMINISTERIO DE SEGURIDAD HIDRICA  AGUA Y RIEGO"),
        _u(87, 0, "VICEMINISTERIO DE SEGURIDAD HIDRICA, AGUA Y RIEGO"),
        _u(35, 87, "DIRECCIÓN GENERAL DE CUENCAS"),
    ]
    arbol, dudosos = construir_arbol(unidades, [])
    vices = [n for n in arbol if n["nivel"] == "viceministerio"]
    assert len(vices) == 1
    # The kept copy is the one with children; the dirección still finds its viceministerio.
    assert vices[0]["core_id"] == 87
    dga = _por_unidad(arbol)["DIRECCIÓN GENERAL DE CUENCAS"]
    assert dga["superior"] == vices[0]["unidad"]
    # padre_id 0 points nowhere: attached to the ministro, flagged.
    assert vices[0]["superior"] == "DESPACHO MINISTERIAL"
    assert any(d["core_id"] == 87 and "superior" in d["motivo"] for d in dudosos)


def test_huerfanas_y_basura_se_descartan():
    unidades = [
        *BASE,
        _u(124, None, "DIRECCION DE DEFENSA DE LOS DERECHOS DEL USUARIO Y CONSUMIDOR"),
        _u(131, None, "DIRECCIÓN GENERAL DE LA COCA Y DESARROLLO INTEGRAL"),
        _u(82, 1, "prueba libre de uso", "wwwww"),
    ]
    arbol, dudosos = construir_arbol(unidades, CARGOS)
    unidades_ok = {n["unidad"] for n in arbol}
    assert "DIRECCIÓN GENERAL DE LA COCA Y DESARROLLO INTEGRAL" not in unidades_ok
    assert "prueba libre de uso" not in unidades_ok
    assert any(d["core_id"] == 131 and "sin unidad superior" in d["motivo"] for d in dudosos)


def test_titular_faltante_o_ajeno_queda_dudoso():
    cargos = [
        _c("MINISTRO (A)", 1),
        _c("DIRECTOR(A) GENERAL DE ASUNTOS JURÍDICOS", 6),  # wrong unit
        _c("VICEMINISTRO DE SEGURIDAD HIDRICA", 54),
        # DGRHyR (58) has no director cargo at all
    ]
    _, dudosos = construir_arbol(BASE, cargos)
    motivos = {d["core_id"]: d["motivo"] for d in dudosos}
    assert "titular" in motivos[6]
    assert "titular" in motivos[58]
    assert 1 not in motivos and 54 not in motivos


def test_jefatura_de_gabinete_es_el_tope():
    """Álvaro 2026-10-29: the ladder ends at the Jefatura de Gabinete, never at the ministro."""
    unidades = [*BASE, _u(92, 1, "JEFATURA DE GABINETE", "JG")]
    arbol, _ = construir_arbol(unidades, [*CARGOS, _c("JEFE DE GABINETE", 92)])
    n = _por_unidad(arbol)
    jg = n["JEFATURA DE GABINETE"]
    assert jg["nivel"] == "gabinete" and jg["nombre"] == "Jefe(a) de Gabinete"
    assert jg["superior"] == "DESPACHO MINISTERIAL"
    assert n["VICEMINISTERIO DE SEGURIDAD HIDRICA"]["superior"] == "JEFATURA DE GABINETE"
    # A dirección hanging straight from the Despacho also climbs to the Jefatura.
    assert n["DIRECCIÓN GENERAL DE PLANIFICACIÓN"]["superior"] == "JEFATURA DE GABINETE"
    orden = [x["unidad"] for x in arbol]
    assert orden.index("JEFATURA DE GABINETE") < orden.index("VICEMINISTERIO DE SEGURIDAD HIDRICA")


def test_viceministerios_fuera_del_ds_5675_se_excluyen():
    unidades = [
        *BASE,
        _u(48, 0, "VICEMINISTERIO DE TURISMO"),
        _u(51, 48, "DIRECCIÓN GENERAL DE TURISMO"),
        _u(87, 0, "VICEMINISTERIO DE LA MICRO, PEQUEÑA EMPRESA Y ARTESANÍA"),
        _u(35, 87, "DIRECCIÓN GENERAL DE DESARROLLO ARTESANAL"),
    ]
    arbol, dudosos = construir_arbol(unidades, CARGOS)
    unidades_ok = {n["unidad"] for n in arbol}
    assert not unidades_ok & {
        "VICEMINISTERIO DE TURISMO",
        "DIRECCIÓN GENERAL DE TURISMO",
        "VICEMINISTERIO DE LA MICRO, PEQUEÑA EMPRESA Y ARTESANÍA",
        "DIRECCIÓN GENERAL DE DESARROLLO ARTESANAL",
    }
    # Excluded on purpose: not reported as doubtful.
    assert not {d["core_id"] for d in dudosos} & {48, 51, 87, 35}


def test_segundo_despacho_se_descarta():
    unidades = [
        *BASE,
        _u(200, None, "DESPACHO MINISTERIAL (ANTIGUO)"),
        _u(201, 200, "VICEMINISTERIO VIEJO"),
        _u(202, None, "DESPACHO MINISTERIAL"),
    ]
    arbol, dudosos = construir_arbol(unidades, CARGOS)
    assert [n["unidad"] for n in arbol if n["nivel"] == "ministro"] == ["DESPACHO MINISTERIAL"]
    viejo = _por_unidad(arbol)["VICEMINISTERIO VIEJO"]
    assert viejo["superior"] == "DESPACHO MINISTERIAL"
    motivos = {d["core_id"]: d["motivo"] for d in dudosos}
    assert "otro despacho" in motivos[200] and "otro despacho" in motivos[202]


def test_ciclo_falla():
    unidades = [
        _u(1, None, "DESPACHO MINISTERIAL"),
        _u(2, 3, "VICEMINISTERIO A"),
        _u(3, 2, "DIRECCIÓN GENERAL B"),
    ]
    with pytest.raises(ValueError, match="[Cc]iclo"):
        construir_arbol(unidades, [])


def test_sin_despacho_falla():
    with pytest.raises(ValueError, match="DESPACHO"):
        construir_arbol([_u(54, None, "VICEMINISTERIO X")], [])


async def _institucion(session):
    e = Entidad(nombre=f"Inst {uuid.uuid4().hex[:6]}", nivel=Alcance.nacional, origen=Origen.manual)
    session.add(e)
    await session.flush()
    return e


async def test_cargar_crea_inactivos_con_superior():
    arbol, _ = construir_arbol(BASE, CARGOS)
    async with SessionLocal() as session:
        inst = await _institucion(session)
        r = await cargar(session, arbol, inst.id)
        assert r == {"creados": 4, "actualizados": 0, "sin_cambios": 0, "sobrantes": []}
        rows = {
            c.unidad: c
            for c in await session.scalars(select(Cargo).where(Cargo.institucion_id == inst.id))
        }
        assert not any(c.activo for c in rows.values())
        dg = rows["DIRECCIÓN GENERAL DE RECURSOS HÍDRICOS Y RIEGO"]
        assert dg.superior_id == rows["VICEMINISTERIO DE SEGURIDAD HIDRICA"].id
        assert rows["DESPACHO MINISTERIAL"].superior_id is None
        await session.rollback()


async def test_cargar_superior_desconocido_falla():
    arbol = [{"unidad": "VICEMINISTERIO X", "nombre": "V", "nivel": "viceministerio",
              "superior": "NO EXISTE"}]  # fmt: skip
    async with SessionLocal() as session:
        inst = await _institucion(session)
        with pytest.raises(ValueError, match="VICEMINISTERIO X"):
            await cargar(session, arbol, inst.id)
        await session.rollback()


async def test_cargar_informa_sobrantes():
    """A unit renamed in core leaves the old cargo behind: it is reported, never touched."""
    arbol, _ = construir_arbol(BASE, CARGOS)
    async with SessionLocal() as session:
        inst = await _institucion(session)
        await cargar(session, arbol, inst.id)
        renombrado = [
            {**n, "unidad": "VICEMINISTERIO DE AGUA", "nombre": "Viceministro(a) de Agua"}
            if n["nivel"] == "viceministerio"
            else {**n, "superior": "VICEMINISTERIO DE AGUA"}
            if n["superior"] == "VICEMINISTERIO DE SEGURIDAD HIDRICA"
            else n
            for n in arbol
        ]
        r = await cargar(session, renombrado, inst.id)
        assert r["creados"] == 1
        assert r["sobrantes"] == ["Viceministro(a) de Seguridad Hidrica"]
        await session.rollback()


async def test_cargar_no_pisa_telefono():
    arbol, _ = construir_arbol(BASE, CARGOS)
    async with SessionLocal() as session:
        inst = await _institucion(session)
        await cargar(session, arbol, inst.id)
        vice = await session.scalar(
            select(Cargo).where(
                Cargo.institucion_id == inst.id,
                Cargo.unidad == "VICEMINISTERIO DE SEGURIDAD HIDRICA",
            )
        )
        vice.whatsapp, vice.email = "+59170000000", "v@x.bo"
        vice.activo = vice.por_defecto = True
        vice.funciones = "a mano"
        await session.flush()

        # The dirección now hangs from the Despacho in core: superior changes, the rest stays.
        movido = [
            {**n, "superior": "DESPACHO MINISTERIAL"}
            if n["unidad"] == "DIRECCIÓN GENERAL DE RECURSOS HÍDRICOS Y RIEGO"
            else n
            for n in arbol
        ]
        r = await cargar(session, movido, inst.id)
        assert r == {"creados": 0, "actualizados": 1, "sin_cambios": 3, "sobrantes": []}
        await session.refresh(vice)
        assert (vice.whatsapp, vice.email, vice.activo, vice.por_defecto, vice.funciones) == (
            "+59170000000",
            "v@x.bo",
            True,
            True,
            "a mano",
        )
        await session.rollback()


async def test_aplicar_correos_solo_toca_email():
    from app.services.cargos_core import aplicar_correos

    arbol, _ = construir_arbol(BASE, CARGOS)
    async with SessionLocal() as session:
        inst = await _institucion(session)
        await cargar(session, arbol, inst.id)
        rows = {
            c.unidad: c
            for c in await session.scalars(select(Cargo).where(Cargo.institucion_id == inst.id))
        }
        vice = rows["VICEMINISTERIO DE SEGURIDAD HIDRICA"]
        mini = rows["DESPACHO MINISTERIAL"]
        mini.email = "viejo@x.bo"
        await session.flush()
        filas = [
            {"cargo_id": str(vice.id), "correo": " v@produccion.gob.bo "},
            {"cargo_id": str(mini.id), "correo": ""},  # empty: left as it was
            {"cargo_id": str(uuid.uuid4()), "correo": "x@y.bo"},  # not this institution
        ]
        r = await aplicar_correos(session, filas, inst.id)
        assert r == {"actualizados": 1, "sin_cambios": 1, "desconocidos": 1}
        await session.refresh(vice)
        await session.refresh(mini)
        assert vice.email == "v@produccion.gob.bo" and not vice.activo
        assert mini.email == "viejo@x.bo"
        with pytest.raises(ValueError, match="no es un correo"):
            await aplicar_correos(session, [{"cargo_id": str(vice.id), "correo": "malo"}], inst.id)
        await session.rollback()


def test_titulares_por_unidad_solo_el_cargo_titular():
    from app.services.cargos_core import titulares

    filas = [  # what core_rrhh.leer_titulares returns: unit, cargo name, full name only
        {"unidad_id": 54, "cargo": "VICEMINISTRO DE SEGURIDAD HIDRICA",
         "titular": "Lic. Ana Quispe"},
        {"unidad_id": 54, "cargo": "TECNICO I", "titular": "Pedro Rojas"},  # not the head
        {"unidad_id": 58, "cargo": "DIRECTOR(A) GENERAL DE RECURSOS HÍDRICOS Y RIEGO",
         "titular": "Ing. Luis Mamani"},
    ]  # fmt: skip
    t = titulares(BASE, filas)
    assert t == {54: "Lic. Ana Quispe", 58: "Ing. Luis Mamani"}


async def test_aplicar_titulares_solo_toca_titular():
    from app.services.cargos_core import aplicar_titulares

    arbol, _ = construir_arbol(BASE, CARGOS)
    async with SessionLocal() as session:
        inst = await _institucion(session)
        await cargar(session, arbol, inst.id)
        rows = {
            c.unidad: c
            for c in await session.scalars(select(Cargo).where(Cargo.institucion_id == inst.id))
        }
        vice, mini = rows["VICEMINISTERIO DE SEGURIDAD HIDRICA"], rows["DESPACHO MINISTERIAL"]
        vice.email, mini.titular_nombre = "v@produccion.gob.bo", "Nombre previo"
        await session.flush()
        filas = [
            {"cargo_id": str(vice.id), "titular": " Lic. Ana Quispe "},
            {"cargo_id": str(mini.id), "titular": ""},  # empty: left as it was
            {"cargo_id": str(uuid.uuid4()), "titular": "X"},
        ]
        r = await aplicar_titulares(session, filas, inst.id)
        assert r == {"actualizados": 1, "sin_cambios": 1, "desconocidos": 1}
        await session.refresh(vice)
        await session.refresh(mini)
        assert vice.titular_nombre == "Lic. Ana Quispe" and vice.email == "v@produccion.gob.bo"
        assert mini.titular_nombre == "Nombre previo"
        await session.rollback()
