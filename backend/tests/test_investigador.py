import logging
import uuid

import pytest

from app.agents import llm
from app.agents.investigador import agent
from app.agents.investigador.schema import ItemInvestigar
from app.core.db import SessionLocal
from app.services import conocimiento as memoria


@pytest.fixture
def llm_falso(monkeypatch):
    llamadas = []

    def usar(fichas):
        async def fake(sistema, usuario, esquema, *, contexto=None, **kw):
            llamadas.append({"sistema": sistema, "usuario": usuario, "contexto": contexto, **kw})
            if fichas is None:
                return llm.Resultado(None, 2, 10, "falló")
            datos = {"fichas": fichas}
            try:
                return llm.Resultado(esquema.model_validate(datos, context=contexto), 1, 10)
            except Exception:
                return llm.Resultado(None, 2, 10, "no validó")

        monkeypatch.setattr(llm, "completar_json", fake)
        return llamadas

    return usar


@pytest.fixture(autouse=True)
def con_presupuesto(monkeypatch):
    async def si(session):
        return True

    monkeypatch.setattr(agent, "investigador_habilitado", si)


def _n(base):  # the test DB persists between tests: names must be unique
    # letters only: a 6+ digit suffix would trip the ID-number filter
    return f"{base} " + "".join(chr(97 + int(c, 16)) for c in uuid.uuid4().hex[:8])


def _item(nombre="Federación de Regantes del Valle", **kw):
    kw.setdefault("tipo", "organizacion")
    kw.setdefault("rol", "actor")
    return ItemInvestigar(nombre=nombre, **kw)


def _ficha(nombre="Federación de Regantes del Valle", **kw):
    kw.setdefault("tipo", "organizacion")
    kw.setdefault("resumen", "Agrupa regantes.")
    kw.setdefault("fuentes", [{"titulo": "t", "url": "https://x.bo"}])
    kw.setdefault("confianza", 0.8)
    kw.setdefault("pais", "Bolivia")
    return {"nombre": nombre, **kw}


async def _investigar(items, institucion_id=None):
    async with SessionLocal() as s:
        r = await agent.investigar(s, items, institucion_id)
        await s.commit()
        return r


def test_filtrar_is_deterministic():
    ok, no = agent.filtrar([_item(), _item("Juan 71234567"), _item(contexto="CI 4567890")])
    assert [i.nombre for i in ok] == ["Federación de Regantes del Valle"] and len(no) == 2


async def test_items_with_phone_email_or_id_number_never_reach_the_web_call(llm_falso, caplog):
    llamadas = llm_falso([_ficha()])
    malos = [
        _item("Pedro 71234567", tipo="persona"),
        _item("Ana a@b.com", tipo="persona"),
        _item("Comité Cívico", contexto="carnet 1234567 de su dirigente"),
    ]
    with caplog.at_level(logging.INFO):
        await _investigar(malos + [_item()])
    msg = llamadas[0]["usuario"]
    assert "71234567" not in msg and "a@b.com" not in msg and "1234567" not in msg
    assert "Comité Cívico" not in msg and "Federación de Regantes" in msg
    assert caplog.text.count("investigador: no investigado (filtro)") == 3
    assert "71234567" not in caplog.text
    assert await _investigar(malos) == {} and len(llamadas) == 1  # nothing left to search


async def test_memory_hit_skips_the_model(llm_falso):
    n = _n("Federación Memoria")
    llamadas = llm_falso([_ficha(n)])
    primero = await _investigar([_item(n)])
    segundo = await _investigar([_item(n.lower())])
    assert len(llamadas) == 1 and segundo.keys() == primero.keys()
    assert llamadas[0]["busqueda_web"] is True and llamadas[0]["max_busquedas"] == 8
    assert llamadas[0]["agente"] == "investigador"


async def test_budget_exhausted_skips_the_model(llm_falso, monkeypatch):
    llamadas = llm_falso([_ficha()])

    async def no(session):
        return False

    monkeypatch.setattr(agent, "investigador_habilitado", no)
    assert await _investigar([_item("Otra Org")]) == {} and llamadas == []


async def test_foreign_result_gets_low_confidence(llm_falso):
    n = _n("Sindicato Minero")
    llm_falso([_ficha(n, pais="Chile", confianza=0.9)])
    c = (await _investigar([_item(n)]))[("organizacion", memoria.clave(n))]
    assert c.confianza <= 0.4 and c.pais == "Chile"


async def test_administra_validated_against_catalog(llm_falso, institucion):
    n = _n("Formulario RUPAS")
    llamadas = llm_falso([_ficha(n, tipo="formulario", administra={"entidad_sigla": "NOEXISTE"})])
    r = await _investigar([_item(n, tipo="formulario")], institucion.id)
    assert llamadas[0]["contexto"]["siglas"] == set()
    c = r[("formulario", memoria.clave(n))]  # card kept, bad administra dropped
    assert c.estado == "investigado" and "administra" not in c.datos


async def test_failure_marks_pending_and_returns_known(llm_falso):
    a, b = _n("Conocida"), _n("Nueva Org")
    llm_falso([_ficha(a)])
    conocida = await _investigar([_item(a)])
    llm_falso(None)
    r = await _investigar([_item(a), _item(b)])
    assert r.keys() == conocida.keys() and list(r) == [("organizacion", memoria.clave(a))]
    async with SessionLocal() as s:
        c = await memoria.buscar(s, "organizacion", b)
        assert c.estado == "pendiente" and c.intentos == 1


async def test_message_contains_no_pliego_text(llm_falso):
    n = _n("Comunidad Mensaje")
    llamadas = llm_falso([_ficha(n)])
    await _investigar([_item(n, contexto="pide agua", representa="regantes", cargo="dirigente")])
    msg = llamadas[0]["usuario"]
    assert "Bolivia" in msg and "DIRECCIONES" in msg
    assert "pide agua" in msg and "regantes" in msg and "dirigente" in msg


async def test_privacy_filter_covers_representa_cargo_and_separated_carnets(llm_falso):
    llamadas = llm_falso([_ficha()])
    malos = [
        _item(_n("A"), representa="llamar al 71234567"),
        _item(_n("B"), cargo="x@y.com"),
        _item(_n("C"), contexto="CI 1.234.567"),
        _item(_n("D"), contexto="CI 1 234 567"),
    ]
    ok, no = agent.filtrar(malos)
    assert ok == [] and len(no) == 4
    buenos = [
        _item("Decreto Supremo 4732", tipo="norma", rol="cita"),
        _item("Ley 1333", tipo="norma", rol="cita"),
        _item("Resolución 2075", tipo="norma", rol="cita"),
        _item("DS 29894", tipo="norma", rol="cita", contexto="vigente desde 25/06/2028"),
    ]
    ok, no = agent.filtrar(buenos)
    assert len(ok) == 4 and no == []
    await _investigar(malos)
    assert llamadas == []


async def test_same_name_under_two_tipos_gets_two_keys(llm_falso):
    n = _n("Pachamama")
    llm_falso([_ficha(n), _ficha(n, tipo="sistema")])
    r = await _investigar([_item(n), _item(n, tipo="sistema", rol="cita")])
    k = memoria.clave(n)
    assert set(r) == {("organizacion", k), ("sistema", k)}


async def test_one_bad_administra_keeps_the_other_cards(llm_falso):
    a, b = _n("Mala"), _n("Buena")
    llm_falso([_ficha(a, administra={"entidad_sigla": "NOPE"}), _ficha(b)])
    r = await _investigar([_item(a), _item(b)])
    assert len(r) == 2 and "administra" not in r[("organizacion", memoria.clave(a))].datos


async def test_pais_bolivia_variants(llm_falso):
    a, b = _n("Larga"), _n("Peruana")
    llm_falso(
        [
            _ficha(a, pais="Estado Plurinacional de Bolivia", confianza=0.9),
            _ficha(b, pais="Perú", confianza=0.9),
        ]
    )
    r = await _investigar([_item(a), _item(b)])
    assert r[("organizacion", memoria.clave(a))].confianza == 0.9
    assert r[("organizacion", memoria.clave(b))].confianza == 0.4


async def test_person_card_output_is_scrubbed_of_contacts(llm_falso):
    n = _n("Pedro Dirigente")
    llm_falso(
        [
            _ficha(
                n,
                tipo="persona",
                resumen="Dirigente, tel 71234567",
                datos={"cargo": "ejecutivo", "mail": "p@q.com", "n": 3},
            )
        ]
    )
    c = (await _investigar([_item(n, tipo="persona")]))[("persona", memoria.clave(n))]
    assert "71234567" not in c.resumen and "p@q.com" not in c.datos["mail"]
    assert c.datos["cargo"] == "ejecutivo" and c.datos["n"] == 3


async def test_items_are_researched_in_batches_of_4_with_own_timeout(llm_falso):
    nombres = [_n(f"Org {i}") for i in range(9)]
    llamadas = llm_falso([_ficha(n) for n in nombres])
    r = await _investigar([_item(n) for n in nombres])
    assert len(llamadas) == 3 and len(r) == 9
    for ll in llamadas:
        assert ll["timeout_seconds"] == agent.TIMEOUT_SEGUNDOS and ll["max_busquedas"] == 8
    assert all(n in llamadas[0]["usuario"] for n in nombres[:4])
    assert nombres[4] not in llamadas[0]["usuario"] and nombres[8] in llamadas[2]["usuario"]


async def test_one_failed_batch_keeps_the_others(llm_falso, monkeypatch):
    nombres = [_n(f"Org {i}") for i in range(6)]
    llamadas = []

    async def fake(sistema, usuario, esquema, *, contexto=None, **kw):
        llamadas.append(usuario)
        if len(llamadas) == 1:
            return llm.Resultado(None, 2, 10, "Timeout")
        fichas = [_ficha(n) for n in nombres[4:]]
        return llm.Resultado(esquema.model_validate({"fichas": fichas}, context=contexto), 1, 10)

    monkeypatch.setattr(llm, "completar_json", fake)
    r = await _investigar([_item(n) for n in nombres])
    assert len(llamadas) == 2 and len(r) == 2
    async with SessionLocal() as s:
        c = await memoria.buscar(s, "organizacion", nombres[0])
        assert c.estado == "pendiente" and c.intentos == 1


async def test_person_card_nested_data_and_id_numbers_are_scrubbed(llm_falso):
    n = _n("Rosa Dirigente")
    llm_falso(
        [
            _ficha(
                n,
                tipo="persona",
                resumen="Desde 1985, CI 8901234 y 8.901.235, 2.500 bases, Ley 1333",
                datos={"cargos": ["Dirigente, cel 71234567"], "extra": {"ci": "CI 4567890 LP"}},
            )
        ]
    )
    c = (await _investigar([_item(n, tipo="persona")]))[("persona", memoria.clave(n))]
    texto = repr((c.resumen, c.datos))
    assert "71234567" not in texto and "4567890" not in texto and "8901234" not in texto
    assert "8.901.235" not in texto and "2.500 bases" in c.resumen
    assert set(c.datos) == {"cargos", "extra"} and set(c.datos["extra"]) == {"ci"}
    assert "1985" in c.resumen and "Ley 1333" in c.resumen


async def test_organization_card_is_scrubbed_of_contacts(llm_falso):
    n = _n("Federación Limpia")
    llm_falso(
        [
            _ficha(
                n,
                resumen="Fundada en 1985, escribe a info@org.bo; invoca la Ley 1333",
                datos={"sede": {"tel": "2 2412345"}},
            )
        ]
    )
    c = (await _investigar([_item(n)]))[("organizacion", memoria.clave(n))]
    assert "info@org.bo" not in c.resumen and "2412345" not in repr(c.datos)
    assert "1985" in c.resumen and "Ley 1333" in c.resumen
