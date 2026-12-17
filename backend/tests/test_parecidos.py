import uuid

from sqlalchemy import select

from app.core.db import SessionLocal
from app.models import CasoActor, Organizacion, Sector
from app.models.base import Origen
from app.models.caso import RolActor
from app.services.parecidos import casos_parecidos
from tests.test_asignacion import _caso

TIRAQUE = "031601"


async def _org(caso_id, rol=RolActor.demandante):
    """An organization known by an alias, linked to the case; returns (name, alias)."""
    nombre = f"CENTRAL DE REGANTES {uuid.uuid4().hex[:6]}"
    alias = f"Regantes {uuid.uuid4().hex[:6]}"
    async with SessionLocal() as s:
        org = Organizacion(
            id=uuid.uuid4(), nombre_normalizado=nombre, alias=[alias], origen=Origen.manual
        )
        s.add(org)
        await s.flush()
        s.add(CasoActor(caso_id=caso_id, organizacion_id=org.id, rol=rol))
        await s.commit()
    return nombre, alias


async def _sectores():
    async with SessionLocal() as s:
        return list(await s.scalars(select(Sector.codigo).order_by(Sector.codigo).limit(2)))


async def _ids(institucion, organizacion=None, municipio=None, sector=None, **kw):
    async with SessionLocal() as s:
        casos = await casos_parecidos(s, institucion.id, organizacion, municipio, sector, **kw)
    return [c.id for c in casos]


async def test_same_organization_by_alias(institucion):
    caso, _, _ = await _caso(institucion, estado="vigilancia")
    _, alias = await _org(caso.id)
    assert await _ids(institucion, organizacion=alias) == [caso.id]


async def test_demandado_does_not_count(institucion):
    caso, _, _ = await _caso(institucion, estado="vigilancia")
    nombre, _ = await _org(caso.id, RolActor.demandado)
    assert await _ids(institucion, organizacion=nombre) == []


async def test_same_municipality_and_sector_newest_first(institucion):
    a, b = await _sectores()
    viejo, _, _ = await _caso(institucion, estado="vigilancia", municipio_ine=TIRAQUE, sector_id=a)
    nuevo, _, _ = await _caso(institucion, estado="vigilancia", municipio_ine=TIRAQUE)
    await _caso(institucion, estado="vigilancia", municipio_ine=TIRAQUE, sector_id=b)
    # A case without a sector matches any sector; a different sector does not.
    assert await _ids(institucion, municipio=TIRAQUE, sector=a) == [nuevo.id, viejo.id]
    assert len(await _ids(institucion, municipio=TIRAQUE)) == 3


async def test_other_institution_and_active_cases_are_left_out(institucion):
    caso, _, _ = await _caso(institucion, estado="en_atencion", municipio_ine=TIRAQUE)
    nombre, _ = await _org(caso.id)
    assert await _ids(institucion, organizacion=nombre, municipio=TIRAQUE) == []
    assert await _ids(institucion, nombre, estados=("en_atencion",)) == [caso.id]
    async with SessionLocal() as s:
        otra = await casos_parecidos(s, uuid.uuid4(), nombre, TIRAQUE, None, ("en_atencion",))
    assert otra == []


async def test_nothing_to_compare_returns_nothing(institucion):
    await _caso(institucion, estado="vigilancia")
    assert await _ids(institucion, organizacion="NADIE CONOCIDO") == []


async def test_organization_match_ignores_accents_case_and_spaces(institucion):
    caso, _, _ = await _caso(institucion, estado="vigilancia")
    nombre, alias = await _org(caso.id)
    async with SessionLocal() as s:
        org = await s.scalar(select(Organizacion).where(Organizacion.nombre_normalizado == nombre))
        org.nombre_normalizado = f"Asociación de Regantes {uuid.uuid4().hex[:6]}"
        org.alias = [f"Ñandú {uuid.uuid4().hex[:6]}"]
        nombre, alias = org.nombre_normalizado, org.alias[0]
        await s.commit()
    variante = f"  {nombre.replace('ó', 'o').upper()} "
    assert await _ids(institucion, organizacion=variante) == [caso.id]
    assert await _ids(institucion, organizacion=alias.replace("Ñ", "N").lower()) == [caso.id]
    assert await _ids(institucion, organizacion=nombre + " x") == []


async def test_all_but_closed_organization_first_then_standby_first(institucion):
    activo, _, _ = await _caso(institucion, estado="en_atencion")
    nombre, _ = await _org(activo.id)
    vigilancia, _, _ = await _caso(institucion, estado="vigilancia")
    async with SessionLocal() as s:
        org = await s.scalar(select(Organizacion).where(Organizacion.nombre_normalizado == nombre))
        s.add(CasoActor(caso_id=vigilancia.id, organizacion_id=org.id, rol=RolActor.demandante))
        await s.commit()
    cerrado, _, _ = await _caso(institucion, estado="cerrado", municipio_ine=TIRAQUE)
    municipio, _, _ = await _caso(institucion, estado="vigilancia", municipio_ine=TIRAQUE)
    activo_municipio, _, _ = await _caso(institucion, estado="en_atencion", municipio_ine=TIRAQUE)
    ids = await _ids(
        institucion, nombre, TIRAQUE, estados=None, estados_por_municipio=("vigilancia",)
    )
    # Organization matches first (standby before active), then the municipality; never closed.
    assert ids == [vigilancia.id, activo.id, municipio.id]
    assert cerrado.id not in ids and activo_municipio.id not in ids


async def test_organizacion_parecida(institucion):
    from app.services.parecidos import organizacion_parecida

    caso, _, _ = await _caso(institucion, estado="vigilancia")
    nombre, alias = await _org(caso.id)
    async with SessionLocal() as s:
        assert (await organizacion_parecida(s, f" {nombre.lower()} ")).nombre_normalizado == nombre
        assert (await organizacion_parecida(s, alias.upper())).nombre_normalizado == nombre
        assert await organizacion_parecida(s, nombre + " x") is None
        assert await organizacion_parecida(s, None) is None


async def _org_nombre(caso_id, nombre, sigla=None):
    async with SessionLocal() as s:
        org = Organizacion(
            id=uuid.uuid4(), nombre_normalizado=nombre, sigla=sigla, origen=Origen.manual
        )
        s.add(org)
        await s.flush()
        s.add(CasoActor(caso_id=caso_id, organizacion_id=org.id, rol=RolActor.demandante))
        await s.commit()


async def test_sigla_in_parentheses_of_the_stored_name(institucion):
    # Simulacro 05/11/2026: the case kept "Central ... del Bajo Paraguá (CECIBAP)" with no sigla
    # and the response note only said "CECIBAP": it found no case.
    sigla = "Q" + uuid.uuid4().hex[:7].upper().translate(str.maketrans("0123456789", "GHIJKLMNOP"))
    caso, _, _ = await _caso(institucion, estado="derivado")
    await _org_nombre(caso.id, f"Central de Comunidades Indígenas del Bajo Paraguá ({sigla})")
    assert await _ids(institucion, organizacion=sigla, estados=None) == [caso.id]


async def test_sigla_in_parentheses_of_the_searched_name(institucion):
    sigla = "Q" + uuid.uuid4().hex[:7].upper().translate(str.maketrans("0123456789", "GHIJKLMNOP"))
    caso, _, _ = await _caso(institucion, estado="derivado")
    await _org_nombre(caso.id, sigla, sigla=sigla)
    buscado = f"Central de Comunidades del Bajo Paraguá ({sigla})"
    assert await _ids(institucion, organizacion=buscado, estados=None) == [caso.id]


async def test_sigla_first_and_the_long_name_in_parentheses_without_stopwords(institucion):
    # Simulacro 06/11/2026 (E19): "CRT (Central Regantes Tarata)" did not find the case of the
    # "Central de Regantes de Tarata": it proposed a duplicate case.
    lugar = uuid.uuid4().hex[:8]
    caso, _, _ = await _caso(institucion, estado="derivado")
    await _org_nombre(caso.id, f"Central de Regantes de {lugar}")
    buscado = f"CRT (Central Regantes {lugar})"
    assert await _ids(institucion, organizacion=buscado, estados=None) == [caso.id]


async def test_stopwords_do_not_make_another_organization(institucion):
    lugar = uuid.uuid4().hex[:8]
    caso, _, _ = await _caso(institucion, estado="derivado")
    await _org_nombre(caso.id, f"Central de Regantes de {lugar}")
    assert await _ids(institucion, organizacion=f"Central Regantes {lugar}", estados=None) == [
        caso.id
    ]
    assert await _ids(institucion, organizacion=f"Central Productores {lugar}", estados=None) == []
