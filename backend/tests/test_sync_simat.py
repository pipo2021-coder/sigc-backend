import json
import uuid
from datetime import date, timedelta

from sqlalchemy import select, update

from app.core import dates
from app.core.config import settings
from app.core.db import SessionLocal
from app.models import (
    Auditoria,
    Caso,
    CasoActor,
    Demanda,
    Entidad,
    MuestraRevision,
    Organizacion,
    Propuesta,
    Seguimiento,
    SyncSimat,
)
from app.models.base import Alcance, Calidad, Origen, Rol
from app.models.caso import RolActor
from app.models.propuesta import EstadoPropuesta
from app.models.sync import EstadoSync
from app.services.reversion import MARCA
from app.services.sync_simat import encolar
from tests.test_asignacion import _caso


async def _correr(institucion, monkeypatch, desde=date(2020, 1, 1)):
    monkeypatch.setattr(settings, "admin_institucion", institucion.nombre)
    monkeypatch.setattr(settings, "simat_envio_activo", True)  # off queues nothing (B5-20)
    monkeypatch.setattr(settings, "simat_envio_desde", desde)
    async with SessionLocal() as s:
        return await encolar(s)


async def _filas(caso_id):
    async with SessionLocal() as s:
        return list(
            await s.scalars(
                select(SyncSimat)
                .where(SyncSimat.objeto_id == caso_id)
                .order_by(SyncSimat.created_at)
            )
        )


async def _set(caso_id, **vals):
    async with SessionLocal() as s:
        await s.execute(update(Caso).where(Caso.id == caso_id).values(**vals))
        await s.commit()


async def test_new_case_queued_as_crear_once(institucion, monkeypatch):
    caso, _, _ = await _caso(institucion)
    assert (await _correr(institucion, monkeypatch))["nuevos"] == 1
    (fila,) = await _filas(caso.id)
    assert fila.operacion == "crear" and fila.estado == EstadoSync.pendiente
    p = fila.payload
    assert p["codigo"] == caso.codigo and p["demandas"][0]["numero"] == 1
    assert p["acuerdos"][0]["compromisos"][0]["texto"] == "Construir el pozo"
    assert (await _correr(institucion, monkeypatch))["sin_cambios"] == 1
    assert len(await _filas(caso.id)) == 1


async def test_edit_replaces_pending_row(institucion, monkeypatch):
    caso, _, _ = await _caso(institucion)
    await _correr(institucion, monkeypatch)
    await _set(caso.id, titulo="Otro título")
    assert (await _correr(institucion, monkeypatch))["actualizados"] == 1
    (fila,) = await _filas(caso.id)
    assert fila.payload["titulo"] == "Otro título" and fila.operacion == "crear"


async def test_edit_after_sent_creates_actualizar(institucion, monkeypatch):
    caso, _, _ = await _caso(institucion)
    await _correr(institucion, monkeypatch)
    async with SessionLocal() as s:
        await s.execute(
            update(SyncSimat).where(SyncSimat.objeto_id == caso.id).values(estado="enviado")
        )
        await s.commit()
    await _set(caso.id, titulo="Cambió")
    await _correr(institucion, monkeypatch)
    filas = await _filas(caso.id)
    assert [f.estado for f in filas] == [EstadoSync.enviado, EstadoSync.pendiente]
    assert filas[1].operacion == "actualizar" and filas[0].payload["titulo"] != "Cambió"


async def test_migrated_simat_case_gets_a_base_row_then_edits_queue_actualizar(
    institucion, monkeypatch
):
    caso, _, _ = await _caso(institucion)
    # As carga_simat.cargar_caso leaves a migrated case: origen simat, calidad validado.
    await _set(
        caso.id,
        origen=Origen.simat,
        calidad=Calidad.validado,
        simat_id=900000 + caso.id.int % 99999,
    )
    await _correr(institucion, monkeypatch)
    (base,) = await _filas(caso.id)
    assert (base.estado, base.operacion) == (EstadoSync.base, "base")
    assert (await _correr(institucion, monkeypatch))["sin_cambios"] >= 1
    assert len(await _filas(caso.id)) == 1
    await _set(caso.id, titulo="Editado en el SIGC")
    await _correr(institucion, monkeypatch)
    base, fila = await _filas(caso.id)
    assert base.estado == EstadoSync.base
    assert (fila.estado, fila.operacion) == (EstadoSync.pendiente, "actualizar")


async def test_other_institution_not_queued(institucion, monkeypatch):
    caso, _, _ = await _caso(institucion)
    otra = uuid.uuid4()
    async with SessionLocal() as s:
        s.add(
            Entidad(
                id=otra,
                nombre=f"Otra {otra.hex[:6]}",
                nivel=Alcance.nacional,
                origen=Origen.manual,
            )
        )
        await s.commit()
    await _set(caso.id, institucion_propietaria_id=otra)
    await _correr(institucion, monkeypatch)
    assert await _filas(caso.id) == []


async def test_error_row_then_edit_is_still_crear(institucion, monkeypatch):
    caso, _, _ = await _caso(institucion)
    await _correr(institucion, monkeypatch)
    async with SessionLocal() as s:
        await s.execute(
            update(SyncSimat).where(SyncSimat.objeto_id == caso.id).values(estado="error")
        )
        await s.commit()
    await _set(caso.id, titulo="Cambió")
    await _correr(institucion, monkeypatch)
    ultima = (await _filas(caso.id))[-1]
    assert ultima.estado == EstadoSync.pendiente and ultima.operacion == "crear"


async def test_writing_back_simat_id_does_not_requeue(institucion, monkeypatch):
    caso, _, _ = await _caso(institucion)
    await _correr(institucion, monkeypatch)
    await _set(caso.id, simat_id=800000 + caso.id.int % 99999)
    assert (await _correr(institucion, monkeypatch))["sin_cambios"] == 1
    assert len(await _filas(caso.id)) == 1


async def test_payload_has_no_people_or_contacts(institucion, monkeypatch):
    caso, _, _ = await _caso(institucion)
    async with SessionLocal() as s:
        s.add(
            Seguimiento(
                caso_id=caso.id,
                situacion="Llamar a Juan Perez al 71234567 juan@example.com",
                fuente="Contacto: Maria Lopez 72223333",
                origen=Origen.manual,
            )
        )
        await s.commit()
    await _correr(institucion, monkeypatch)
    (fila,) = await _filas(caso.id)
    # The follow-up text now travels as written (SIMAT needs it); what stays out is any contact
    # structure: the snapshot has no person/contact fields, only these seguimiento keys.
    crudo = json.dumps(fila.payload, ensure_ascii=False)
    for prohibido in ("71234567", "72223333", "example.com"):
        assert prohibido not in crudo
    (seg,) = fila.payload["seguimientos"]
    assert set(seg) == {
        "id", "fecha", "fase", "tendencia", "situacion", "fuente", "fuente_tipo",
        "medida_presion", "origen",
    }  # fmt: skip
    assert not {"contacto", "telefono", "email", "correo"} & set(fila.payload)


async def test_overlapping_run_is_skipped(institucion, monkeypatch):
    from sqlalchemy import text

    from app.core.db import engine
    from app.services.sync_simat import LOCK_KEY

    async with engine.connect() as otra:
        await otra.scalar(text("SELECT pg_advisory_lock(:k)"), {"k": LOCK_KEY})
        try:
            assert await _correr(institucion, monkeypatch) == {"omitido": 1}
        finally:
            await otra.scalar(text("SELECT pg_advisory_unlock(:k)"), {"k": LOCK_KEY})


async def _foto_de(caso_id):
    from app.services.sync_simat import _foto

    async with SessionLocal() as s:
        return await _foto(s, await s.get(Caso, caso_id))


async def test_foto_includes_actors_hdr_followups_and_replies(institucion):
    from datetime import date

    from app.models import CasoActor, Municipio, Organizacion, Respuesta, StagingCodiceDocumento
    from app.models.caso import RolActor
    from tests.test_asignacion import _unidad

    vice = await _unidad(institucion.id, sigla="vdaya")
    unidad = await _unidad(vice.id, sigla="DIR")
    caso, demanda, compromiso = await _caso(institucion)
    nur = uuid.uuid4().hex[:8]
    async with SessionLocal() as s:
        muni = await s.scalar(select(Municipio).limit(1))
        org = Organizacion(nombre_normalizado="Comunidad Uno", origen=Origen.manual)
        seg = Seguimiento(
            caso_id=caso.id, fecha=date(2026, 5, 1), situacion="Bloqueo", fase="manifiesta",
            tendencia="crece", fuente="Prensa", origen=Origen.manual,
            fuente_tipo="terreno", medida_presion_id="amenaza",
        )  # fmt: skip
        resp_d = Respuesta(
            demanda_id=demanda.id,
            entidad_id=unidad.id,
            fecha=date(2026, 6, 2),
            cite="CITE-1",
            origen=Origen.codice,
        )
        resp_c = Respuesta(
            compromiso_id=compromiso.id, entidad_id=unidad.id, fecha=date(2026, 6, 3),
            cite="CITE-2", origen=Origen.manual,
        )  # fmt: skip
        s.add_all([org, seg, resp_d, resp_c])
        await s.flush()
        s.add_all(
            [
                CasoActor(caso_id=caso.id, organizacion_id=org.id, rol=RolActor.demandante),
                StagingCodiceDocumento(
                    archivo="fuenteX", id_fuente=nur,
                    payload={"nur": nur, "fecha_creacion": "2026-04-05 10:11:12"},
                    hash_registro="x",
                ),
            ]
        )  # fmt: skip
        await s.execute(
            update(Demanda)
            .where(Demanda.id == demanda.id)
            .values(entidad_responsable_id=unidad.id, simat_punto_id=77)
        )
        await s.execute(
            update(Caso)
            .where(Caso.id == caso.id)
            .values(
                municipio_ine=muni.codigo_ine,
                codice_expediente=f"fuenteX:{nur}",
                descripcion="Presentado por: Juan Pérez\nResto",
            )
        )
        await s.commit()
    f = await _foto_de(caso.id)
    assert f["actores"] == {"demandantes": ["Comunidad Uno"], "demandado": "vdaya"}
    assert f["viceministerio"] == "vdaya"
    assert f["presentado_por"] == "Juan Pérez"
    assert f["hdr"] == {"nur": nur, "fecha": "2026-04-05"}
    assert f["municipio"] == {"nombre": muni.nombre, "departamento": muni.departamento}
    assert f["seguimientos"] == [
        {
            "id": str(seg.id), "fecha": "2026-05-01", "fase": "manifiesta",
            "tendencia": "crece", "situacion": "Bloqueo", "fuente": "Prensa",
            "fuente_tipo": "Terreno", "medida_presion": "Amenaza o ultimátum", "origen": "manual",
        }
    ]  # fmt: skip
    d = f["demandas"][0]
    assert (d["id"], d["simat_punto_id"], d["origen"]) == (str(demanda.id), 77, "manual")
    assert d["respuestas"] == [
        {
            "id": str(resp_d.id), "fecha": "2026-06-02", "entidad": unidad.nombre,
            "texto": "CITE-1", "origen": "codice",
        }
    ]  # fmt: skip
    c = f["acuerdos"][0]["compromisos"][0]
    assert c["id"] == str(compromiso.id) and c["origen"] == "manual"
    assert c["respuestas"][0]["texto"] == "CITE-2" and f["acuerdos"][0]["origen"] == "manual"


async def test_presentado_por_when_no_actor(institucion):
    caso, _, _ = await _caso(institucion)
    f = await _foto_de(caso.id)
    assert f["presentado_por"] is None and f["actores"]["demandantes"] == []
    assert f["actores"]["demandado"] == settings.simat_institucion_texto
    assert f["viceministerio"] is None and f["hdr"] is None and f["municipio"] is None
    await _set(caso.id, descripcion="Presentado por: Federación X\notra línea")
    assert (await _foto_de(caso.id))["presentado_por"] == "Federación X"


async def test_rebase_migrated_cases_do_not_enqueue(institucion, monkeypatch):
    from app.services.sync_simat import rebase

    caso, _, _ = await _caso(institucion)
    await _set(caso.id, origen=Origen.simat, calidad=Calidad.validado, simat_id=700000)
    await _correr(institucion, monkeypatch)
    (base,) = await _filas(caso.id)
    # Simulate an older snapshot shape: the stored hash no longer matches.
    async with SessionLocal() as s:
        await s.execute(
            update(SyncSimat)
            .where(SyncSimat.id == base.id)
            .values(payload={**base.payload, "hash": "viejo"})
        )
        await s.commit()
    async with SessionLocal() as s:
        assert await rebase(s) >= 1
    async with SessionLocal() as s:
        assert await rebase(s) == 0  # idempotent
    filas = await _filas(caso.id)
    assert [f.estado for f in filas] == [EstadoSync.base, EstadoSync.base]
    assert (await _correr(institucion, monkeypatch))["sin_cambios"] >= 1
    assert len(await _filas(caso.id)) == 2


async def test_rebase_skips_pending_and_non_simat_cases(institucion, monkeypatch):
    from app.services.sync_simat import rebase

    migrado, _, _ = await _caso(institucion)
    await _set(migrado.id, origen=Origen.simat, calidad=Calidad.validado, simat_id=710000)
    manual, _, _ = await _caso(institucion)
    await _correr(institucion, monkeypatch)  # migrado -> base, manual -> pendiente
    await _set(migrado.id, titulo="Editado")
    await _correr(institucion, monkeypatch)  # migrado -> pendiente (actualizar)
    async with SessionLocal() as s:
        await rebase(s)
    assert [f.estado for f in await _filas(migrado.id)] == [EstadoSync.base, EstadoSync.pendiente]
    assert len(await _filas(manual.id)) == 1
    await _set(migrado.id, titulo="Editado otra vez")
    assert (await _correr(institucion, monkeypatch))["actualizados"] >= 1


async def test_old_shape_base_is_rebased_not_queued(institucion, monkeypatch):
    caso, _, _ = await _caso(institucion)
    await _set(caso.id, origen=Origen.simat, calidad=Calidad.validado, simat_id=720000)
    await _correr(institucion, monkeypatch)
    (base,) = await _filas(caso.id)
    async with SessionLocal() as s:  # a baseline taken before the snapshot had actors
        viejo = {k: v for k, v in base.payload.items() if k != "actores"}
        await s.execute(update(SyncSimat).where(SyncSimat.id == base.id).values(payload=viejo))
        await s.commit()
    assert (await _correr(institucion, monkeypatch))["base"] >= 1
    filas = await _filas(caso.id)
    assert [f.estado for f in filas] == [EstadoSync.base, EstadoSync.base]
    assert "actores" in filas[1].payload


async def test_codice_route_advances_do_not_travel(institucion, monkeypatch):
    caso, _, _ = await _caso(institucion)
    async with SessionLocal() as s:
        s.add(
            Seguimiento(
                caso_id=caso.id, situacion="Despacho derivó la hoja de ruta a SENASAG: x",
                fuente_tipo="codice", origen=Origen.codice, codice_fuente="codice2",
                codice_nur="N1", codice_paso_id=1,
            )
        )  # fmt: skip
        await s.commit()
    await _correr(institucion, monkeypatch)
    (fila,) = await _filas(caso.id)
    assert fila.payload["seguimientos"] == []


async def test_switched_off_queues_nothing(institucion, monkeypatch):
    """B5-20: with sending off the queue does not fill up for the day it is switched on."""
    caso, _, _ = await _caso(institucion)
    monkeypatch.setattr(settings, "admin_institucion", institucion.nombre)
    monkeypatch.setattr(settings, "simat_envio_activo", False)
    async with SessionLocal() as s:
        assert await encolar(s) == {"apagado": 1}
    assert await _filas(caso.id) == []


async def test_switched_on_without_a_cut_off_queues_nothing(institucion, monkeypatch):
    """B5-20: sending cannot start without the date that leaves the demo data out."""
    caso, _, _ = await _caso(institucion)
    assert await _correr(institucion, monkeypatch, desde=None) == {"sin_corte": 1}
    assert await _filas(caso.id) == []


async def test_a_case_from_before_the_cut_off_is_never_queued(institucion, monkeypatch):
    caso, _, _ = await _caso(institucion)
    manana = dates.hoy_la_paz() + timedelta(days=1)
    cuenta = await _correr(institucion, monkeypatch, desde=manana)
    assert cuenta["nuevos"] == 0 and await _filas(caso.id) == []
    assert (await _correr(institucion, monkeypatch, desde=dates.hoy_la_paz()))["nuevos"] == 1


async def _aplicado_por_sistema(objeto_tipo, objeto_id, hace=timedelta(0)):
    """A proposal the system approved by itself that wrote one record, as `aprobar_sistema`
    leaves it in `auditoria`."""
    async with SessionLocal() as s:
        p = Propuesta(agente="evaluador", objeto_tipo="evaluacion_respuesta", contenido={},
                      estado=EstadoPropuesta.aprobada, aprobada_por_sistema=True)  # fmt: skip
        fecha = dates.ahora() - hace
        escrito = Auditoria(accion="actualizar", objeto_tipo=objeto_tipo,
                            objeto_id=str(objeto_id), fecha=fecha)  # fmt: skip
        s.add_all([p, escrito])
        await s.flush()
        s.add(Auditoria(accion=MARCA, objeto_tipo="propuesta", objeto_id=str(p.id),
                        despues={"auditoria": [str(escrito.id)]}, fecha=fecha))  # fmt: skip
        await s.commit()
        return p.id


async def test_what_the_system_applied_waits_for_its_sample_window(institucion, monkeypatch):
    """B5-19 (rule 6): only what is validated travels. A record the system wrote waits until a
    person reviews it or its sample window closes without a correction."""
    caso, demanda, _ = await _caso(institucion)
    await _aplicado_por_sistema("demanda", demanda.id)
    cuenta = await _correr(institucion, monkeypatch)
    assert cuenta["en_espera"] == 1 and await _filas(caso.id) == []

    otro, demanda2, _ = await _caso(institucion)  # the window closed days ago: it travels
    await _aplicado_por_sistema("demanda", demanda2.id, hace=timedelta(days=10))
    await _correr(institucion, monkeypatch)
    assert len(await _filas(otro.id)) == 1 and await _filas(caso.id) == []


async def test_a_sample_judged_right_by_a_person_ends_the_wait(institucion, monkeypatch, make_user):
    caso, demanda, _ = await _caso(institucion)
    pid = await _aplicado_por_sistema("demanda", demanda.id)
    analista = await make_user(Rol.analista)
    async with SessionLocal() as s:
        s.add(MuestraRevision(propuesta_id=pid, revisada=True, acierto=True,
                              revisor_id=analista.id, revisada_at=dates.ahora()))  # fmt: skip
        await s.commit()
    assert (await _correr(institucion, monkeypatch))["en_espera"] == 0
    assert len(await _filas(caso.id)) == 1


async def test_an_unvalidated_change_does_not_touch_the_pending_snapshot(institucion, monkeypatch):
    """The row already waiting keeps the validated picture; the new one waits its turn."""
    caso, demanda, _ = await _caso(institucion)
    await _correr(institucion, monkeypatch)
    (antes,) = await _filas(caso.id)
    await _set(caso.id, titulo="Cambiado por el sistema")
    await _aplicado_por_sistema("caso", caso.id)
    assert (await _correr(institucion, monkeypatch))["en_espera"] == 1
    (despues,) = await _filas(caso.id)
    assert despues.payload["hash"] == antes.payload["hash"]


async def _demandante(caso_id) -> tuple[uuid.UUID, uuid.UUID]:
    """A validated organization as the case's demandante; returns (organization id, link id)."""
    async with SessionLocal() as s:
        org = Organizacion(id=uuid.uuid4(), nombre_normalizado=f"CENTRAL {uuid.uuid4().hex[:8]}",
                           origen=Origen.simat, calidad=Calidad.validado)  # fmt: skip
        s.add(org)
        await s.flush()
        actor = CasoActor(caso_id=caso_id, organizacion_id=org.id, rol=RolActor.demandante)
        s.add(actor)
        await s.commit()
        return org.id, actor.id


async def test_an_actor_the_system_renamed_or_linked_waits_too(institucion, monkeypatch):
    """Review round, item 1: the snapshot names the demandantes, so an `organizacion` proposal
    the system applied (it renames the organization or links it to the case) is not validated
    data either until its sample window closes."""
    caso, _, _ = await _caso(institucion)
    org_id, _ = await _demandante(caso.id)
    await _correr(institucion, monkeypatch)
    (antes,) = await _filas(caso.id)
    async with SessionLocal() as s:
        (await s.get(Organizacion, org_id)).nombre_normalizado = "NOMBRE QUE PUSO EL SISTEMA"
        await s.commit()
    await _aplicado_por_sistema("organizacion", org_id)
    assert (await _correr(institucion, monkeypatch))["en_espera"] == 1
    (despues,) = await _filas(caso.id)
    assert despues.payload["hash"] == antes.payload["hash"]

    otro, _, _ = await _caso(institucion)  # here the system only added the link
    await _correr(institucion, monkeypatch)
    _, actor_id = await _demandante(otro.id)
    await _aplicado_por_sistema("caso_actor", actor_id)
    await _correr(institucion, monkeypatch)
    (fila,) = await _filas(otro.id)
    assert fila.payload["actores"]["demandantes"] == []
