import uuid
from datetime import date, datetime, timedelta

from app.core import memo
from app.core.dates import LA_PAZ
from app.core.db import SessionLocal
from app.models import (
    Acuerdo,
    Cargo,
    Caso,
    CasoActor,
    Compromiso,
    Demanda,
    Entidad,
    Escalamiento,
    Evento,
    Municipio,
    Organizacion,
    Respuesta,
    RiesgoHistorial,
    Seguimiento,
)
from app.models.base import Alcance, Origen, Rol
from app.models.caso import RolActor, TipoOrigen
from app.models.escalamiento import MotivoEscalamiento
from app.services import urgencias
from tests.test_tablero import _nuevo_caso

AHORA = datetime(2026, 11, 9, 14, 30, tzinfo=LA_PAZ)
HOY = AHORA.date()


async def _caso(inst, municipio=None, estado="conflicto", titulo=None):
    c = _nuevo_caso(inst.id, TipoOrigen.conflicto, estado, "confrontacion", municipio)
    if titulo:
        c.titulo = titulo
    async with SessionLocal() as s:
        s.add(c)
        await s.commit()
    return c


async def _add(*rows):
    async with SessionLocal() as s:
        s.add_all(rows)
        await s.commit()


def _ev(inst, caso=None, estado="activo", inicio=None, **kw):
    return Evento(
        tipo_evento_id="bloqueo", estado=estado, inicio=inicio, institucion_id=inst.id,
        caso_id=caso.id if caso else None, origen=Origen.manual, **kw,
    )  # fmt: skip


def _dem(caso, plazo, numero=1, **kw):
    return Demanda(caso_id=caso.id, numero=numero, texto=f"Punto {numero}", plazo=plazo,
                   origen=Origen.manual, **kw)  # fmt: skip


async def _lista(user, caso_ids=None):
    async with SessionLocal() as s:
        r = await urgencias.armar(s, user, AHORA)
    if caso_ids is not None:
        r["items"] = [i for i in r["items"] if i["caso"] is None or i["caso"]["id"] in caso_ids]
    return r


def _ids(*casos):
    return {str(c.id) for c in casos}


async def test_active_blockade_is_rojo_ahora_with_where_and_since(institucion, make_user):
    u = await make_user(Rol.autoridad)
    caso = await _caso(institucion)
    inicio = AHORA - timedelta(hours=3)
    await _add(_ev(institucion, caso, inicio=inicio, tramo_texto="Ruta 1 · tramo A – B"))
    [i] = (await _lista(u, _ids(caso)))["items"]
    assert (i["tipo"], i["banda"], i["severidad"]) == ("bloqueo_activo", "ahora", "rojo")
    assert i["donde"]["texto"] == "Ruta 1 · tramo A – B"
    assert datetime.fromisoformat(i["desde"]) == inicio
    assert i["textos"]["titulo"] == caso.titulo and i["que_hacemos"] is None  # no cache: fallback
    assert i["boton"] == {"verbo": "Ver caso", "accion": "ver"}
    assert i["enlace"] == f"/casos/{caso.id}"


async def test_announced_measure_within_48h_is_rojo_luego(institucion, make_user):
    u = await make_user(Rol.autoridad)
    caso = await _caso(institucion)
    await _add(_ev(institucion, caso, "anunciado", AHORA + timedelta(hours=40)))
    [i] = (await _lista(u, _ids(caso)))["items"]
    assert (i["tipo"], i["banda"], i["severidad"]) == ("medida_anunciada", "luego", "rojo")


async def test_announced_measure_after_48h_without_active_is_out(institucion, make_user):
    u = await make_user(Rol.autoridad)
    caso = await _caso(institucion)
    await _add(_ev(institucion, caso, "anunciado", AHORA + timedelta(hours=60)))
    assert (await _lista(u, _ids(caso)))["items"] == []


async def test_announced_after_48h_with_active_blockade_only_the_next_one(institucion, make_user):
    u = await make_user(Rol.autoridad)
    caso = await _caso(institucion)
    proxima = AHORA + timedelta(hours=60)
    await _add(
        _ev(institucion, caso, "activo", AHORA - timedelta(hours=1)),
        _ev(institucion, caso, "anunciado", proxima),
        _ev(institucion, caso, "anunciado", AHORA + timedelta(days=4)),  # not the next one
        _ev(institucion, caso, "anunciado", AHORA + timedelta(days=9)),  # beyond 7 days
    )
    items = (await _lista(u, _ids(caso)))["items"]
    assert sorted((i["tipo"], i["banda"]) for i in items) == [
        ("bloqueo_activo", "ahora"),
        ("medida_anunciada", "luego"),
    ]
    anunciada = next(i for i in items if i["tipo"] == "medida_anunciada")
    assert datetime.fromisoformat(anunciada["cuando"]) == proxima


async def test_due_today_is_por_vencer_not_vencido(institucion, make_user):
    u = await make_user(Rol.autoridad)
    caso = await _caso(institucion)
    await _add(_dem(caso, HOY))
    [i] = (await _lista(u, _ids(caso)))["items"]
    assert (i["tipo"], i["banda"], i["severidad"]) == ("punto_por_vencer", "ahora", "naranja")
    assert i["plazo"]["texto"] == "vence hoy"
    assert i["cuando"] == HOY.isoformat()


async def test_overdue_commitment_is_rojo_vencido(institucion, make_user):
    u = await make_user(Rol.autoridad)
    caso = await _caso(institucion)
    acta = Acuerdo(id=uuid.uuid4(), caso_id=caso.id, origen=Origen.manual)
    await _add(acta)
    await _add(Compromiso(acuerdo_id=acta.id, texto="Pagar", fecha_limite=HOY - timedelta(days=20),
                          origen=Origen.manual))  # fmt: skip
    [i] = (await _lista(u, _ids(caso)))["items"]
    assert (i["tipo"], i["banda"], i["severidad"]) == ("compromiso_vencido", "vencido", "rojo")


async def test_due_in_three_days_is_out(institucion, make_user):
    u = await make_user(Rol.autoridad)
    caso = await _caso(institucion)
    await _add(_dem(caso, HOY + timedelta(days=3)))
    assert (await _lista(u, _ids(caso)))["items"] == []


async def test_banda_escalado_es_ahora(institucion, make_user):
    assert urgencias.banda_de({"tipo": "escalado_en_gabinete"}, AHORA) == "ahora"
    u = await make_user(Rol.autoridad)
    caso = await _caso(institucion)
    gab = Cargo(nombre="Jefatura de Gabinete", nivel="gabinete", institucion_id=institucion.id,
                activo=True, unidad="Gabinete", titular_nombre="Ana")  # fmt: skip
    dem = _dem(caso, HOY - timedelta(days=9))
    await _add(gab, dem)
    tope = AHORA - timedelta(days=2)
    await _add(Escalamiento(caso_id=caso.id, objeto_tipo="demanda", objeto_id=dem.id,
                            motivo=MotivoEscalamiento.plazo_vencido, cargo_id=gab.id,
                            iniciado_at=tope - timedelta(days=3), tope_desde=tope))  # fmt: skip
    items = {i["tipo"]: i for i in (await _lista(u, _ids(caso)))["items"]}
    e = items["escalado_en_gabinete"]
    assert (e["banda"], e["severidad"]) == ("ahora", "rojo")
    assert "decision" not in e and e["boton"] == {"verbo": "Ver caso", "accion": "ver"}
    assert e["quien_lo_tiene"]["cargo"] == "Jefatura de Gabinete"
    assert datetime.fromisoformat(e["quien_lo_tiene"]["desde"]) == tope


async def test_risk_rose_to_high_in_24h(institucion, make_user):
    u = await make_user(Rol.autoridad)
    subio, igual = await _caso(institucion), await _caso(institucion)
    await _riesgo(subio, ayer=0.1, calculado=0.95)
    await _riesgo(igual, ayer=0.95, calculado=0.95)
    items = (await _lista(u, _ids(subio, igual)))["items"]
    assert [(i["tipo"], i["severidad"], i["caso"]["id"]) for i in items] == [
        ("riesgo_subio", "naranja", str(subio.id))
    ]


async def _riesgo(caso, ayer, calculado, manual=None):
    async with SessionLocal() as s:
        c = await s.get(Caso, caso.id)
        c.riesgo_calculado, c.riesgo_manual = calculado, manual
        s.add(RiesgoHistorial(caso_id=caso.id, fecha=HOY - timedelta(days=1), riesgo=ayer))
        await s.commit()


async def test_risk_uses_the_effective_risk(institucion, make_user):
    u = await make_user(Rol.autoridad)
    bajado, subido, solo_manual = [await _caso(institucion) for _ in range(3)]
    await _riesgo(bajado, ayer=0.1, calculado=0.95, manual=0.4)  # manual lowered to medio
    await _riesgo(subido, ayer=0.4, calculado=0.4, manual=0.95)  # manual raised to alto
    await _riesgo(solo_manual, ayer=0.1, calculado=None, manual=0.95)
    items = (await _lista(u, _ids(bajado, subido, solo_manual)))["items"]
    assert {i["caso"]["id"] for i in items} == {str(subido.id), str(solo_manual.id)}
    assert {i["caso"]["riesgo_nivel"] for i in items} == {"critico"}


async def test_one_case_two_items(institucion, make_user):
    u = await make_user(Rol.autoridad)
    caso = await _caso(institucion)
    await _add(_ev(institucion, caso, inicio=AHORA), _dem(caso, HOY - timedelta(days=5)))
    items = (await _lista(u, _ids(caso)))["items"]
    assert len(items) == 2 and {i["caso"]["id"] for i in items} == {str(caso.id)}


async def test_event_without_case_has_null_case(institucion, make_user):
    u = await make_user(Rol.autoridad)
    ev = _ev(institucion, None, inicio=AHORA)
    await _add(ev)
    r = await _lista(u)
    [i] = [i for i in r["items"] if i["id"] == f"bloqueo_activo:{ev.id}"]
    assert i["caso"] is None and i["quien_pide"] is None and i["que_piden"] is None
    assert i["enlace"] is None


async def test_other_ministry_event_is_severidad_otro(institucion, make_user):
    u = await make_user(Rol.autoridad)
    caso = await _caso(institucion)
    await _add(_ev(institucion, caso, inicio=AHORA, fuentes=[{"ministerio": "mop"}]))
    [i] = (await _lista(u, _ids(caso)))["items"]
    assert i["severidad"] == "otro"


async def test_holder_comes_from_assignment_and_responds_flag(institucion, make_user):
    u = await make_user(Rol.autoridad)
    caso = await _caso(institucion)
    unidad = Cargo(nombre="Dirección X", nivel="viceministerio", institucion_id=institucion.id,
                   activo=True, por_defecto=True, unidad="Unidad X", titular_nombre="Luis",
                   interno="123", celular="700")  # fmt: skip
    asignado = AHORA - timedelta(days=5, hours=3)
    sin, con = _dem(caso, HOY - timedelta(days=1), 1), _dem(caso, HOY - timedelta(days=1), 2)
    sin.asignado_at = con.asignado_at = asignado
    await _add(unidad, sin, con)
    await _add(Respuesta(demanda_id=con.id, fecha=HOY, origen=Origen.manual))
    por = {i["id"]: i["quien_lo_tiene"] for i in (await _lista(u, _ids(caso)))["items"]}
    h = por[f"punto_vencido:{sin.id}"]
    assert datetime.fromisoformat(h["desde"]) == asignado
    assert (h["respondio"], h["titular"], h["interno"]) == (False, "Luis", "123")
    assert por[f"punto_vencido:{con.id}"]["respondio"] is True
    ent = await make_user(Rol.analista)  # contacts visible to analista too
    assert (await _lista(ent, _ids(caso)))["items"][0]["quien_lo_tiene"]["celular"] == "700"


async def test_dialogue_from_follow_ups(institucion, make_user):
    u = await make_user(Rol.autoridad)
    caso = await _caso(institucion)
    await _add(_ev(institucion, caso, inicio=AHORA))

    def seg(tipo, dias):
        return Seguimiento(caso_id=caso.id, fecha=HOY - timedelta(days=dias), tipo_dialogo=tipo,
                           origen=Origen.manual)  # fmt: skip

    await _add(seg("mesa_instalada", 6), seg("reunion", 5), seg("contacto", 3))
    d = (await _lista(u, _ids(caso)))["items"][0]["dialogo"]
    assert d == {"mesa": True, "ultimo_contacto": (HOY - timedelta(days=3)).isoformat(),
                 "ultima_reunion": (HOY - timedelta(days=5)).isoformat()}  # fmt: skip
    await _add(seg("mesa_rota", 1))
    memo.limpiar()  # the list is cached for 60 s
    assert (await _lista(u, _ids(caso)))["items"][0]["dialogo"]["mesa"] is False


async def test_institution_filter(institucion, make_user):
    u = await make_user(Rol.autoridad)
    async with SessionLocal() as s:
        otra = Entidad(nombre="Otra inst", nivel=Alcance.nacional, origen=Origen.manual)
        s.add(otra)
        await s.commit()
    ajeno = await _caso(otra)
    await _add(_ev(otra, ajeno, inicio=AHORA), _dem(ajeno, HOY - timedelta(days=2)))
    r = await _lista(u)
    assert all(i["caso"] is None or i["caso"]["id"] != str(ajeno.id) for i in r["items"])
    assert r["items"] == []


async def test_phrase_counts_blockades_and_escalated_cases(institucion, make_user):
    u = await make_user(Rol.autoridad)
    async with SessionLocal() as s:
        nombre = (await s.get(Municipio, "031002")).nombre
    caso = await _caso(institucion, "031002")
    gab = Cargo(nombre="Jefatura", nivel="gabinete", institucion_id=institucion.id, activo=True)
    d1, d2 = _dem(caso, HOY + timedelta(days=30), 1), _dem(caso, HOY + timedelta(days=30), 2)
    await _add(gab, d1, d2, _ev(institucion, caso, inicio=AHORA, municipio_ine="031002"))
    for d in (d1, d2):
        await _add(Escalamiento(caso_id=caso.id, objeto_tipo="demanda", objeto_id=d.id,
                                motivo=MotivoEscalamiento.plazo_vencido, cargo_id=gab.id,
                                iniciado_at=AHORA, tope_desde=AHORA))  # fmt: skip
    r = await _lista(u)
    assert r["frase"] == (
        f"Hoy hay un bloqueo en {nombre}. Además: un caso escalado a Jefatura de Gabinete."
    )


async def test_phrase_nothing(institucion, make_user):
    assert urgencias.frase([], []) == (
        "Hoy no hay bloqueos activos. Nada vence ni estalla en las próximas 48 horas."
    )
    bloqueo = {
        "tipo": "bloqueo_activo",
        "banda": "ahora",
        "caso": None,
        "donde": {"municipio": "Llallagua"},
    }
    assert urgencias.frase([bloqueo], []) == (
        "Hoy hay un bloqueo en Llallagua. Nada más urge en 48 horas."
    )
    esc = {"tipo": "escalado_en_gabinete", "banda": "ahora", "caso": {"id": "a"}, "donde": None}
    otro = {**esc, "caso": {"id": "b"}}
    assert urgencias.frase([bloqueo, esc, otro], [], 2) == (
        "Hoy hay un bloqueo en Llallagua. Además: dos casos escalados a Jefatura de Gabinete."
    )
    # the figure is consultas.escalados_gabinete (cases, two points of one case count 1)
    assert urgencias.frase([bloqueo, esc, dict(esc)], [], 1) == (
        "Hoy hay un bloqueo en Llallagua. Además: un caso escalado a Jefatura de Gabinete."
    )


def test_frase_solo_escalados():
    esc = {"tipo": "escalado_en_gabinete", "banda": "ahora", "caso": None, "donde": None}
    assert urgencias.frase([esc], [], 1) == (
        "Hoy no hay bloqueos activos. Además: un caso escalado a Jefatura de Gabinete."
    )


async def test_order_rojo_before_naranja_then_time(institucion, make_user):
    u = await make_user(Rol.autoridad)
    caso = await _caso(institucion)
    await _add(
        _dem(caso, HOY + timedelta(days=1), 1),  # naranja
        _dem(caso, HOY - timedelta(days=1), 2),  # rojo, later
        _dem(caso, HOY - timedelta(days=9), 3),  # rojo, earlier
    )
    items = (await _lista(u, _ids(caso)))["items"]
    assert [(i["severidad"], i["cuando"]) for i in items] == [
        ("rojo", (HOY - timedelta(days=9)).isoformat()),
        ("rojo", (HOY - timedelta(days=1)).isoformat()),
        ("naranja", (HOY + timedelta(days=1)).isoformat()),
    ]


async def test_observation_lists_announced_without_date_and_due_in_7_days(institucion, make_user):
    u = await make_user(Rol.autoridad)
    previo, caso = await _caso(institucion), await _caso(institucion)
    async with SessionLocal() as s:
        org = Organizacion(nombre_normalizado=f"Org {uuid.uuid4().hex[:6]}", origen=Origen.manual)
        s.add(org)
        await s.flush()
        s.add_all([CasoActor(caso_id=c.id, organizacion_id=org.id, rol=RolActor.demandante)
                   for c in (previo, caso)])  # fmt: skip
        await s.commit()
    await _add(_ev(institucion, caso, "anunciado", None), _dem(caso, HOY + timedelta(days=5)))
    r = await _lista(u)
    assert r["items"] == [] or all(i["caso"]["id"] != str(caso.id) for i in r["items"])
    motivos = [o["motivo"] for o in r["observacion"] if o["caso"]["id"] == str(caso.id)]
    assert len(motivos) == 2


async def test_yesterday_lists_responses_actas_and_meetings(institucion, make_user):
    u = await make_user(Rol.autoridad)
    caso = await _caso(institucion, titulo="Caso ayer")
    dem = _dem(caso, HOY + timedelta(days=30))
    await _add(dem)
    await _add(
        Respuesta(demanda_id=dem.id, fecha=HOY, origen=Origen.manual,
                  created_at=AHORA - timedelta(hours=5)),
        Seguimiento(caso_id=caso.id, fecha=HOY - timedelta(days=1), tipo_dialogo="reunion",
                    origen=Origen.manual),
    )  # fmt: skip
    r = await _lista(u)
    assert len(r["ayer"]) == 2 and all("Caso ayer" in f for f in r["ayer"])
    assert date.fromisoformat(r["hasta"][:10]) == HOY + timedelta(days=2)


async def test_phrase_singulars():
    esc = {"tipo": "escalado_en_gabinete", "banda": "ahora", "caso": None, "donde": None}
    vencida = {"tipo": "punto_vencido", "banda": "vencido", "caso": None, "donde": None}
    assert urgencias.frase([esc, vencida], [], 1) == (
        "Hoy no hay bloqueos activos. "
        "Además: un punto vencido, un caso escalado a Jefatura de Gabinete."
    )
    por = {"tipo": "punto_por_vencer", "banda": "ahora", "caso": None, "donde": None}
    anun = {"tipo": "medida_anunciada", "banda": "luego", "caso": None, "donde": None}
    assert urgencias.frase([por, anun], []) == (
        "Hoy no hay bloqueos activos. Además: un punto vence en 48 horas, una medida anunciada."
    )


async def test_holder_is_first_cargo_with_titular(institucion, make_user):
    u = await make_user(Rol.autoridad)
    caso = await _caso(institucion)
    mini = Cargo(nombre="Jefatura", nivel="viceministerio", institucion_id=institucion.id,
                 activo=True, titular_nombre="Rosa")  # fmt: skip
    await _add(mini)
    vacante = Cargo(nombre="Dirección vacante", nivel="direccion", institucion_id=institucion.id,
                    activo=True, por_defecto=True, superior_id=mini.id)  # fmt: skip
    await _add(vacante)
    await _add(_dem(caso, HOY - timedelta(days=1)))
    h = (await _lista(u, _ids(caso)))["items"][0]["quien_lo_tiene"]
    assert h["cargo"] == "Jefatura" and h["titular"] == "Rosa"


async def test_phrase_prefers_the_events_municipality():
    bloqueo = {"tipo": "bloqueo_activo", "banda": "ahora", "caso": {"municipio": "Caso"},
               "donde": {"municipio": "Evento"}}  # fmt: skip
    assert urgencias.frase([bloqueo], []).startswith("Hoy hay un bloqueo en Evento.")


def _contenido(recomendaciones):  # an old v2 row: it still carries a decision
    return {
        "textos": {"titulo": "T", "que_piden": "P", "que_hacemos": "H", "boton": "Decidir"},
        "que_viene": {"texto": "Marcharán a La Paz", "probabilidad": "probable", "sustento": {}},
        "decision": {"texto": "¿Reunión?", "opciones": ["Sí", "No"], "sustento": {}},
        "recomendaciones": recomendaciones,
    }


async def test_item_recomienda_de_v2_ignora_decision(institucion, make_user, monkeypatch):
    from app.core.config import settings  # noqa: PLC0415
    from app.models import RecomendacionCaso  # noqa: PLC0415

    monkeypatch.setattr(settings, "recomendador_activo", True)
    u = await make_user(Rol.autoridad)
    caso, sin_cache = await _caso(institucion), await _caso(institucion)
    gab = Cargo(nombre="Jefatura de Gabinete", nivel="gabinete", institucion_id=institucion.id,
                activo=True, unidad="Gabinete", titular_nombre="Ana")  # fmt: skip
    dem = _dem(caso, HOY - timedelta(days=9))
    await _add(gab, dem, _ev(institucion, caso, inicio=AHORA - timedelta(hours=3)),
               _ev(institucion, sin_cache, inicio=AHORA - timedelta(hours=3)))  # fmt: skip
    tope = AHORA - timedelta(days=2)
    await _add(Escalamiento(caso_id=caso.id, objeto_tipo="demanda", objeto_id=dem.id,
                            motivo=MotivoEscalamiento.plazo_vencido, cargo_id=gab.id,
                            iniciado_at=tope - timedelta(days=3), tope_desde=tope))  # fmt: skip
    contenido = _contenido([
        {"accion": "Reunirse", "por_que": "x", "sustento": {}, "plazo_sugerido": "48 h"},
        {"accion": "Llamar", "por_que": "y", "sustento": {}},
    ])  # fmt: skip
    await _add(RecomendacionCaso(caso_id=caso.id, huella="h", contenido=contenido,
                                 decision_confirmada_at=AHORA))  # fmt: skip
    items = (await _lista(u, _ids(caso, sin_cache)))["items"]
    assert {i["tipo"] for i in items if i["caso"]["id"] == str(caso.id)} == {
        "bloqueo_activo", "escalado_en_gabinete", "punto_vencido"
    }  # fmt: skip
    for i in items:
        assert "decision" not in i and "recomienda" not in i and i["banda"] != "decision"
        assert i["boton"] == {"verbo": "Ver caso", "accion": "ver"}
        assert i["textos"]["boton"] == "Ver caso"
        if i["caso"]["id"] == str(caso.id):
            assert i["textos"]["que_viene"] == "Marcharán a La Paz"
            assert i["textos"]["recomienda"] == "Reunirse (en 48 h)"
        else:
            assert i["textos"]["recomienda"] is None


def test_recomienda_text_plazo_empty_and_flag(monkeypatch):
    from app.core.config import settings  # noqa: PLC0415

    monkeypatch.setattr(settings, "recomendador_activo", True)
    r = urgencias._recomienda
    assert r(_contenido([{"accion": "Reunirse", "plazo_sugerido": "hoy"}])) == "Reunirse (hoy)"
    semana = _contenido([{"accion": "Mesa", "plazo_sugerido": "esta semana"}])
    assert r(semana) == "Mesa (esta semana)"
    assert r(_contenido([{"accion": "Llamar"}, {"accion": "x", "plazo_sugerido": "hoy"}])) == (
        "Llamar"
    )
    assert r(_contenido([{"accion": "Llamar", "plazo_sugerido": None}])) == "Llamar"
    assert r(_contenido([])) is None and r({"textos": {}}) is None
    monkeypatch.setattr(settings, "recomendador_activo", False)
    assert r(semana) is None


def test_frase_never_asks_the_authority_to_decide():
    bloqueo = {"tipo": "bloqueo_activo", "banda": "ahora", "caso": None, "donde": None}
    esc = {"tipo": "escalado_en_gabinete", "banda": "ahora", "caso": None, "donde": None}
    vencida = {"tipo": "punto_vencido", "banda": "vencido", "caso": None, "donde": None}
    for items in ([], [bloqueo], [esc], [vencida], [bloqueo, esc], [esc, esc, vencida]):
        assert "decisi" not in urgencias.frase(items, [], items.count(esc)), items


async def test_confirmed_decision_alone_is_not_listed(institucion, make_user):
    from app.models import RecomendacionCaso  # noqa: PLC0415

    u = await make_user(Rol.autoridad)
    caso = await _caso(institucion)
    textos = {"titulo": "T", "que_piden": "P", "que_hacemos": "H", "boton": "Decidir"}
    contenido = {"textos": textos, "decision": {"texto": "x", "opciones": ["a"]}}
    await _add(RecomendacionCaso(caso_id=caso.id, huella="h", decision_confirmada_at=AHORA,
                                 contenido=contenido))  # fmt: skip
    assert (await _lista(u, _ids(caso)))["items"] == []


async def test_loop_in_cargo_chain_leaves_item_without_holder(institucion, make_user, monkeypatch):
    from app.services import escalera  # noqa: PLC0415

    async def ciclo(*a, **k):
        raise ValueError("ciclo en la cadena de cargos")

    monkeypatch.setattr(escalera, "encargados", ciclo)
    u = await make_user(Rol.autoridad)
    caso = await _caso(institucion)
    dem = _dem(caso, HOY - timedelta(days=1))
    ev = _ev(institucion, caso, inicio=AHORA)
    await _add(ev, dem)
    memo.limpiar()
    por = {i["id"]: i for i in (await _lista(u, _ids(caso)))["items"]}
    assert set(por) == {f"bloqueo_activo:{ev.id}", f"punto_vencido:{dem.id}"}
    assert por[f"punto_vencido:{dem.id}"]["quien_lo_tiene"] is None


async def test_case_event_shows_incumplida_point_as_most_urgent_open(institucion, make_user):
    from app.models.demanda import EstadoDemanda  # noqa: PLC0415

    u = await make_user(Rol.autoridad)
    caso = await _caso(institucion)
    cargo = Cargo(nombre=f"Dirección {uuid.uuid4().hex[:6]}", nivel="viceministerio",
                  institucion_id=institucion.id, activo=True, por_defecto=True,
                  unidad="Unidad X", titular_nombre="Luis")  # fmt: skip
    dem = _dem(caso, HOY - timedelta(days=2), estado=EstadoDemanda.incumplida,
               asignado_at=AHORA - timedelta(days=5))  # fmt: skip
    await _add(cargo, dem, _ev(institucion, caso, inicio=AHORA - timedelta(hours=3)))
    r = await _lista(u, {str(caso.id)})
    ev = next(i for i in r["items"] if i["tipo"] == "bloqueo_activo")
    assert ev["quien_lo_tiene"] and ev["quien_lo_tiene"]["cargo"] == cargo.nombre


async def test_a_closed_case_is_never_urgent_but_one_under_watch_stays(institucion, make_user):
    """B4-01: blockade, announced measure, overdue point and risen risk of a closed case."""
    u = await make_user(Rol.autoridad)
    cerrado = await _caso(institucion, estado="cerrado")
    vigilado = await _caso(institucion, estado="vigilancia")
    async with SessionLocal() as s:
        c = await s.get(Caso, cerrado.id)
        c.riesgo_manual = 90
        await s.commit()
    await _add(
        _ev(institucion, cerrado, inicio=AHORA - timedelta(days=50)),
        _ev(institucion, cerrado, "anunciado", AHORA + timedelta(hours=10)),
        _dem(cerrado, HOY - timedelta(days=30)),
        RiesgoHistorial(caso_id=cerrado.id, fecha=HOY - timedelta(days=1), riesgo=10),
        _dem(vigilado, HOY - timedelta(days=3)),
    )
    r = await _lista(u, _ids(cerrado, vigilado))
    assert [(i["tipo"], i["caso"]["id"]) for i in r["items"]] == [
        ("punto_vencido", str(vigilado.id))
    ]


async def test_recommender_off_shows_the_case_own_words_not_the_cached_ai_texts(
    institucion, make_user, monkeypatch
):
    """B4-02: off means off for title, «qué piden» and «qué hacemos», not only «se recomienda»."""
    from app.core.config import settings  # noqa: PLC0415
    from app.models import RecomendacionCaso  # noqa: PLC0415

    u = await make_user(Rol.autoridad)
    caso = await _caso(institucion, titulo="Regantes de Sacaba")
    await _add(_dem(caso, HOY), RecomendacionCaso(
        caso_id=caso.id, huella="h",
        contenido=_contenido([{"accion": "Reunirse", "por_que": "x", "sustento": {}}]),
    ))  # fmt: skip
    monkeypatch.setattr(settings, "recomendador_activo", False)
    [i] = (await _lista(u, _ids(caso)))["items"]
    assert i["textos"]["titulo"] == "Regantes de Sacaba" and i["textos"]["ia"] is False
    assert i["que_hacemos"] is None and i["textos"]["recomienda"] is None
    assert i["textos"].get("que_viene") is None
    memo.limpiar()
    monkeypatch.setattr(settings, "recomendador_activo", True)
    [i] = (await _lista(u, _ids(caso)))["items"]
    assert i["textos"]["titulo"] == "T" and i["textos"]["ia"] is True  # AI text, marked as such


async def test_item_says_which_point_or_promise_it_is_about(institucion, make_user):
    """B4-11: a deadline card names what expired, not every point of the case."""
    u = await make_user(Rol.autoridad)
    caso = await _caso(institucion)
    acta = Acuerdo(id=uuid.uuid4(), caso_id=caso.id, origen=Origen.manual)
    await _add(acta, _dem(caso, HOY - timedelta(days=2)), _dem(caso, None, numero=2))
    await _add(Compromiso(acuerdo_id=acta.id, texto="Pagar el bono", origen=Origen.manual,
                          fecha_limite=HOY - timedelta(days=5)))  # fmt: skip
    items = {i["tipo"]: i for i in (await _lista(u, _ids(caso)))["items"]}
    punto, promesa = items["punto_vencido"], items["compromiso_vencido"]
    assert punto["objeto"] == {"tipo": "demanda", "numero": 1, "texto": "Punto 1"}
    assert promesa["objeto"] == {"tipo": "compromiso", "numero": None, "texto": "Pagar el bono"}
    assert punto["textos"]["que_piden"] == "Punto 1"  # not «Punto 1; Punto 2»
    assert promesa["textos"]["que_piden"] == "Pagar el bono"


async def test_a_blockade_item_is_about_no_single_point(institucion, make_user):
    u = await make_user(Rol.autoridad)
    caso = await _caso(institucion)
    await _add(_dem(caso, None), _dem(caso, None, numero=2), _ev(institucion, caso, inicio=AHORA))
    [i] = (await _lista(u, _ids(caso)))["items"]
    assert i["objeto"] is None and i["textos"]["que_piden"] == "Punto 1; Punto 2"


async def test_items_say_why_they_are_listed_and_risen_risk_keeps_one_date(institucion, make_user):
    """B4-12: the risen-risk card had no label and its hour was the hour of the request."""
    u = await make_user(Rol.autoridad)
    caso = await _caso(institucion)
    async with SessionLocal() as s:
        (await s.get(Caso, caso.id)).riesgo_manual = 0.8
        await s.commit()
    gab = Cargo(nombre="Jefatura de Gabinete", nivel="gabinete", institucion_id=institucion.id,
                activo=True, unidad="Gabinete", titular_nombre="Ana")  # fmt: skip
    await _add(gab, RiesgoHistorial(caso_id=caso.id, fecha=HOY - timedelta(days=1), riesgo=0.1))
    await _add(Escalamiento(caso_id=caso.id, objeto_tipo="caso", objeto_id=caso.id,
                            motivo=MotivoEscalamiento.plazo_vencido, cargo_id=gab.id,
                            iniciado_at=AHORA - timedelta(days=6)),
               _ev(institucion, caso, inicio=None))  # fmt: skip
    items = {i["tipo"]: i for i in (await _lista(u, _ids(caso)))["items"]}
    riesgo = items["riesgo_subio"]
    assert riesgo["motivo"] == "El riesgo subió a Crítico"
    assert riesgo["cuando"] == datetime.combine(HOY, datetime.min.time(), LA_PAZ).isoformat()
    assert riesgo["desde"] is None
    assert items["escalado_en_gabinete"]["motivo"] == "Escalado a Jefatura de Gabinete"
    desde = datetime.fromisoformat(items["escalado_en_gabinete"]["desde"])
    assert desde == AHORA - timedelta(days=6)
    assert items["bloqueo_activo"]["motivo"] is None and items["bloqueo_activo"]["desde"] is None


async def test_announced_measure_says_announced_and_a_passed_date_asks_now(institucion, make_user):
    """B4-13: a passed date sat last, under a band with that date, without the word."""
    u = await make_user(Rol.autoridad)
    caso = await _caso(institucion)
    ayer, pronto, lejos = (AHORA + timedelta(hours=h) for h in (-24, 40, 6 * 24))
    await _add(_ev(institucion, caso, inicio=AHORA - timedelta(hours=1)),
               *(_ev(institucion, caso, "anunciado", t) for t in (ayer, pronto)))  # fmt: skip
    otro = await _caso(institucion)
    await _add(_ev(institucion, otro, inicio=AHORA), _ev(institucion, otro, "anunciado", lejos))
    por_hora = {
        datetime.fromisoformat(i["cuando"]): i
        for i in (await _lista(u, _ids(caso, otro)))["items"]
        if i["tipo"] == "medida_anunciada"
    }
    pasada = por_hora[ayer]
    assert (pasada["banda"], pasada["plazo"]["texto"]) == ("ahora", "anunciado (08/11): ¿empezó?")
    assert por_hora[pronto]["banda"] == "luego"
    assert por_hora[pronto]["plazo"]["texto"] == "anunciado: en 40 h"
    assert por_hora[lejos]["plazo"]["texto"] == "anunciado: en 6 días"


async def test_event_item_carries_origin_quality_and_the_ai_mark(institucion, make_user):
    """B4-31 (rule 7): a press-born blockade nobody validated is not a person's record."""
    from app.models.base import Calidad  # noqa: PLC0415

    u = await make_user(Rol.autoridad)
    caso = await _caso(institucion)
    de_prensa, validado, a_mano = (
        _ev(institucion, caso, inicio=AHORA - timedelta(hours=h)) for h in (1, 2, 3)
    )
    de_prensa.origen = validado.origen = Origen.ia
    validado.calidad = Calidad.validado
    await _add(de_prensa, validado, a_mano)
    items = (await _lista(u, _ids(caso)))["items"]
    assert [(i["origen"], i["calidad"], i["ia"]) for i in items] == [
        ("manual", "original", False),
        ("ia", "validado", False),
        ("ia", "original", True),
    ]


def _resp(unidad, fecha, demanda=None, compromiso=None, **kw):
    return Respuesta(demanda_id=demanda.id if demanda else None, entidad_id=unidad.id,
                     compromiso_id=compromiso.id if compromiso else None, fecha=fecha,
                     origen=Origen.manual, **kw)  # fmt: skip


async def test_answered_counts_only_a_valid_reply_of_the_current_unit(institucion, make_user):
    """B4-14: a reply of the former unit, or one judged not to satisfy, is not «respondió»."""
    u = await make_user(Rol.autoridad)
    caso = await _caso(institucion)
    antes, ahora_ = (
        Entidad(id=uuid.uuid4(), nombre=f"Unidad {n} {uuid.uuid4().hex[:4]}",
                nivel=Alcance.nacional, origen=Origen.manual, padre_id=institucion.id)
        for n in ("anterior", "actual")
    )  # fmt: skip
    cargo = Cargo(nombre="Dirección X", nivel="viceministerio", institucion_id=institucion.id,
                  activo=True, por_defecto=True, unidad="Unidad X",
                  titular_nombre="Luis")  # fmt: skip
    await _add(antes, ahora_, cargo)
    asignado = AHORA - timedelta(days=10)
    ds = [
        _dem(caso, HOY - timedelta(days=n), numero=n, id=uuid.uuid4(),
             entidad_responsable_id=ahora_.id, asignado_at=asignado)
        for n in (1, 2, 3, 4)
    ]  # fmt: skip
    await _add(*ds)
    dia = HOY - timedelta(days=5)
    await _add(
        _resp(antes, dia, ds[0]),  # the unit that had it before the reassignment
        _resp(ahora_, dia, ds[1], evaluacion={"resultado": "no_satisface"}),
        _resp(ahora_, dia, ds[2]),  # valid, not judged yet
        _resp(ahora_, HOY - timedelta(days=20), ds[3]),  # older than the assignment
    )
    items = (await _lista(u, _ids(caso)))["items"]
    respondio = {i["objeto"]["numero"]: i["quien_lo_tiene"]["respondio"] for i in items}
    assert respondio == {1: False, 2: False, 3: True, 4: False}
    assert {i["que_piden"]["respondidos"] for i in items} == {1}


async def test_yesterday_says_once_that_a_unit_answered_a_case(institucion, make_user):
    """B4-14: one document answering three points printed the same line three times."""
    u = await make_user(Rol.autoridad)
    caso = await _caso(institucion, titulo=f"Caso {uuid.uuid4().hex[:6]}")
    ds = [_dem(caso, None, numero=n, id=uuid.uuid4()) for n in (1, 2, 3)]
    await _add(*ds)
    await _add(*(Respuesta(demanda_id=d.id, fecha=HOY, origen=Origen.manual) for d in ds))
    ayer = (await _lista(u))["ayer"]
    assert ayer.count(f"Respondió una unidad en «{caso.titulo}»") == 1


async def test_this_week_lists_a_case_once_with_its_date(institucion, make_user, monkeypatch):
    """B4-15: three points due in five days printed three equal rows under «sin fecha»."""
    from app.services import parecidos  # noqa: PLC0415

    async def con_antecedentes(*a, **kw):
        return [object()]

    monkeypatch.setattr(parecidos, "antecedentes", con_antecedentes)
    u = await make_user(Rol.autoridad)
    caso = await _caso(institucion)
    await _add(
        *(_dem(caso, HOY + timedelta(days=d), numero=n) for n, d in ((1, 6), (2, 5), (3, 5)))
    )
    obs = [o for o in (await _lista(u))["observacion"] if o["caso"]["id"] == str(caso.id)]
    assert len(obs) == 1
    assert obs[0]["fecha"] == (HOY + timedelta(days=5)).isoformat()  # the first one to expire
    assert obs[0]["motivo"].startswith("Tres plazos esta semana, el primero el 14/11")


def test_frase_calls_points_points_and_promises_promises():
    """B4-16: «11 promesas vencidas» next to «7 puntos · 4 promesas»."""

    def it(tipo, banda):
        return {"tipo": tipo, "banda": banda, "caso": None, "donde": None}

    vencidos = [it("punto_vencido", "vencido")] * 2 + [it("compromiso_vencido", "vencido")]
    assert "dos puntos y una promesa vencidos" in urgencias.frase(vencidos, [])
    assert "un punto vencido" in urgencias.frase(vencidos[:1], [])
    assert "una promesa vencida" in urgencias.frase(vencidos[2:], [])
    por = [it("punto_por_vencer", "ahora"), it("compromiso_por_vencer", "manana")]
    assert "un punto y una promesa vencen en 48 horas" in urgencias.frase(por, [])
    assert "un punto vence en 48 horas" in urgencias.frase(por[:1], [])
    assert "dos promesas vencen en 48 horas" in urgencias.frase(por[1:] * 2, [])


async def test_week_announced_measures_outside_the_agenda_come_apart(institucion, make_user):
    """B4-04: the «anunciados en 7 días» figure counted measures no card showed."""
    u = await make_user(Rol.autoridad)
    con_activo, sin_activo = await _caso(institucion), await _caso(institucion)
    en_5_dias = _ev(institucion, sin_activo, "anunciado", AHORA + timedelta(days=5))
    await _add(
        _ev(institucion, con_activo, inicio=AHORA - timedelta(hours=3)),
        _ev(institucion, con_activo, "anunciado", AHORA + timedelta(hours=40)),
        en_5_dias,
        _ev(institucion, sin_activo, "anunciado", AHORA - timedelta(days=1)),
        _ev(institucion, sin_activo, "anunciado", AHORA - timedelta(days=20)),  # too old
        _ev(institucion, sin_activo, "anunciado", AHORA + timedelta(days=9)),  # beyond the week
    )
    r = await _lista(u)
    en_agenda = [i for i in r["items"] if i["tipo"] == "medida_anunciada"]
    assert len(en_agenda) == 2  # the 48 h agenda keeps its rule
    [fuera] = r["anunciados_semana"]
    assert fuera["id"] == f"medida_anunciada:{en_5_dias.id}" and fuera["banda"] == "luego"
    assert fuera["plazo"]["texto"] == "anunciado: en 5 días"
    assert "tres medidas anunciadas" in r["frase"]  # the phrase counts what the figure counts


async def test_a_correction_shows_at_once_instead_of_the_stale_ai_text(
    institucion, make_user, monkeypatch
):
    """B4-03 (read side): between the analyst's correction and the next run of the recommender,
    Hoy says the case's own words, not what the AI wrote about the old ones."""
    from app.core.config import settings  # noqa: PLC0415
    from app.models import RecomendacionCaso  # noqa: PLC0415

    monkeypatch.setattr(settings, "recomendador_activo", True)
    u = await make_user(Rol.autoridad)
    caso = await _caso(institucion, titulo="Regantes de Sacaba")
    dem = _dem(caso, HOY, id=uuid.uuid4())
    await _add(dem)
    contenido = _contenido([]) | {"firma_caso": urgencias.firma_caso(caso, [dem])}
    await _add(RecomendacionCaso(caso_id=caso.id, huella="h", contenido=contenido))
    [i] = (await _lista(u, _ids(caso)))["items"]
    assert (i["textos"]["titulo"], i["textos"]["ia"]) == ("T", True)
    async with SessionLocal() as s:
        (await s.get(Demanda, dem.id)).texto = "Punto corregido por el analista"
        await s.commit()
    memo.limpiar()
    [i] = (await _lista(u, _ids(caso)))["items"]
    assert (i["textos"]["titulo"], i["textos"]["ia"]) == ("Regantes de Sacaba", False)
    assert (
        i["que_hacemos"] is None and i["textos"]["que_piden"] == "Punto corregido por el analista"
    )


async def test_correcting_a_promise_or_the_sector_also_drops_the_stale_ai_text(
    institucion, make_user, monkeypatch
):
    """Review 3: the signature covered the title and the points, not the promises nor the sector."""
    from app.core.config import settings  # noqa: PLC0415
    from app.models import RecomendacionCaso  # noqa: PLC0415

    monkeypatch.setattr(settings, "recomendador_activo", True)
    u = await make_user(Rol.autoridad)
    caso = await _caso(institucion, titulo="Acuerdo de Yapacaní")
    acta = Acuerdo(id=uuid.uuid4(), caso_id=caso.id, origen=Origen.manual)
    promesa = Compromiso(id=uuid.uuid4(), acuerdo_id=acta.id, texto="Entregar semilla",
                         fecha_limite=HOY, origen=Origen.manual)  # fmt: skip
    await _add(acta)
    await _add(promesa)
    firma = urgencias.firma_caso(caso, [], [promesa])
    assert firma != urgencias.firma_caso(caso, [], [])
    await _add(RecomendacionCaso(caso_id=caso.id, huella="h",
                                 contenido=_contenido([]) | {"firma_caso": firma}))  # fmt: skip

    async def titulo():
        memo.limpiar()
        [i] = (await _lista(u, _ids(caso)))["items"]
        return i["textos"]["titulo"], i["textos"]["ia"]

    assert await titulo() == ("T", True)
    async with SessionLocal() as s:
        (await s.get(Compromiso, promesa.id)).texto = "Entregar semilla certificada"
        await s.commit()
    assert await titulo() == ("Acuerdo de Yapacaní", False)
    async with SessionLocal() as s:
        (await s.get(Compromiso, promesa.id)).texto = "Entregar semilla"  # back: fresh again
        await s.commit()
    assert await titulo() == ("T", True)
    async with SessionLocal() as s:
        (await s.get(Caso, caso.id)).sector_id = "riego"
        await s.commit()
    assert await titulo() == ("Acuerdo de Yapacaní", False)
