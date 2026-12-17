import uuid

from sqlalchemy import select

from app.core.db import SessionLocal
from app.models import Auditoria, Cargo, Entidad, Escalamiento, Usuario
from app.models.base import Alcance, Origen, Rol
from tests.conftest import login
from tests.test_escalamiento import T0, _esc, _escenario, _run


async def _abierto(institucion):
    _, d, dire, vice, mini = await _escenario(institucion)
    await _run(T0)
    (esc,) = await _esc(d.id)
    return esc, dire, vice, mini


async def test_autoridad_atiende(client, institucion, make_user):
    esc, *_ = await _abierto(institucion)
    u = await make_user(Rol.autoridad)
    await login(client, u.email)
    lista = (await client.get("/api/escalamientos?abiertos=true")).json()
    fila = next(e for e in lista if e["id"] == str(esc.id))
    assert fila["motivo"] == "plazo_vencido" and fila["cargo"] == "Dir"
    r = await client.post(
        f"/api/escalamientos/{esc.id}/atender", json={"situacion": "Se convocó a mesa"}
    )
    assert r.status_code == 200 and r.json()["atendido_at"]
    r = await client.post(
        f"/api/escalamientos/{esc.id}/atender", json={"situacion": "Segunda gestión"}
    )
    assert r.status_code == 200
    async with SessionLocal() as s:
        e = await s.get(Escalamiento, esc.id)
        e.resuelto_at = e.iniciado_at
        await s.commit()
    r = await client.post(
        f"/api/escalamientos/{esc.id}/atender", json={"situacion": "Tercera gestión"}
    )
    assert r.status_code == 409


async def test_consulta_no_atiende_403(client, institucion, make_user):
    esc, *_ = await _abierto(institucion)
    u = await make_user(Rol.consulta)
    await login(client, u.email)
    r = await client.post(
        f"/api/escalamientos/{esc.id}/atender", json={"situacion": "Intento sin permiso"}
    )
    assert r.status_code == 403
    assert (await client.get("/api/escalamientos")).status_code == 403


async def test_otra_institucion_404(client, institucion, make_user):
    esc, *_ = await _abierto(institucion)
    async with SessionLocal() as s:
        otra = Entidad(
            nombre=f"Otra {uuid.uuid4().hex[:6]}", nivel=Alcance.nacional, origen=Origen.manual
        )
        s.add(otra)
        await s.commit()
    u = await make_user(Rol.analista, institucion_id=otra.id)
    await login(client, u.email)
    r = await client.post(
        f"/api/escalamientos/{esc.id}/atender", json={"situacion": "Intento ajeno aquí"}
    )
    assert r.status_code == 404
    assert (await client.get("/api/escalamientos")).json() == []
    admin_ajeno = await make_user(Rol.admin, institucion_id=otra.id)
    await login(client, admin_ajeno.email)
    r = await client.patch(f"/api/cargos/{esc.cargo_id}", json={"activo": False})
    assert r.status_code == 404


async def test_situacion_corta_422(client, institucion, make_user):
    esc, *_ = await _abierto(institucion)
    u = await make_user(Rol.analista)
    await login(client, u.email)
    r = await client.post(f"/api/escalamientos/{esc.id}/atender", json={"situacion": "corto"})
    assert r.status_code == 422


async def test_cargo_telefono_oculto_para_autoridad(client, institucion, make_user):
    await _abierto(institucion)
    analista = await make_user(Rol.analista)
    await login(client, analista.email)
    cargos = (await client.get("/api/cargos")).json()
    assert any(c["whatsapp"] and c["email"] for c in cargos)
    autoridad = await make_user(Rol.autoridad)
    await login(client, autoridad.email)
    assert (await client.get("/api/cargos")).status_code == 403
    # The escalation list embeds no contact either.
    assert "whatsapp" not in (await client.get("/api/escalamientos")).text


async def test_admin_activa_cargo_auditado(client, institucion, make_user):
    _, _, dire, vice, mini = await _escenario(institucion)
    async with SessionLocal() as s:
        (await s.get(Cargo, dire.id)).activo = False
        await s.commit()
    admin = await make_user(Rol.admin)
    await login(client, admin.email)
    r = await client.patch(
        f"/api/cargos/{dire.id}", json={"activo": True, "whatsapp": "+59171111111"}
    )
    assert r.status_code == 200 and r.json()["activo"] is True
    async with SessionLocal() as s:
        fila = await s.scalar(
            select(Auditoria).where(
                Auditoria.objeto_tipo == "cargo",
                Auditoria.objeto_id == str(dire.id),
                Auditoria.accion == "actualizar",
                Auditoria.despues["activo"].as_boolean().is_(True),
            )
        )
    assert fila.antes["activo"] is False and fila.despues["activo"] is True
    # A superior that would close a loop is rejected; a foreign id is a 404.
    r = await client.patch(f"/api/cargos/{mini.id}", json={"superior_id": str(dire.id)})
    assert r.status_code == 422
    r = await client.patch(f"/api/cargos/{mini.id}", json={"superior_id": str(uuid.uuid4())})
    assert r.status_code == 404
    r = await client.post(
        "/api/cargos", json={"nombre": "Dir 2", "nivel": "direccion", "superior_id": str(vice.id)}
    )
    assert r.status_code == 201


async def test_unidad_tuicion(client, institucion, make_user):
    _, _, dire, *_ = await _escenario(institucion)
    async with SessionLocal() as s:
        u = Entidad(
            nombre="Hija", nivel=Alcance.nacional, origen=Origen.manual, padre_id=institucion.id
        )
        s.add(u)
        await s.commit()
    admin = await make_user(Rol.admin)
    await login(client, admin.email)
    r = await client.patch(
        f"/api/unidades/{u.id}", json={"bajo_tuicion": True, "cargo_tutor_id": str(dire.id)}
    )
    assert r.status_code == 200 and r.json()["bajo_tuicion"] is True
    r = await client.patch(f"/api/usuarios/{admin.id}", json={"whatsapp": "+59172222222"})
    assert r.status_code == 200


async def test_unidad_tuicion_validaciones_y_persistencia(client, institucion, make_user):
    _, _, dire, *_ = await _escenario(institucion)
    async with SessionLocal() as s:
        u = Entidad(
            nombre="Hija2", nivel=Alcance.nacional, origen=Origen.manual, padre_id=institucion.id
        )
        otra = Entidad(
            nombre=f"Otra {uuid.uuid4().hex[:6]}", nivel=Alcance.nacional, origen=Origen.manual
        )
        s.add_all([u, otra])
        await s.flush()
        ajeno = Cargo(nombre="Ajeno", nivel="direccion", institucion_id=otra.id)
        s.add(ajeno)
        await s.commit()
    admin = await make_user(Rol.admin)
    await login(client, admin.email)
    r = await client.patch(f"/api/unidades/{u.id}", json={"bajo_tuicion": None})
    assert r.status_code == 422
    r = await client.patch(f"/api/unidades/{u.id}", json={"cargo_tutor_id": str(ajeno.id)})
    assert r.status_code == 404
    r = await client.patch(
        f"/api/unidades/{u.id}", json={"bajo_tuicion": True, "cargo_tutor_id": str(dire.id)}
    )
    assert r.status_code == 200
    async with SessionLocal() as s:
        e = await s.get(Entidad, u.id)
        assert e.bajo_tuicion is True and e.cargo_tutor_id == dire.id
    r = await client.patch(f"/api/usuarios/{admin.id}", json={"whatsapp": "+59172222222"})
    assert r.status_code == 200
    async with SessionLocal() as s:
        assert (await s.get(Usuario, admin.id)).whatsapp == "59172222222"


async def test_cargo_por_defecto_duplicado_409_y_id_malformado_422(client, institucion, make_user):
    await _escenario(institucion)  # vice is already por_defecto
    admin = await make_user(Rol.admin)
    await login(client, admin.email)
    r = await client.post(
        "/api/cargos", json={"nombre": "Otro", "nivel": "direccion", "por_defecto": True}
    )
    assert r.status_code == 409
    r = await client.post(
        "/api/cargos", json={"nombre": "X", "nivel": "direccion", "superior_id": "no-uuid"}
    )
    assert r.status_code == 422


async def test_resolver_evento_endpoint(client, institucion, make_user):
    from app.services import escalamiento as svc
    from tests.test_escalamiento import _evento

    caso, d, *_ = await _escenario(institucion)
    ev = await _evento(caso.id)
    async with SessionLocal() as s:
        await svc.subir_evento(s, caso.id, ev.id, T0)  # nothing open yet: opens an event one
        await s.commit()
    await _run(T0)
    (esc,), (otro,) = await _esc(ev.id), await _esc(d.id)
    autoridad = await make_user(Rol.autoridad)
    await login(client, autoridad.email)
    assert (await client.post(f"/api/escalamientos/{esc.id}/resolver")).status_code == 403
    analista = await make_user(Rol.analista)
    await login(client, analista.email)
    r = await client.post(f"/api/escalamientos/{esc.id}/resolver")
    assert r.status_code == 200 and r.json()["resuelto_at"]
    assert (await client.post(f"/api/escalamientos/{esc.id}/resolver")).status_code == 409
    async with SessionLocal() as s:
        fila = await s.scalar(
            select(Auditoria).where(
                Auditoria.objeto_tipo == "escalamiento",
                Auditoria.objeto_id == str(esc.id),
                Auditoria.accion == "actualizar",
            )
        )
    assert fila.despues["resuelto_at"]
    assert (await client.post(f"/api/escalamientos/{otro.id}/resolver")).status_code == 422


async def test_lista_trae_el_evento_de_un_escalamiento_por_evento(client, institucion, make_user):
    from app.services import escalamiento as svc
    from tests.test_escalamiento import _evento

    caso, *_ = await _escenario(institucion)
    ev = await _evento(caso.id)
    async with SessionLocal() as s:
        await svc.subir_evento(s, caso.id, ev.id, T0)
        await s.commit()
    await login(client, (await make_user(Rol.analista)).email)
    lista = (await client.get(f"/api/escalamientos?caso_id={caso.id}")).json()
    fila = next(e for e in lista if e["motivo"] == "evento_medios")
    assert fila["punto"]["tipo"] == "evento"
    assert fila["punto"]["evento"]["tipo"] == "bloqueo"
    assert fila["punto"]["evento"]["inicio"] is None  # the fixture event has no start date


async def test_whatsapp_valida_formato(client, institucion, make_user):
    _, _, dire, *_ = await _escenario(institucion)
    admin = await make_user(Rol.admin)
    await login(client, admin.email)
    for malo in ("7123", "+591 7111 1111", "abc59171111111", "1234567890123456"):
        r = await client.patch(f"/api/cargos/{dire.id}", json={"whatsapp": malo})
        assert r.status_code == 422, malo
        r = await client.patch(f"/api/usuarios/{admin.id}", json={"whatsapp": malo})
        assert r.status_code == 422, malo
    r = await client.post(
        "/api/cargos", json={"nombre": "Dir W", "nivel": "direccion", "whatsapp": "591-7111"}
    )
    assert r.status_code == 422
    r = await client.patch(f"/api/cargos/{dire.id}", json={"whatsapp": "+59171111111"})
    assert r.status_code == 200 and r.json()["whatsapp"] == "59171111111"
    r = await client.patch(f"/api/usuarios/{admin.id}", json={"whatsapp": "59172222222"})
    assert r.status_code == 200
    async with SessionLocal() as s:
        assert (await s.get(Usuario, admin.id)).whatsapp == "59172222222"
    r = await client.patch(f"/api/cargos/{dire.id}", json={"whatsapp": ""})
    assert r.status_code == 200 and r.json()["whatsapp"] is None


async def test_lista_dice_cuando_sube_y_a_quien(client, institucion, make_user):
    from app.services.asignacion import feriados, sumar_dias_habiles

    esc, *_ = await _abierto(institucion)
    await login(client, (await make_user(Rol.analista)).email)
    lista = (await client.get(f"/api/escalamientos?abiertos=true&caso_id={esc.caso_id}")).json()
    (fila,) = lista
    assert "tope_desde" in fila and "ultimo_recordatorio_at" in fila
    # Avisado a la dirección en T0: sube al viceministerio N días hábiles después.
    assert fila["sube_a"] == "Vice"
    assert fila["sube_el"] == sumar_dias_habiles(T0.date(), 1, feriados()).isoformat()


async def test_lista_trae_el_punto_del_escalamiento(client, institucion, make_user):
    esc, *_ = await _abierto(institucion)
    u = await make_user(Rol.autoridad)
    await login(client, u.email)
    lista = (await client.get(f"/api/escalamientos?abiertos=true&caso_id={esc.caso_id}")).json()
    fila = next(e for e in lista if e["id"] == str(esc.id))
    assert fila["punto"]["tipo"] == "demanda" and fila["punto"]["texto"]
    assert fila["punto"]["numero"] is not None
    async with SessionLocal() as s:
        e = await s.get(Escalamiento, esc.id)
        e.objeto_tipo, e.objeto_id = "evento", uuid.uuid4()
        await s.commit()
    lista = (await client.get(f"/api/escalamientos?abiertos=true&caso_id={esc.caso_id}")).json()
    assert next(e for e in lista if e["id"] == str(esc.id))["punto"] is None


async def test_en_la_entidad_muestra_la_entidad_y_sube_al_vice(client, institucion, make_user):
    from tests.test_escalamiento import _punto_de_entidad

    caso, d, ent, _, _ = await _punto_de_entidad(institucion, make_user)
    await _run(T0)
    u = await make_user(Rol.analista)
    await login(client, u.email)
    lista = (await client.get(f"/api/escalamientos?abiertos=true&caso_id={caso.id}")).json()
    (fila,) = lista
    assert fila["cargo"] == ent.nombre and fila["sube_a"] == "Vice"


async def test_admin_carga_el_enlace_del_cargo(client, institucion, make_user):
    _, _, dire, *_ = await _escenario(institucion)
    admin = await make_user(Rol.admin)
    await login(client, admin.email)
    r = await client.patch(
        f"/api/cargos/{dire.id}",
        json={
            "enlace_nombre": "Ana Quispe",
            "enlace_email": "ana@x.bo",
            "enlace_whatsapp": "+59172222222",
        },
    )
    assert r.status_code == 200
    assert (r.json()["enlace_nombre"], r.json()["enlace_email"], r.json()["enlace_whatsapp"]) == (
        "Ana Quispe",
        "ana@x.bo",
        "59172222222",  # stored without "+", like the cargo's own WhatsApp
    )
    malo = await client.patch(f"/api/cargos/{dire.id}", json={"enlace_email": "sin-arroba"})
    assert malo.status_code == 422
    # Clearing the liaison falls back to the cargo's own contacts.
    r = await client.patch(f"/api/cargos/{dire.id}", json={"enlace_email": None})
    assert r.json()["enlace_email"] is None


async def test_admin_loads_the_titular_phone_and_extension(client, make_user, institucion):
    _, _, dire, *_ = await _escenario(institucion)
    await login(client, (await make_user(Rol.admin)).email)
    r = await client.patch(f"/api/cargos/{dire.id}", json={"celular": "71234567", "interno": "123"})
    assert r.status_code == 200 and (r.json()["celular"], r.json()["interno"]) == (
        "71234567",
        "123",
    )
    assert (
        await client.patch(f"/api/cargos/{dire.id}", json={"interno": "12a"})
    ).status_code == 422
