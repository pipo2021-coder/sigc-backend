import pytest
from pydantic import ValidationError
from sqlalchemy import select, update

from app.agents import llm
from app.agents.recomendador import agent
from app.agents.recomendador.schema import Textos
from app.core.db import SessionLocal
from app.models import (
    CasoActor,
    Contacto,
    Demanda,
    Organizacion,
    Persona,
    RecomendacionCaso,
)
from app.models.base import Origen
from app.models.caso import RolActor, TipoOrigen
from app.models.demanda import EstadoDemanda
from tests.test_carga_codice import duena  # noqa: F401
from tests.test_tablero import _nuevo_caso


@pytest.fixture
def llm_falso(monkeypatch):
    llamadas = []

    def usar(fn):
        async def fake(sistema, usuario, esquema, *, contexto=None, **_):
            llamadas.append(usuario)
            try:
                return llm.Resultado(esquema.model_validate(fn()), 1, 10)
            except ValidationError:
                return llm.Resultado(None, 2, 10, "no validó")

        monkeypatch.setattr(llm, "completar_json", fake)
        return llamadas

    return usar


def _salida(recomendaciones=None, que_viene=None, **extra):
    return {
        "textos": {
            "titulo": "Llallagua: cortan la carretera a Oruro",
            "que_piden": "Asfaltado del tramo",
            "que_hacemos": "La Dirección de Riego prepara la respuesta",
            "boton": "Pedir respuesta",
        },
        "que_viene": que_viene,
        "recomendaciones": recomendaciones or [],
        **extra,
    }


def _rec(casos=(), datos=("El punto 1 vence hoy",)):
    return {
        "accion": "Convocar a la federación",
        "por_que": "El plazo vence hoy",
        "sustento": {"casos": list(casos), "datos": list(datos)},
        "plazo_sugerido": "hoy",
    }


async def _caso(institucion):
    async with SessionLocal() as s:
        caso = _nuevo_caso(institucion.id, TipoOrigen.pliego, "en_atencion")
        s.add(caso)
        await s.flush()
        d = Demanda(caso_id=caso.id, numero=1, texto="Asfaltado del tramo", origen=Origen.manual)
        s.add(d)
        await s.commit()
        return caso.id, d.id


async def _generar(caso_id, forzar=False):
    async with SessionLocal() as s:
        fila = await agent.generar(s, caso_id, forzar)
        return fila.contenido if fila else None


async def _fila(caso_id):
    async with SessionLocal() as s:
        return await s.get(RecomendacionCaso, caso_id)


async def test_generates_and_caches_by_fingerprint(duena, llm_falso):  # noqa: F811
    caso_id, demanda_id = await _caso(duena)
    llamadas = llm_falso(lambda: _salida([_rec()]))
    primera = await _generar(caso_id)
    assert "boton" not in primera["textos"]  # v4 (B4-27): a v3-style button is dropped
    assert len(primera["recomendaciones"]) == 1
    await _generar(caso_id)
    assert len(llamadas) == 1
    fila = await _fila(caso_id)
    assert fila.version_prompt == agent.PROMPT_VERSION

    async with SessionLocal() as s:
        await s.execute(
            update(Demanda).where(Demanda.id == demanda_id).values(estado=EstadoDemanda.en_atencion)
        )
        await s.commit()
    await _generar(caso_id)
    assert len(llamadas) == 2
    assert (await _fila(caso_id)).huella != fila.huella
    await _generar(caso_id, forzar=True)
    assert len(llamadas) == 3


async def test_analyst_corrections_regenerate(duena, llm_falso, monkeypatch):  # noqa: F811
    """B4-03: whatever the prompt shows is in the fingerprint (title, texts, holder...)."""
    from app.models import Caso  # noqa: PLC0415

    caso_id, demanda_id = await _caso(duena)
    llamadas = llm_falso(lambda: _salida())
    await _generar(caso_id)
    for cambio in (
        update(Caso).where(Caso.id == caso_id).values(titulo="Título corregido"),
        update(Caso).where(Caso.id == caso_id).values(descripcion="Resumen corregido"),
        update(Demanda).where(Demanda.id == demanda_id).values(texto="Texto corregido"),
    ):
        async with SessionLocal() as s:
            await s.execute(cambio)
            await s.commit()
        await _generar(caso_id)
    assert len(llamadas) == 4
    assert "Título corregido" in llamadas[-1] and "Texto corregido" in llamadas[-1]

    class _Cargo:
        nombre = "Dirección Nueva"

    async def otro_encargado(session, obj, inst, memo):
        return [_Cargo()]

    monkeypatch.setattr(agent.escalera, "encargados", otro_encargado)  # the point was reassigned
    await _generar(caso_id)
    assert len(llamadas) == 5 and "Dirección Nueva" in llamadas[-1]
    await _generar(caso_id)
    assert len(llamadas) == 5  # nothing changed: the row is reused


async def test_recommendation_citing_unknown_case_is_dropped(duena, llm_falso):  # noqa: F811
    caso_id, _ = await _caso(duena)
    desconocido = {"casos": ["SIGC-2026-99999"], "datos": []}
    llm_falso(
        lambda: _salida(
            [_rec(casos=["SIGC-2026-99999"], datos=[]), _rec()],
            que_viene={"texto": "Bloqueo", "probabilidad": "probable", "sustento": desconocido},
        )
    )
    contenido = await _generar(caso_id)
    assert len(contenido["recomendaciones"]) == 1
    assert contenido["recomendaciones"][0]["sustento"]["casos"] == []
    assert contenido["que_viene"] is None


async def test_output_without_support_is_rejected(duena, llm_falso):  # noqa: F811
    caso_id, _ = await _caso(duena)
    llm_falso(lambda: _salida([_rec(casos=[], datos=[])]))
    assert await _generar(caso_id) is None
    assert await _fila(caso_id) is None


def test_title_never_contains_case_code():
    base = {"que_piden": "x", "que_hacemos": "y", "boton": "Ver caso"}
    with pytest.raises(ValidationError):
        Textos(titulo="SIGC-2026-00012: cortan la carretera", **base)
    with pytest.raises(ValidationError):
        Textos(titulo="Caso sigc-2026-00012 en Llallagua", **base)
    assert Textos(titulo="Llallagua: cortan la carretera a Oruro", **base)


async def test_person_named_only_if_registered_actor(duena, llm_falso):  # noqa: F811
    caso_id, _ = await _caso(duena)
    async with SessionLocal() as s:
        org = Organizacion(
            nombre_normalizado="Federación de Regantes Recomendador", origen=Origen.manual
        )
        persona = Persona(
            nombre="Juan Actor Registrado",
            nombre_normalizado="juan actor registrado",
            cargo="ejecutivo",
            origen=Origen.manual,
        )
        s.add_all([org, persona])
        await s.flush()
        s.add_all([
            CasoActor(caso_id=caso_id, organizacion_id=org.id, rol=RolActor.demandante),
            CasoActor(caso_id=caso_id, persona_id=persona.id, rol=RolActor.demandante),
            Contacto(
                caso_id=caso_id,
                organizacion_id=org.id,
                nombre="María Contacto Secreta",
                cargo="secretaria",
                telefonos=["70000000"],
                origen=Origen.manual,
            ),
        ])  # fmt: skip
        await s.commit()
    llamadas = llm_falso(lambda: _salida())
    await _generar(caso_id)
    usuario = llamadas[0]
    assert "Actores" in usuario
    assert "Federación de Regantes Recomendador" in usuario
    assert "Juan Actor Registrado" in usuario
    assert "María Contacto Secreta" not in usuario and "70000000" not in usuario
    assert "Actores" in agent.PROMPT and "sin revisión" in agent.PROMPT


async def test_urgent_sweep_runs_each_listed_case_once(duena, llm_falso, make_user, monkeypatch):  # noqa: F811
    from app.services import urgencias  # noqa: PLC0415

    await make_user()
    caso_id, _ = await _caso(duena)
    vistos = []

    async def armar(session, user, ahora):
        vistos.append(user.institucion_id)
        caso = {"id": str(caso_id)} if user.institucion_id == duena.id else None
        return {"items": [{"caso": caso}, {"caso": caso}, {"caso": None}]}

    monkeypatch.setattr(urgencias, "armar", armar)
    llamadas = llm_falso(lambda: _salida())
    async with SessionLocal() as s:
        await agent.urgentes(s)
        await agent.urgentes(s)
    assert duena.id in vistos
    assert len(llamadas) == 1  # second sweep: fingerprint current, reused
    assert (await _fila(caso_id)) is not None


async def test_lessons_arriving_later_regenerate(duena, llm_falso, monkeypatch):  # noqa: F811
    caso_id, _ = await _caso(duena)
    respuesta = {"casos": [], "lecciones": None}

    async def parecidos(session, caso, usuario):
        return respuesta

    monkeypatch.setattr(agent, "parecidos_con_lecciones", parecidos)
    llamadas = llm_falso(lambda: _salida([_rec(casos=["SIGC-2026-00007"], datos=[])]))
    assert (await _generar(caso_id))["recomendaciones"] == []  # not given yet: dropped
    await _generar(caso_id)
    assert len(llamadas) == 1
    respuesta = {
        "casos": [
            {"codigo": "SIGC-2026-00007", "anio": 2025, "titulo": "Otro", "desenlace": "resuelto",
             "resumen": "Acuerdo firmado"},
        ],
        "lecciones": {"funciono": [{"texto": "Mesa temprana", "casos": ["SIGC-2026-00007"]}],
                      "no_funciono": []},
    }  # fmt: skip
    contenido = await _generar(caso_id)
    assert len(llamadas) == 2
    assert "Mesa temprana" in llamadas[1]
    assert len(contenido["recomendaciones"]) == 1


async def test_unknown_code_inside_data_is_dropped(duena, llm_falso):  # noqa: F811
    caso_id, _ = await _caso(duena)
    llm_falso(lambda: _salida([_rec(datos=["Como en SIGC-2026-99999"]), _rec()]))
    assert len((await _generar(caso_id))["recomendaciones"]) == 1


def test_support_lists_are_capped():
    from app.agents.recomendador.schema import Sustento  # noqa: PLC0415

    with pytest.raises(ValidationError):
        Sustento(datos=["x"] * 6)
    with pytest.raises(ValidationError):
        Sustento(datos=["x" * 201])


def test_tasks_are_a_no_op_while_off(monkeypatch):
    import uuid  # noqa: PLC0415

    from app.agents.recomendador import tasks  # noqa: PLC0415
    from app.core.config import settings  # noqa: PLC0415

    corridas = []
    monkeypatch.setattr(tasks, "_run", lambda caso_id: caso_id)
    # no real asyncio.run: closing its loop would break the async tests after this one
    monkeypatch.setattr(tasks.asyncio, "run", corridas.append)
    monkeypatch.setattr(settings, "recomendador_activo", False)
    tasks.urgentes()
    tasks.caso(str(uuid.uuid4()))
    assert corridas == []
    monkeypatch.setattr(settings, "recomendador_activo", True)
    tasks.urgentes()
    assert corridas == [None]


def test_contact_data_detector_keeps_dates_and_case_codes():
    for limpio in ("Vence el 08/11/2026", "Desde 2026-11-08", "Como en SIGC-2026-00031",
                   "Como en SIGC-2025-T00012", "Unas 300 personas"):  # fmt: skip
        assert agent.omitir_datos(limpio) == limpio
    for sucio in ("Llamar al 71234567", "Fono +591 2-2123456", "CI 4567890 LP",
                  "CI 1234567-1B", "Escribir a juan@example.test"):  # fmt: skip
        assert "[dato omitido]" in agent.omitir_datos(sucio), sucio


async def test_contacts_in_output_are_dropped_or_stripped(duena, llm_falso):  # noqa: F811
    caso_id, _ = await _caso(duena)

    def salida():
        s = _salida(
            [_rec(datos=["El dirigente atiende al 71234567"]), _rec()],
            que_viene={"texto": "Bloqueo; avisan a juan@example.test", "probabilidad": "posible",
                       "sustento": {"casos": [], "datos": ["x"]}},
        )  # fmt: skip
        s["textos"]["titulo"] = "Llallagua: escribir a juan@example.test"
        return s

    llm_falso(salida)
    contenido = await _generar(caso_id)
    assert len(contenido["recomendaciones"]) == 1
    assert contenido["recomendaciones"][0]["sustento"]["datos"] == ["El punto 1 vence hoy"]
    assert contenido["que_viene"] is None
    assert contenido["textos"]["titulo"] == "Llallagua: escribir a [dato omitido]"
    assert "correo" in agent.PROMPT


async def test_sweep_reads_the_app_clock(duena, make_user, monkeypatch):  # noqa: F811
    from datetime import UTC, datetime  # noqa: PLC0415

    from app.core import dates  # noqa: PLC0415
    from app.services import urgencias  # noqa: PLC0415

    await make_user()
    fijo = datetime(2026, 9, 18, 12, tzinfo=UTC)
    monkeypatch.setattr(dates, "ahora", lambda: fijo)
    vistos = []

    async def armar(session, user, ahora):
        vistos.append(ahora)
        return {"items": []}

    monkeypatch.setattr(urgencias, "armar", armar)
    async with SessionLocal() as s:
        await agent.urgentes(s)
    assert vistos and set(vistos) == {fijo}


async def test_salida_ignora_decision(duena, llm_falso):  # noqa: F811
    caso_id, _ = await _caso(duena)
    viejo = {"texto": "Autorizar", "opciones": ["Sí"], "sustento": {"casos": [], "datos": ["x"]}}
    llm_falso(lambda: _salida([_rec()], decision=viejo))
    contenido = await _generar(caso_id)
    assert "decision" not in contenido and len(contenido["recomendaciones"]) == 1
    assert "decision" not in agent.Salida.model_fields


def test_aplicar_no_toca_confirmada():
    from app.core.dates import ahora

    fila = RecomendacionCaso(caso_id=1, contenido={"decision": {"texto": "X"}})
    marca = ahora()
    fila.decision_confirmada_at, fila.decision_confirmada_por = marca, 7
    agent._aplicar(fila, "h2", {"textos": {}})
    assert fila.decision_confirmada_at == marca and fila.decision_confirmada_por == 7
    assert "decision" not in fila.contenido


def test_regenerar_borra_valoraciones():
    fila = RecomendacionCaso(caso_id=1, valoraciones=[{"usuario_id": 1, "util": True}])
    agent._aplicar(fila, "h2", {"textos": {}})
    assert fila.valoraciones == []


def test_unformatted_amounts_are_kept_but_ci_numbers_are_not():
    for monto in ("Pagar Bs 1500000 a la federación", "Deuda de Bs. 250000", "Pide $us 250000",
                  "Fondo de USD 1200000", "Exige 1500000 bolivianos", "Unos 250000 dólares",
                  "Unos 250000 dolares"):  # fmt: skip
        assert agent.omitir_datos(monto) == monto, monto
    for ci in ("CI 4567890", "CI 45678901", "CI 4567890 LP", "CI 4567890LP", "CI 1234567-1K",
               "Bs 1500000 y CI 4567890 LP"):  # fmt: skip
        assert "4567890" not in agent.omitir_datos(ci), ci
        assert "1234567" not in agent.omitir_datos(ci), ci
    # 8567890 is not phone-shaped, so only _CI sees it (4567890 is already a landline for llm)
    assert agent.omitir_datos("Bs 1500000 y CI 8567890 LP") == "Bs 1500000 y CI [dato omitido]"


async def test_follow_ups_reach_the_prompt(duena, llm_falso):  # noqa: F811
    """B4-23: «qué hacemos» is grounded on what the case registered, not inferred."""
    from datetime import date  # noqa: PLC0415

    from app.models import Seguimiento  # noqa: PLC0415

    caso_id, _ = await _caso(duena)
    llamadas = llm_falso(lambda: _salida())
    await _generar(caso_id)
    assert "SEGUIMIENTOS RECIENTES\n(ninguno)" in llamadas[0]
    async with SessionLocal() as s:
        s.add(Seguimiento(caso_id=caso_id, fecha=date(2026, 11, 10), tipo_dialogo="reunion",
                          situacion="Reunión con la federación en el viceministerio",
                          origen=Origen.manual))  # fmt: skip
        await s.commit()
    await _generar(caso_id)
    assert len(llamadas) == 2
    assert "- 10/11/2026 [reunion] Reunión con la federación en el viceministerio" in llamadas[1]


def test_prompt_v4_tells_the_truth_and_drops_the_button():
    """B4-23/B4-27: the text goes to the authority unreviewed; no button for the model."""
    assert agent.PROMPT_VERSION >= "prompt_v4"  # v5 keeps all of it
    assert "decide y corrige" not in agent.PROMPT and "boton" not in agent.PROMPT
    assert "sin revisión" in agent.PROMPT and "SEGUIMIENTOS RECIENTES" in agent.PROMPT
    assert (agent.Path(agent.__file__).parent / "prompt_v3.md").exists()  # kept for old rows
    sin_boton = {"titulo": "Llallagua: marcha", "que_piden": "x", "que_hacemos": "y"}
    assert "boton" not in Textos(**sin_boton).model_dump()
    assert "boton" not in Textos(**sin_boton, boton="Pedir fecha").model_dump()  # v3 output


async def test_regenerate_is_audited_under_who_asked(duena, llm_falso, make_user):  # noqa: F811
    """B4-28: «Volver a generar» runs in the worker; the audit row names the analyst."""
    from sqlalchemy import select  # noqa: PLC0415

    from app.core.context import user_id_var  # noqa: PLC0415
    from app.models import Auditoria  # noqa: PLC0415

    u = await make_user()
    caso_id, _ = await _caso(duena)
    llm_falso(lambda: _salida())
    async with SessionLocal() as s:
        await agent.generar(s, caso_id, forzar=True, usuario_id=u.id)
    assert user_id_var.get() is None  # restored after the run
    async with SessionLocal() as s:
        filas = list(
            await s.scalars(
                select(Auditoria).where(
                    Auditoria.objeto_tipo == "recomendacion_caso",
                    Auditoria.objeto_id == str(caso_id),
                )
            )
        )
    assert filas and all(f.usuario_id == u.id for f in filas)


def test_task_passes_who_asked(monkeypatch):
    import uuid  # noqa: PLC0415

    from app.agents.recomendador import tasks  # noqa: PLC0415
    from app.core.config import settings  # noqa: PLC0415

    corridas = []
    monkeypatch.setattr(tasks, "_run", lambda *a: a)
    monkeypatch.setattr(tasks.asyncio, "run", corridas.append)
    monkeypatch.setattr(settings, "recomendador_activo", True)
    cid, uid = str(uuid.uuid4()), str(uuid.uuid4())
    tasks.caso(cid, uid)
    tasks.caso(cid)  # a message queued before this change still runs
    assert corridas == [(cid, uid), (cid, None)]


async def test_stops_at_the_monthly_ai_cap(duena, monkeypatch):  # noqa: F811
    """B4-29: like riesgo and medios, no model call once the monthly cap is reached."""
    from app.services import gasto_ia  # noqa: PLC0415

    caso_id, _ = await _caso(duena)
    llamadas = []

    async def fake(sistema, usuario, esquema, **kw):
        llamadas.append(kw)
        return llm.Resultado(esquema.model_validate(_salida()), 1, 10)

    monkeypatch.setattr(llm, "completar_json", fake)
    disponible = False

    async def presupuesto(session):
        return disponible

    monkeypatch.setattr(gasto_ia, "presupuesto_disponible", presupuesto)
    assert await _generar(caso_id, forzar=True) is None and llamadas == []
    disponible = True
    assert await _generar(caso_id, forzar=True) is not None
    assert [k["agente"] for k in llamadas] == ["recomendador"]  # its spend is labelled


async def test_row_keeps_the_signature_of_the_case_it_read(duena, llm_falso):  # noqa: F811
    """B4-03 (read side): Hoy shows the cached texts only while the case is what the model read."""
    from app.models import Caso  # noqa: PLC0415
    from app.services import urgencias  # noqa: PLC0415

    caso_id, _ = await _caso(duena)
    llm_falso(lambda: _salida([_rec()]))
    contenido = await _generar(caso_id)
    async with SessionLocal() as s:
        caso = await s.get(Caso, caso_id)
        puntos = list(await s.scalars(select(Demanda).where(Demanda.caso_id == caso_id)))
    assert contenido["firma_caso"] == urgencias.firma_caso(caso, puntos, [])


async def test_prompt_rows_come_in_a_fixed_order(duena, llm_falso):  # noqa: F811
    """Review 8: without ORDER BY the rows came as the table happened to hold them, so touching
    a column the model never reads (the daily reminder stamp of an escalation) could reorder
    them, change the prompt and pay for a new call. They come by date, whatever the insertion
    order."""
    from datetime import datetime, timedelta  # noqa: PLC0415

    from app.core.dates import LA_PAZ  # noqa: PLC0415
    from app.models import Acuerdo, Compromiso, Escalamiento, Evento  # noqa: PLC0415
    from app.models.escalamiento import MotivoEscalamiento  # noqa: PLC0415

    caso_id, demanda_id = await _caso(duena)
    ahora = datetime(2026, 11, 12, 9, 0, tzinfo=LA_PAZ)
    async with SessionLocal() as s:
        acta = Acuerdo(caso_id=caso_id, origen=Origen.manual)
        s.add(acta)
        await s.flush()
        motivos = {
            2: MotivoEscalamiento.plazo_vencido,
            9: MotivoEscalamiento.respuesta_incompleta,
        }
        for dias in (2, 9):  # the newer one goes in first
            s.add(Escalamiento(caso_id=caso_id, objeto_tipo="demanda", objeto_id=demanda_id,
                               motivo=motivos[dias], escalon=1,
                               iniciado_at=ahora - timedelta(days=dias)))  # fmt: skip
            s.add(Evento(caso_id=caso_id, tipo_evento_id="marcha", estado="anunciado",
                         inicio=ahora + timedelta(days=10 - dias), institucion_id=duena.id,
                         origen=Origen.manual))  # fmt: skip
            hace = ahora - timedelta(days=dias)
            s.add(Compromiso(acuerdo_id=acta.id, texto=f"Promesa a {dias} días",
                             fecha_limite=(ahora + timedelta(days=dias)).date(),
                             origen=Origen.manual, created_at=hace))  # fmt: skip
            await s.flush()
        await s.commit()
    llamadas = llm_falso(lambda: _salida([_rec()]))
    await _generar(caso_id)
    texto = llamadas[0]

    def antes(a: str, b: str) -> bool:
        return texto.index(a) < texto.index(b)

    assert antes("desde 03/11/2026", "desde 10/11/2026")  # escalations, oldest first
    assert antes("desde 13/11/2026", "desde 20/11/2026")  # measures, by start
    assert antes("Promesa a 9 días", "Promesa a 2 días")  # promises, as they were registered


def test_prompt_v6_recommends_for_new_cases_and_keeps_v5_rules():
    """Eval of 12/11 (r08): with prompt_v4 the model repeated the place and the request of a
    follow-up written before the analyst corrected the case."""
    assert agent.PROMPT_VERSION == "prompt_v6"
    assert "aunque el caso\n   sea nuevo" in agent.PROMPT
    assert "versión vigente" in agent.PROMPT and "no los repitas" in agent.PROMPT
    # everything v4 fixed stays
    assert "sin revisión de un analista" in agent.PROMPT
    assert (
        "No hay acciones\n   registradas" in agent.PROMPT
        or "No hay acciones registradas" in agent.PROMPT
    )
    assert "boton" not in agent.PROMPT
