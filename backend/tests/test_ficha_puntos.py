import uuid

from app.core.db import SessionLocal
from app.models import Demanda
from app.models.base import Rol
from tests.conftest import login
from tests.test_escalamiento import _escenario


async def test_point_of_another_ministry_says_whose_it_is(client, institucion, make_user):
    caso, d, *_ = await _escenario(institucion, competente=False)
    async with SessionLocal() as s:
        x = await s.get(Demanda, d.id)
        x.fuera_de_competencia, x.ministerio_competente = True, "presidencia"
        await s.commit()
    u = await make_user(Rol.analista)
    await login(client, u.email)
    (punto,) = (await client.get(f"/api/casos/{caso.id}")).json()["demandas"]
    assert punto["fuera_de_competencia"] is True
    assert punto["corresponde_a"] == "Ministerio de la Presidencia"


async def test_own_point_has_no_other_ministry(client, institucion, make_user):
    caso, *_ = await _escenario(institucion)
    u = await make_user(Rol.analista)
    await login(client, u.email)
    (punto,) = (await client.get(f"/api/casos/{caso.id}")).json()["demandas"]
    assert punto["fuera_de_competencia"] is False and punto["corresponde_a"] is None


async def test_point_lists_evaluator_followups_in_date_order(client, institucion, make_user):
    from datetime import date

    from app.models import Propuesta, Seguimiento
    from app.models.base import Origen
    from app.models.propuesta import EstadoPropuesta

    caso, d, *_ = await _escenario(institucion)
    otro = uuid.uuid4()
    async with SessionLocal() as s:

        async def avance(fecha, estado_punto, estado=EstadoPropuesta.pendiente, did=d.id):
            seg = Seguimiento(
                caso_id=caso.id, fecha=fecha, situacion=f"Avance {fecha}", origen=Origen.manual
            )
            s.add(seg)
            await s.flush()
            punto = {
                "demanda_id": str(did), "pedido": "x", "respondido": "Se hizo parte",
                "estado": estado_punto,
                "promesa": {"texto": "Terminar", "fecha": "2026-12-01", "cita": "c"},
            }  # fmt: skip
            s.add(Propuesta(
                agente="evaluador", objeto_tipo="evaluacion_seguimiento", objeto_id=seg.id,
                contenido={"puntos": [punto, {**punto, "demanda_id": str(otro)}]}, estado=estado,
            ))  # fmt: skip

        await avance(date(2026, 11, 3), "parcial")
        await avance(date(2026, 11, 1), "atendido", EstadoPropuesta.aprobada)
        await avance(date(2026, 11, 2), "no_trata")
        await avance(date(2026, 11, 4), "parcial", EstadoPropuesta.rechazada)
        await s.commit()
    u = await make_user(Rol.analista)
    await login(client, u.email)
    (punto,) = (await client.get(f"/api/casos/{caso.id}")).json()["demandas"]
    assert [(a["fecha"], a["estado"]) for a in punto["avances"]] == [
        ("2026-11-01", "atendido"),
        ("2026-11-03", "parcial"),
    ]
    assert punto["avances"][1]["promesa"]["fecha"] == "2026-12-01"
    assert punto["avances"][1]["respondido"] == "Se hizo parte"


async def test_point_marks_unvalidated_and_shows_the_analysts_correction(
    client, institucion, make_user
):
    from datetime import date

    from app.models import Propuesta, Seguimiento
    from app.models.base import Origen
    from app.models.propuesta import EstadoPropuesta

    caso, d, *_ = await _escenario(institucion)
    async with SessionLocal() as s:

        async def avance(fecha, estado, correccion=None):
            seg = Seguimiento(caso_id=caso.id, fecha=fecha, situacion="x", origen=Origen.manual)
            s.add(seg)
            await s.flush()
            punto = {"demanda_id": str(d.id), "pedido": "x", "estado": "atendido"}
            p = Propuesta(
                agente="evaluador", objeto_tipo="evaluacion_seguimiento", objeto_id=seg.id,
                contenido={"puntos": [punto]}, estado=estado, correccion=correccion,
            )  # fmt: skip
            s.add(p)
            await s.flush()
            ids.append((str(p.id), str(seg.id)))

        ids: list = []

        await avance(date(2026, 11, 1), EstadoPropuesta.pendiente)
        await avance(date(2026, 11, 2), EstadoPropuesta.aprobada)
        await avance(
            date(2026, 11, 3), EstadoPropuesta.corregida,
            {"puntos": [{"demanda_id": str(d.id), "resultado": "no_satisface"}]},
        )  # fmt: skip
        await s.commit()
    u = await make_user(Rol.analista)
    await login(client, u.email)
    (punto,) = (await client.get(f"/api/casos/{caso.id}")).json()["demandas"]
    assert [(a["estado"], a["sin_validar"]) for a in punto["avances"]] == [
        ("atendido", True),
        ("atendido", False),
        ("no_atendido", False),  # the analyst's reading wins over the AI's
    ]
    # The ficha validates an avance by correcting its proposal, so it needs both ids.
    assert [(a["propuesta_id"], a["seguimiento_id"]) for a in punto["avances"]] == ids
    # One document answering several points is converted in Validación, not from one row.
    assert [a["puntos_que_trata"] for a in punto["avances"]] == [1, 1, 1]


async def test_followups_and_replies_say_which_prisma_project_they_talk_about(
    client, institucion, make_user
):
    from datetime import date

    from app.models import Propuesta, Seguimiento
    from app.models.base import Origen
    from app.models.propuesta import EstadoPropuesta
    from tests.test_evaluador import _lectura, _respuesta
    from tests.test_panorama import _proyecto

    caso, d, *_ = await _escenario(institucion)
    riego = await _proyecto(nombre="RIEGO CHUÑAVI")
    presa = await _proyecto(nombre="PRESA PATAMANTA")
    ausente = await _proyecto(nombre="YA NO", flags_calidad={"ausente_en_prisma": True})
    await _lectura(caso.id, str(riego.id), "ampliable")
    r = await _respuesta(caso, d.id)
    async with SessionLocal() as s:
        for dia, proyecto in ((1, riego.id), (2, uuid.uuid4()), (3, None), (4, ausente.id)):
            seg = Seguimiento(
                caso_id=caso.id, fecha=date(2026, 11, dia), situacion="x", origen=Origen.manual
            )
            s.add(seg)
            await s.flush()
            punto = {"demanda_id": str(d.id), "estado": "parcial",
                     "proyecto": str(proyecto) if proyecto else None}  # fmt: skip
            s.add(Propuesta(
                agente="evaluador", objeto_tipo="evaluacion_seguimiento", objeto_id=seg.id,
                contenido={"puntos": [punto]}, estado=EstadoPropuesta.pendiente,
            ))  # fmt: skip
        s.add(Propuesta(
            agente="evaluador", objeto_tipo="evaluacion_respuesta", objeto_id=r.id,
            contenido={"puntos": [{"pedido": "x", "estado": "parcial", "proyecto": None},
                                  {"pedido": "y", "estado": "parcial",
                                   "proyecto": str(presa.id)}]},
            estado=EstadoPropuesta.aprobada,
        ))  # fmt: skip
        await s.commit()
    u = await make_user(Rol.analista)
    await login(client, u.email)
    (punto,) = (await client.get(f"/api/casos/{caso.id}")).json()["demandas"]
    assert [a["proyecto"] for a in punto["avances"]] == [
        {"id": str(riego.id), "nombre": "RIEGO CHUÑAVI", "papel": "ampliable"},
        None,  # no longer in `proyecto`
        None,
        None,  # absent from PRISMA
    ]
    (resp,) = punto["respuestas"]
    assert resp["proyecto"] == {"id": str(presa.id), "nombre": "PRESA PATAMANTA", "papel": None}


async def test_a_commitment_lists_its_followups_like_a_demand(client, institucion, make_user):
    # The ficha shows commitments in the same format as demands (Álvaro, 05/11/2026).
    from datetime import date

    from app.models import Acuerdo, Compromiso, Propuesta, Seguimiento
    from app.models.base import Origen
    from app.models.propuesta import EstadoPropuesta

    caso, *_ = await _escenario(institucion)
    async with SessionLocal() as s:
        a = Acuerdo(caso_id=caso.id, origen=Origen.manual)
        s.add(a)
        await s.flush()
        k = Compromiso(acuerdo_id=a.id, texto="Piletas", origen=Origen.manual)
        s.add(k)
        seg = Seguimiento(
            caso_id=caso.id, fecha=date(2026, 11, 2), situacion="x", origen=Origen.manual
        )
        s.add(seg)
        await s.flush()
        punto = {"compromiso_id": str(k.id), "estado": "atendido", "respondido": "Instaladas"}
        s.add(
            Propuesta(
                agente="evaluador", objeto_tipo="evaluacion_seguimiento", objeto_id=seg.id,
                contenido={"puntos": [punto]},
                estado=EstadoPropuesta.corregida,
                correccion={"puntos": [{"compromiso_id": str(k.id), "resultado": "parcial"}]},
            )
        )  # fmt: skip
        await s.commit()
    await login(client, (await make_user(Rol.analista)).email)
    (acuerdo,) = (await client.get(f"/api/casos/{caso.id}")).json()["acuerdos"]
    (av,) = acuerdo["compromisos"][0]["avances"]
    assert (av["fecha"], av["estado"], av["respondido"]) == ("2026-11-02", "parcial", "Instaladas")


async def test_each_point_says_who_is_in_charge(client, institucion, make_user):
    # Álvaro 05/11/2026: the ficha names the person who gets the first aviso, as Validación does.
    from app.models import Cargo

    # Álvaro 05/11/2026: the chain up to the viceministerio, each with titular, cell and extension.
    caso, d, dire, vice, _ = await _escenario(institucion)
    async with SessionLocal() as s:
        x = await s.get(Cargo, dire.id)
        x.titular_nombre, x.celular, x.interno = "Ing. Ana Quispe", "71234567", "123"
        (await s.get(Cargo, vice.id)).titular_nombre = "Lic. Juan Mamani"
        await s.commit()
    await login(client, (await make_user(Rol.analista)).email)
    (punto,) = (await client.get(f"/api/casos/{caso.id}")).json()["demandas"]
    assert punto["encargados"] == [
        {"nombre": "Ing. Ana Quispe", "cargo": "Dir", "celular": "71234567", "interno": "123"},
        {"nombre": "Lic. Juan Mamani", "cargo": "Vice", "celular": None, "interno": None},
    ]  # the ministro above the vice is not listed
    await login(client, (await make_user(Rol.autoridad)).email)
    (punto,) = (await client.get(f"/api/casos/{caso.id}")).json()["demandas"]
    assert punto["encargados"][0] == {"nombre": "Ing. Ana Quispe", "cargo": "Dir"}  # no contacts


async def test_a_point_of_another_ministry_has_no_one_in_charge(client, institucion, make_user):
    caso, d, *_ = await _escenario(institucion, competente=False)
    async with SessionLocal() as s:
        (await s.get(Demanda, d.id)).fuera_de_competencia = True
        await s.commit()
    await login(client, (await make_user(Rol.analista)).email)
    (punto,) = (await client.get(f"/api/casos/{caso.id}")).json()["demandas"]
    assert punto["encargados"] == []


async def test_ficha_lists_what_the_system_applied_for_reviewers_only(
    client, institucion, make_user
):
    from app.models import Propuesta
    from app.models.propuesta import EstadoPropuesta
    from tests.test_aprobacion_automatica import _caso, _riesgo

    async with SessionLocal() as s:
        caso = await _caso(s, institucion)
        riesgo = await _riesgo(
            s, caso, estado=EstadoPropuesta.aprobada, aprobada_por_sistema=True,
            justificacion="Sube por la medida de presión.",
        )  # fmt: skip
        propia = await _riesgo(s, caso, estado=EstadoPropuesta.aprobada)  # a person decided
        historica = await _riesgo(
            s, caso, estado=EstadoPropuesta.aprobada, aprobada_por_sistema=True, historica=True
        )
        # B1-21: its undo always answers 409 (corrected from the ficha), so no Revertir row.
        evaluacion = Propuesta(
            agente="evaluador", objeto_tipo="evaluacion_respuesta", objeto_id=uuid.uuid4(),
            contenido={"caso_id": str(caso.id)}, estado=EstadoPropuesta.aprobada,
            aprobada_por_sistema=True,
        )  # fmt: skip
        s.add(evaluacion)
        await s.commit()
    await login(client, (await make_user(Rol.analista)).email)
    lista = (await client.get(f"/api/casos/{caso.id}")).json()["aplicadas_por_sistema"]
    por_id = {x["id"]: x for x in lista}
    assert set(por_id) == {str(riesgo.id)}
    assert str(evaluacion.id) not in por_id
    assert str(propia.id) not in por_id and str(historica.id) not in por_id
    assert por_id[str(riesgo.id)]["nombre"] == "Riesgo"
    assert set(por_id[str(riesgo.id)]) == {
        "id",
        "agente",
        "objeto_tipo",
        "nombre",
        "justificacion",
        "revisado_at",
    }
    await login(client, (await make_user(Rol.autoridad)).email)
    r = await client.get(f"/api/casos/{caso.id}")
    assert r.status_code == 200 and r.json()["aplicadas_por_sistema"] == []


async def test_what_a_person_validated_is_not_listed_as_applied_by_the_system(
    client, institucion, make_user
):
    """B2-10/B2-16: the ficha says «Validado por X» for it, so Propuestas must not say
    «Aplicado por el sistema» too."""
    from app.models.propuesta import EstadoPropuesta
    from app.services.aprobacion_automatica import confirmar_aplicado
    from tests.test_aprobacion_automatica import _caso, _riesgo

    analista = await make_user(Rol.analista)
    async with SessionLocal() as s:
        caso = await _caso(s, institucion)
        sistema = {"estado": EstadoPropuesta.aprobada, "aprobada_por_sistema": True}
        sin_validar = await _riesgo(s, caso, **sistema)
        validada = await _riesgo(s, caso, **sistema)
        await s.commit()
        await confirmar_aplicado(s, validada, analista)
        await s.commit()
    await login(client, analista.email)
    lista = (await client.get(f"/api/casos/{caso.id}")).json()["aplicadas_por_sistema"]
    assert [x["id"] for x in lista] == [str(sin_validar.id)]
