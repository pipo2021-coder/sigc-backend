import uuid
from datetime import UTC, datetime, timedelta

from sqlalchemy import select

from app.core.db import SessionLocal
from app.models import (
    Acuerdo,
    Cargo,
    Caso,
    CasoDocumento,
    Compromiso,
    Demanda,
    Documento,
    Entidad,
    Escalamiento,
    Evento,
    Respuesta,
)
from app.models.base import Alcance, Origen, Rol
from app.models.caso import TipoOrigen
from app.models.demanda import EstadoCompromiso
from app.models.escalamiento import MotivoEscalamiento
from tests.conftest import codigo_caso, login
from tests.test_panorama import _limpiar  # noqa: F401

AHORA = datetime.now(UTC)


def _h(horas):
    return AHORA - timedelta(hours=horas)


async def _escenario(inst_id, origen=Origen.codice, tipo=TipoOrigen.pliego, created=None):
    """One case with one item of every feed source, 5h..0.5h old (oldest first)."""
    async with SessionLocal() as s:
        caso = Caso(
            id=uuid.uuid4(),
            codigo=codigo_caso(),
            tipo_origen=tipo,
            titulo="Caso feed",
            estado="conflicto",
            alcance=Alcance.nacional,
            institucion_propietaria_id=inst_id,
            origen=origen,
            created_at=created or _h(5),
        )
        s.add(caso)
        await s.flush()
        cargo = Cargo(
            nombre="Vice feed", nivel="viceministerio", institucion_id=inst_id, activo=True
        )
        doc = Documento(tipo="acta", archivo_path="x", sha256=uuid.uuid4().hex * 2)
        dem = Demanda(caso_id=caso.id, numero=3, texto="d", origen=Origen.manual)
        acu = Acuerdo(caso_id=caso.id, origen=Origen.manual)
        s.add_all([cargo, doc, dem, acu])
        await s.flush()
        s.add_all(
            [
                CasoDocumento(
                    caso_id=caso.id, documento_id=doc.id, origen=Origen.manual, created_at=_h(4)
                ),
                Respuesta(demanda_id=dem.id, origen=Origen.manual, created_at=_h(3)),
                Evento(
                    caso_id=caso.id,
                    tipo_evento_id="bloqueo",
                    estado="activo",
                    ruta="Ruta 4",
                    origen=Origen.manual,
                    created_at=_h(2),
                ),
                Escalamiento(
                    caso_id=caso.id,
                    objeto_tipo="demanda",
                    objeto_id=dem.id,
                    motivo=MotivoEscalamiento.plazo_vencido,
                    escalon=1,
                    cargo_id=cargo.id,
                    iniciado_at=_h(9),
                    ultimo_aviso_at=_h(1),
                ),
                Compromiso(
                    acuerdo_id=acu.id,
                    demanda_id=dem.id,
                    texto="c",
                    estado=EstadoCompromiso.cumplido,
                    origen=Origen.manual,
                    updated_at=_h(0.5),
                ),
            ]
        )
        await s.commit()
        return caso


async def _get(client, make_user, inst, **params):
    user = await make_user(Rol.analista)
    await login(client, user.email)
    r = await client.get("/api/tablero/actividad", params=params)
    return r


async def test_actividad_names_the_top_cargo_for_a_tope_row(client, institucion, make_user):
    caso = await _escenario(institucion.id)
    async with SessionLocal() as s:
        gab = Cargo(nombre="Gabinete feed", nivel="gabinete", institucion_id=institucion.id)
        s.add(gab)
        await s.flush()
        esc = await s.scalar(select(Escalamiento).where(Escalamiento.caso_id == caso.id))
        # At the top `cargo_id` stays the responsible one and `escalon` does not rise.
        esc.escalon, esc.tope_desde = 0, esc.ultimo_aviso_at
        esc.avisados = [str(esc.cargo_id), str(gab.id)]
        await s.commit()
    items = (await _get(client, make_user, institucion)).json()["items"]
    assert "Escalamiento subió a Gabinete feed" in [i["texto"] for i in items]


async def test_actividad_merges_sources_newest_first(client, institucion, make_user):
    caso = await _escenario(institucion.id)
    r = await _get(client, make_user, institucion)
    assert r.status_code == 200
    items = r.json()["items"]
    assert [i["tipo"] for i in items] == [
        "compromiso_cumplido",
        "escalamiento",
        "evento",
        "respuesta",
        "documento",
        "caso_nuevo",
    ]
    assert [i["texto"] for i in items] == [
        "Compromiso 3 cumplido",
        "Escalamiento subió a Vice feed",
        "Bloqueo de vías registrado en Ruta 4",
        "Respuesta recibida (punto 3)",
        "Acta subida al caso",
        "Pliego recibido por CÓDICE",
    ]
    assert items[0]["caso"] == {"id": str(caso.id), "codigo": caso.codigo}
    assert items[0]["fecha"].endswith(("+00:00", "Z")) or "+" in items[0]["fecha"]
    r = await _get(client, make_user, institucion, limit=2)
    assert len(r.json()["items"]) == 2
    assert (await _get(client, make_user, institucion, limit=31)).status_code == 422
    assert (await _get(client, make_user, institucion, departamento="Atlantis")).status_code == 422


async def test_actividad_scoped_to_institution(client, institucion, make_user):
    async with SessionLocal() as s:
        otra = Entidad(nombre="Otra feed", nivel=Alcance.nacional, origen=Origen.manual)
        s.add(otra)
        await s.commit()
    await _escenario(otra.id, created=_h(1))
    mia = await _escenario(institucion.id)
    items = (await _get(client, make_user, institucion)).json()["items"]
    assert {i["caso"]["id"] for i in items} == {str(mia.id)}


async def test_actividad_has_no_person_data(client, institucion, make_user):
    await _escenario(institucion.id, origen=Origen.manual, tipo=TipoOrigen.conflicto)
    items = (await _get(client, make_user, institucion)).json()["items"]
    assert items[-1]["texto"] == "Conflicto registrado a mano"
    for i in items:
        assert set(i) == {"tipo", "fecha", "caso", "texto"}
        assert set(i["caso"]) == {"id", "codigo"}
    cuerpo = str(items).lower()
    for palabra in ("representante", "contacto", "email"):
        assert palabra not in cuerpo
