from datetime import UTC, date, datetime

from sqlalchemy import select

from app.core.db import SessionLocal
from app.models import Escalamiento, Seguimiento
from app.models.base import Rol
from app.models.demanda import EstadoDemanda
from app.models.escalamiento import MotivoEscalamiento
from app.services import escalamiento
from tests.conftest import login
from tests.test_asignacion import _caso, _cuerpo, _unidad
from tests.test_standby import _cerrar, _estado

MOTIVO = "Todos los compromisos fueron cumplidos."


async def _como(client, make_user, rol=Rol.analista, **extra):
    u = await make_user(rol, **extra)
    await login(client, u.email)
    return u


async def _escalamiento(caso_id, objeto_id, objeto_tipo="demanda"):
    async with SessionLocal() as s:
        esc = Escalamiento(
            caso_id=caso_id,
            objeto_tipo=objeto_tipo,
            objeto_id=objeto_id,
            motivo=MotivoEscalamiento.plazo_vencido,
            iniciado_at=datetime.now(UTC),
        )
        s.add(esc)
        await s.commit()
        return esc.id


async def test_cerrar_solo_desde_vigilancia(client, make_user, institucion):
    await _como(client, make_user)
    derivado, *_ = await _caso(institucion, estado="derivado")
    r = await client.post(f"/api/casos/{derivado.id}/cerrar", json={"motivo": MOTIVO})
    assert r.status_code == 409
    caso, *_ = await _caso(institucion, estado="vigilancia")
    r = await client.post(f"/api/casos/{caso.id}/cerrar", json={"motivo": MOTIVO})
    assert r.status_code == 200
    assert await _estado(caso.id) == "cerrado"
    async with SessionLocal() as s:
        situaciones = await s.scalars(
            select(Seguimiento.situacion).where(Seguimiento.caso_id == caso.id)
        )
        assert f"Caso cerrado: {MOTIVO}" in list(situaciones)


async def test_cerrar_exige_motivo(client, make_user, institucion):
    await _como(client, make_user)
    caso, *_ = await _caso(institucion, estado="vigilancia")
    r = await client.post(f"/api/casos/{caso.id}/cerrar", json={"motivo": "corto"})
    assert r.status_code == 422
    assert await _estado(caso.id) == "vigilancia"


async def test_entidad_no_cierra(client, make_user, institucion):
    unidad = await _unidad(institucion.id)
    await _como(client, make_user, Rol.entidad, entidad_id=unidad.id)
    caso, *_ = await _caso(institucion, estado="vigilancia")
    r = await client.post(f"/api/casos/{caso.id}/cerrar", json={"motivo": MOTIVO})
    assert r.status_code == 403


async def test_resolver_ultimo_escalamiento_saca_de_escalado(institucion):
    caso, demanda, _ = await _caso(institucion, estado="escalado")
    esc_id = await _escalamiento(caso.id, demanda.id)
    async with SessionLocal() as s:
        esc = await s.get(Escalamiento, esc_id)
        await escalamiento.resolver(s, esc, datetime.now(UTC))
        await s.commit()
    assert await _estado(caso.id) == "derivado"


async def test_resolver_uno_de_dos_escalamientos_no_saca_de_escalado(institucion):
    caso, demanda, compromiso = await _caso(institucion, estado="escalado")
    esc_id = await _escalamiento(caso.id, demanda.id)
    await _escalamiento(caso.id, compromiso.id, "compromiso")
    async with SessionLocal() as s:
        await escalamiento.resolver(s, await s.get(Escalamiento, esc_id), datetime.now(UTC))
        await s.commit()
    assert await _estado(caso.id) == "escalado"


async def test_vigilancia_resuelve_escalamientos(institucion):
    caso, demanda, compromiso = await _caso(institucion, estado="escalado")
    esc_id = await _escalamiento(caso.id, demanda.id)
    await _cerrar(caso, demanda, compromiso, d=EstadoDemanda.cumplida)
    assert await _estado(caso.id) == "vigilancia"
    async with SessionLocal() as s:
        assert (await s.get(Escalamiento, esc_id)).resuelto_at is not None


async def _evento(client, caso_id, tipo="bloqueo"):
    return await client.post(
        f"/api/casos/{caso_id}/eventos", json={"tipo_evento": tipo, "estado": "activo"}
    )


async def test_evento_que_escala_pasa_a_conflicto(client, make_user, institucion):
    await _como(client, make_user)
    caso, *_ = await _caso(institucion, estado="derivado")
    assert (await _evento(client, caso.id)).status_code == 201
    assert await _estado(caso.id) == "conflicto"
    vig, *_ = await _caso(institucion, estado="vigilancia")
    assert (await _evento(client, vig.id)).status_code == 201
    assert await _estado(vig.id) == "vigilancia"


async def test_acuerdo_en_conflicto_pasa_a_acuerdo(client, make_user, institucion):
    await _como(client, make_user)
    caso, *_ = await _caso(institucion, estado="conflicto")
    r = await client.post(
        f"/api/casos/{caso.id}/acuerdos", json={"fecha_firma": date.today().isoformat()}
    )
    assert r.status_code == 201
    assert await _estado(caso.id) == "acuerdo"


async def test_asignar_compromiso_saca_de_acuerdo(client, make_user, institucion):
    await _como(client, make_user)
    unidad = await _unidad(institucion.id)
    caso, _, compromiso = await _caso(institucion, estado="acuerdo")
    r = await client.post(
        "/api/asignaciones", json=_cuerpo(compromiso.id, unidad.id, tipo="compromiso")
    )
    assert r.status_code == 200, r.text
    assert await _estado(caso.id) == "en_atencion"


async def test_cerrar_resuelve_los_escalamientos_abiertos(client, make_user, institucion):
    await _como(client, make_user)
    caso, demanda, _ = await _caso(institucion, estado="vigilancia")
    esc_id = await _escalamiento(caso.id, demanda.id)
    r = await client.post(f"/api/casos/{caso.id}/cerrar", json={"motivo": MOTIVO})
    assert r.status_code == 200
    async with SessionLocal() as s:
        assert (await s.get(Escalamiento, esc_id)).resuelto_at is not None


async def test_evento_en_caso_cerrado_no_escala_pero_en_vigilancia_si(
    client, make_user, institucion, monkeypatch
):
    llamadas = []

    async def espia(session, caso_id, evento_id, ahora):
        llamadas.append(caso_id)

    monkeypatch.setattr(escalamiento, "subir_evento", espia)
    await _como(client, make_user)
    cerrado, *_ = await _caso(institucion, estado="cerrado")
    assert (await _evento(client, cerrado.id)).status_code == 409  # B2-08: read-only
    assert llamadas == []
    vig, *_ = await _caso(institucion, estado="vigilancia")
    assert (await _evento(client, vig.id)).status_code == 201
    assert llamadas == [vig.id]


async def test_agregar_a_caso_cerrado_es_409(client, make_user, institucion):
    await _como(client, make_user)
    caso, *_ = await _caso(institucion, estado="cerrado")
    r = await client.post(f"/api/casos/{caso.id}/demandas", json={"texto": "Nueva demanda"})
    assert r.status_code == 409 and r.json()["detail"] == "El caso está cerrado."
    r = await client.post(
        f"/api/casos/{caso.id}/acuerdos", json={"fecha_firma": date.today().isoformat()}
    )
    assert r.status_code == 409 and r.json()["detail"] == "El caso está cerrado."
