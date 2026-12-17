import hashlib

import pytest
from sqlalchemy import delete, func, null, select, text

from app.agents import llm
from app.agents.detector.agent import LOCK_KEY, PROMPT_VERSION, pasa_filtro
from app.agents.detector.agent import run as detect
from app.agents.detector.schema import Deteccion
from app.core.config import settings
from app.core.db import SessionLocal, engine
from app.models import Auditoria, Propuesta, StagingCodiceDocumento
from app.models.propuesta import EstadoPropuesta

PLIEGO = {
    "tipo": "pliego",
    "confianza": 0.9,
    "fase": "latente",
    "justificacion": "Presenta un pliego petitorio.",
    "titulo": "Pliego de regantes de Tiraque",
    "organizacion": "CENTRAL DE REGANTES DE TIRAQUE",
    "departamento": "COCHABAMBA",
    "municipio": "TIRAQUE",
    "puntos": [{"texto": "Construir la represa", "plazo": "2026-12-31"}],
}


def _doc(
    id_, nur, referencia, fuente="codice2", remitente="Cargo X 71234567",
    fecha="2026-03-01 10:00:00",
):  # fmt: skip
    payload = {
        "id": id_, "nur": nur, "codigo": f"CITE-{id_}", "referencia": referencia,
        "institucion_remitente": "Central de regantes", "cargo_remitente": remitente,
        "fecha_creacion": fecha, "id_tipo": 6, "id_oficina": 1,
    }  # fmt: skip
    return StagingCodiceDocumento(
        archivo=fuente, id_fuente=str(id_), payload=payload,
        hash_registro=hashlib.sha256(str(payload).encode()).hexdigest(),
    )  # fmt: skip


@pytest.fixture(autouse=True)
async def limpio():
    async def borrar():
        async with SessionLocal() as s:
            await s.execute(delete(Propuesta).where(Propuesta.objeto_tipo == "caso_codice"))
            await s.execute(delete(StagingCodiceDocumento))
            await s.commit()

    await borrar()
    yield
    await borrar()


def _llm(respuesta, textos=None):
    async def completar(sistema, texto, esquema, *, contexto=None):
        if textos is not None:
            textos.append(texto)
        if isinstance(respuesta, Exception):
            raise respuesta
        if respuesta is None:
            return llm.Resultado(None, 2, 240, "no validó")
        return llm.Resultado(esquema.model_validate(respuesta), 1, 120)

    return completar


def _hdr(texto="Solicitamos construir la represa."):
    return lambda fuente, nur: texto


async def _propuestas(session):
    return list(
        await session.scalars(select(Propuesta).where(Propuesta.objeto_tipo == "caso_codice"))
    )


def test_pasa_filtro_ignores_case_and_accents():
    palabras = settings.detector_palabras.split(",")
    assert pasa_filtro("PLIEGO Petitorio", palabras) and pasa_filtro(
        "Movilización campesina", palabras
    )
    assert not pasa_filtro("Solicitud de vacaciones", palabras)


async def test_no_keywords_skips_the_llm():
    textos = []
    async with SessionLocal() as s:
        s.add(_doc(1, "N1", "Solicitud de vacaciones"))
        await s.commit()
        r = await detect(s, _llm(PLIEGO, textos), _hdr())
        fila = await s.scalar(select(StagingCodiceDocumento))
        assert await _propuestas(s) == []
    assert textos == [] and r["filtrados"] == 1 and r["evaluados"] == 0
    assert fila.evaluacion == {"version": PROMPT_VERSION, "tipo": "otro", "filtro": "sin_palabras"}


async def test_pliego_creates_proposal_with_ine_municipality_and_points():
    invento = PLIEGO | {"municipio_ine": "999999"}
    async with SessionLocal() as s:
        s.add(_doc(1, "N1", "Pliego petitorio de regantes"))
        await s.commit()
        r = await detect(s, _llm(invento), _hdr())
        (p,) = await _propuestas(s)
        fila = await s.scalar(select(StagingCodiceDocumento))
    c = p.contenido
    assert r["propuestas"] == 1 and p.agente == "detector" and p.version_prompt == PROMPT_VERSION
    assert p.estado == EstadoPropuesta.pendiente and p.objeto_id == fila.id
    assert c["municipio_ine"] and c["municipio_ine"] != "999999"
    assert (c["fuente"], c["nur"], c["cite"]) == ("codice2", "N1", "CITE-1")
    assert c["deteccion"]["puntos"][0]["texto"] == "Construir la represa"
    assert c["con_texto_hdr"] is True and c["revision"] == []
    assert fila.evaluacion["tipo"] == "pliego" and fila.evaluacion["tokens"] == 120


async def test_without_hdr_text_flags_it():
    async with SessionLocal() as s:
        s.add(_doc(1, "N1", "Pliego petitorio"))
        await s.commit()
        await detect(s, _llm(PLIEGO), _hdr(""))
        (p,) = await _propuestas(s)
    assert p.contenido["con_texto_hdr"] is False


async def test_invalid_output_needs_review():
    async with SessionLocal() as s:
        s.add(_doc(1, "N1", "Acuerdo con comunarios"))
        await s.commit()
        await detect(s, _llm(None), _hdr())
        (p,) = await _propuestas(s)
    assert p.estado == EstadoPropuesta.requiere_revision
    assert p.contenido["revision"] == ["salida_invalida"]


async def test_low_confidence_marks_revision():
    async with SessionLocal() as s:
        s.add(_doc(1, "N1", "Acta de reunión"))
        await s.commit()
        await detect(s, _llm(PLIEGO | {"tipo": "acta", "confianza": 0.4}), _hdr())
        (p,) = await _propuestas(s)
    assert p.estado == EstadoPropuesta.requiere_revision
    assert "confianza_baja" in p.contenido["revision"]


async def test_provider_error_leaves_row_unevaluated_and_otro_makes_no_proposal():
    async with SessionLocal() as s:
        s.add(_doc(1, "N1", "Convenio marco"))
        await s.commit()
        r = await detect(s, _llm(RuntimeError("boom")), _hdr())
        fila = await s.scalar(select(StagingCodiceDocumento))
        assert r["fallidos"] == 1 and fila.evaluacion is None
        r = await detect(s, _llm(PLIEGO | {"tipo": "otro"}), _hdr())
        await s.refresh(fila)
        assert r["propuestas"] == 0 and fila.evaluacion["tipo"] == "otro"
        assert await _propuestas(s) == []
        r = await detect(s, _llm(PLIEGO), _hdr())  # already evaluated at this version
        assert r["evaluados"] == 0


async def test_hdr_read_error_counts_as_failed():
    def roto(fuente, nur):
        raise ConnectionError("down")

    async with SessionLocal() as s:
        s.add(_doc(1, "N1", "Pliego"))
        await s.commit()
        r = await detect(s, _llm(PLIEGO), roto)
        fila = await s.scalar(select(StagingCodiceDocumento))
    assert r["fallidos"] == 1 and fila.evaluacion is None


async def test_same_hdr_yields_one_proposal():
    async with SessionLocal() as s:
        s.add(_doc(1, "N1", "Pliego petitorio"))
        s.add(_doc(2, "N1", "Reiteración de pliego"))
        s.add(_doc(3, "N1", "Pliego petitorio", fuente="codice_emapa"))  # other source
        await s.commit()
        r = await detect(s, _llm(PLIEGO), _hdr())
        props = await _propuestas(s)
        filas = list(await s.scalars(select(StagingCodiceDocumento)))
    assert len(props) == 2 and r["propuestas"] == 2
    assert sum(bool(f.evaluacion.get("duplicado")) for f in filas) == 1


async def test_edited_document_replaces_pending_but_not_reviewed():
    async with SessionLocal() as s:
        s.add(_doc(1, "N1", "Pliego petitorio"))
        s.add(_doc(2, "N2", "Acuerdo"))
        await s.commit()
        await detect(s, _llm(PLIEGO), _hdr())
        antes = {p.contenido["nur"]: p for p in await _propuestas(s)}
        antes["N2"].estado = EstadoPropuesta.aprobada
        # a source edit resets evaluacion to SQL NULL
        await s.execute(StagingCodiceDocumento.__table__.update().values(evaluacion=null()))
        await s.commit()
        await detect(s, _llm(PLIEGO | {"titulo": "Nuevo"}), _hdr())
        despues = {p.contenido["nur"]: p for p in await _propuestas(s)}
    assert despues["N2"].id == antes["N2"].id and despues["N2"].estado == EstadoPropuesta.aprobada
    assert despues["N1"].id != antes["N1"].id
    assert despues["N1"].contenido["deteccion"]["titulo"] == "Nuevo"
    assert len(despues) == 2


async def test_contacts_reach_the_llm():  # full text (Álvaro, 2026-10-30)
    textos = []
    async with SessionLocal() as s:
        s.add(_doc(1, "N1", "Pliego, llamar al 71234567 o a juan@mail.com"))
        await s.commit()
        await detect(s, _llm(PLIEGO, textos), _hdr("Contacto 62345678 y maria@x.org. Texto."))
    assert len(textos) == 1
    assert all(x in textos[0] for x in ("71234567", "juan@mail.com", "62345678", "maria@x"))
    assert "Texto." in textos[0]


def test_schema_limits():
    with pytest.raises(ValueError):
        Deteccion.model_validate(PLIEGO | {"confianza": 1.5})


@pytest.mark.parametrize(
    "telefono",
    ["2-2123456", "7 123 4567", "(591) 2 2123456", "+591 71234567", "71234567", "a@b.com"],
)
def test_quitar_contactos_formats(telefono):
    limpio = llm.quitar_contactos(f"Llamar al {telefono} mañana, fecha 2026-03-01.")
    assert "[contacto omitido]" in limpio and "2026-03-01" in limpio
    assert not any(c.isdigit() for c in limpio.split(",")[0])


@pytest.mark.parametrize(
    "telefono",
    [
        "71 234 567",
        "71.234.567",
        "2 245 678",
        "70.000.000",
        "+59171234567",
        "59171234567",
        "00591 71234567",
    ],
)
def test_quitar_contactos_redacts_grouped_phones(telefono):
    assert "[contacto omitido]" in llm.quitar_contactos(f"Llamar al {telefono} mañana.")


@pytest.mark.parametrize(
    "monto", ["Bs 7.500.000", "Bs 6 000 000", "1.250.000.000", "Bs. 1.250.000,50", "Bs 70.000.000"]
)
def test_quitar_contactos_keeps_money_amounts(monto):
    texto = f"Se solicita {monto} para el riego, fecha 2026-03-01."
    assert llm.quitar_contactos(texto) == texto


async def test_overlapping_run_is_skipped():
    textos = []
    async with SessionLocal() as s:
        s.add(_doc(1, "N1", "Pliego petitorio"))
        await s.commit()
        async with engine.connect() as otra:
            await otra.scalar(text("SELECT pg_advisory_lock(:k)"), {"k": LOCK_KEY})
            try:
                r = await detect(s, _llm(PLIEGO, textos), _hdr())
            finally:
                await otra.scalar(text("SELECT pg_advisory_unlock(:k)"), {"k": LOCK_KEY})
        assert r == {"omitido": 1} and textos == []
        assert (await detect(s, _llm(PLIEGO, textos), _hdr()))["propuestas"] == 1


async def test_batch_cap_counts_only_llm_bound_rows(monkeypatch):
    monkeypatch.setattr(settings, "detector_lote", 2)
    async with SessionLocal() as s:
        s.add(_doc(1, "N1", "Solicitud de vacaciones"))
        # the newest by date wins, not the highest source id
        for i, dia in ((2, 10), (3, 1), (4, 5)):
            s.add(_doc(i, f"N{i}", "Pliego petitorio", fecha=f"2026-03-{dia:02d} 10:00:00"))
        s.add(_doc(5, "N5", "Pedido de material"))
        await s.commit()
        r = await detect(s, _llm(PLIEGO), _hdr())
        assert (r["filtrados"], r["evaluados"]) == (2, 2)
        sin = await s.scalar(
            select(func.count())
            .select_from(StagingCodiceDocumento)
            .where(StagingCodiceDocumento.evaluacion.is_(None))
        )
        assert sin == 1  # one matching row waits for the next run
        espera = await s.scalar(
            select(StagingCodiceDocumento.id_fuente).where(
                StagingCodiceDocumento.evaluacion.is_(None)
            )
        )
        assert espera == "3"  # the two newest documents (2 and 4) went first
        r = await detect(s, _llm(PLIEGO), _hdr())
        assert (r["filtrados"], r["evaluados"]) == (0, 1)


async def test_edit_that_loses_keywords_drops_pending_proposal_only():
    async with SessionLocal() as s:
        s.add(_doc(1, "N1", "Pliego petitorio"))
        s.add(_doc(2, "N2", "Acuerdo"))
        await s.commit()
        await detect(s, _llm(PLIEGO), _hdr())
        props = {p.contenido["nur"]: p for p in await _propuestas(s)}
        props["N2"].estado = EstadoPropuesta.aprobada
        for f in await s.scalars(select(StagingCodiceDocumento)):
            f.payload = f.payload | {"referencia": "Solicitud de vacaciones"}
        await s.execute(StagingCodiceDocumento.__table__.update().values(evaluacion=null()))
        await s.commit()
        await detect(s, _llm(PLIEGO), _hdr())
        quedan = await _propuestas(s)
    assert [p.contenido["nur"] for p in quedan] == ["N2"]


async def test_document_without_nur_is_marked_without_the_llm():
    textos = []
    async with SessionLocal() as s:
        s.add(_doc(1, None, "Pliego petitorio"))
        await s.commit()
        r = await detect(s, _llm(PLIEGO, textos), _hdr())
        fila = await s.scalar(select(StagingCodiceDocumento))
        assert textos == [] and r["propuestas"] == 0
        assert fila.evaluacion == {"version": PROMPT_VERSION, "tipo": "otro", "motivo": "sin_hdr"}


async def test_filtered_rows_do_not_write_one_audit_row_each(monkeypatch):
    monkeypatch.setattr("app.agents.detector.agent.CHUNK", 10)
    async with SessionLocal() as s:
        for i in range(25):
            s.add(_doc(i + 100, f"F{i}", "Solicitud de vacaciones"))
        s.add(_doc(1, "N1", "Pliego petitorio"))
        await s.commit()
        antes = await s.scalar(
            select(func.count())
            .select_from(Auditoria)
            .where(Auditoria.objeto_tipo == "staging_codice_documento")
        )
        r = await detect(s, _llm(PLIEGO), _hdr())
        despues = await s.scalar(
            select(func.count())
            .select_from(Auditoria)
            .where(Auditoria.objeto_tipo == "staging_codice_documento")
        )
        sin = await s.scalar(
            select(func.count())
            .select_from(StagingCodiceDocumento)
            .where(StagingCodiceDocumento.evaluacion.is_(None))
        )
    assert r["filtrados"] == 25 and sin == 0
    assert despues - antes <= 3 + 1  # 3 chunks of filtered rows + the one LLM row


async def test_poison_row_stops_retrying_after_three_failures():
    async def veneno(sistema, texto, esquema, *, contexto=None):
        if "veneno" in texto:
            raise RuntimeError("boom")
        return llm.Resultado(esquema.model_validate(PLIEGO), 1, 10)

    async with SessionLocal() as s:
        s.add(_doc(1, "N1", "Pliego veneno"))
        await s.commit()
        fila = await s.scalar(select(StagingCodiceDocumento))
        for n in (1, 2, 3):
            s.add(_doc(10 + n, f"G{n}", "Pliego petitorio"))  # a success each run: not an outage
            await s.commit()
            r = await detect(s, veneno, _hdr())
            await s.refresh(fila)
            assert r["fallidos"] == 1
        assert fila.evaluacion == {"version": PROMPT_VERSION, "tipo": "fallido", "fallos": 3}
        r = await detect(s, veneno, _hdr())
        assert r["fallidos"] == 0 and r["evaluados"] == 0


async def test_outage_does_not_count_failures_but_a_poison_row_does():
    async with SessionLocal() as s:
        s.add(_doc(1, "N1", "Pliego petitorio"))
        await s.commit()
        fila = await s.scalar(select(StagingCodiceDocumento))
        for _ in range(4):  # every row fails: an outage, not a poison row
            await detect(s, _llm(RuntimeError("down")), _hdr())
        await s.refresh(fila)
        assert fila.evaluacion is None
        s.add(_doc(2, "N2", "Pliego petitorio segundo"))
        await s.commit()

        async def mixto(sistema, texto, esquema, *, contexto=None):
            if "segundo" in texto:
                raise RuntimeError("poison")
            return llm.Resultado(esquema.model_validate(PLIEGO), 1, 10)

        # doc 1 succeeds, doc 2 fails alongside a success: the failure counts
        await detect(s, mixto, _hdr())
        poison = await s.scalar(
            select(StagingCodiceDocumento).where(StagingCodiceDocumento.id_fuente == "2")
        )
        assert poison.evaluacion == {"fallos": 1}


async def test_transient_error_in_a_partial_outage_does_not_count():
    async def parcial(sistema, texto, esquema, *, contexto=None):
        if "lenta" in texto:
            raise TimeoutError("slow")
        return llm.Resultado(esquema.model_validate(PLIEGO), 1, 10)

    async with SessionLocal() as s:
        s.add(_doc(1, "N1", "Pliego lenta"))
        s.add(_doc(2, "N2", "Pliego petitorio"))
        await s.commit()
        r = await detect(s, parcial, _hdr())
        fila = await s.scalar(
            select(StagingCodiceDocumento).where(StagingCodiceDocumento.id_fuente == "1")
        )
    assert r["fallidos"] == 1 and fila.evaluacion is None


async def test_run_uses_the_database_filter_list():
    from app.models.aprendizaje import Configuracion

    async with SessionLocal() as s:
        s.add(_doc(1, "N1", "Solicitud de vacaciones"))
        s.add(_doc(2, "N2", "Pliego petitorio"))
        s.add(Configuracion(clave="detector_palabras", valor="vacaciones"))
        await s.commit()
        try:
            r = await detect(s, _llm(PLIEGO), _hdr())
        finally:
            await s.execute(delete(Configuracion).where(Configuracion.clave == "detector_palabras"))
            await s.commit()
    assert r["filtrados"] == 1  # only "vacaciones" passes; the pliego is out


async def test_only_the_mesa_de_entrada_offices_reach_the_llm(monkeypatch):
    """Pliegos always enter through ventanilla única (Álvaro, 2026-11-01): with
    codice_oficinas_ingreso set, documents received by any other office never reach the LLM."""
    monkeypatch.setattr("app.core.config.settings.codice_oficinas_ingreso", "99")
    textos = []
    async with SessionLocal() as s:
        otra = _doc(1, "N1", "Pliego petitorio de regantes")
        otra.payload = {**otra.payload, "id_oficina": 683}
        ventanilla = _doc(2, "N2", "Pliego petitorio de regantes")
        ventanilla.payload = {**ventanilla.payload, "id_oficina": 99}
        s.add_all([otra, ventanilla])
        await s.commit()
        r = await detect(s, _llm(PLIEGO, textos), _hdr())
        filas = {
            f.id_fuente: f
            for f in await s.scalars(
                select(StagingCodiceDocumento).execution_options(populate_existing=True)
            )
        }
    assert len(textos) == 1 and r["filtrados"] == 1 and r["evaluados"] == 1
    assert filas["1"].evaluacion == {
        "version": PROMPT_VERSION,
        "tipo": "otro",
        "filtro": "otra_oficina",
    }
    assert filas["2"].evaluacion["tipo"] == "pliego"


async def test_without_entry_offices_every_office_is_read(monkeypatch):
    monkeypatch.setattr("app.core.config.settings.codice_oficinas_ingreso", "")
    textos = []
    async with SessionLocal() as s:
        doc = _doc(1, "N1", "Pliego petitorio de regantes")
        doc.payload = {**doc.payload, "id_oficina": 683}
        s.add(doc)
        await s.commit()
        r = await detect(s, _llm(PLIEGO, textos), _hdr())
    assert len(textos) == 1 and r["filtrados"] == 0


def test_message_carries_person_and_window_note():
    from app.agents.detector.agent import mensaje_y_telefonos

    m, _ = mensaje_y_telefonos(
        {"referencia": "r", "persona_remitente": "Juan P.", "nota_ventanilla": "trae 3 fojas"}, ""
    )
    assert "Persona remitente: Juan P." in m and "Nota de ventanilla: trae 3 fojas" in m
    m, _ = mensaje_y_telefonos({"referencia": "r"}, "")
    assert "Persona remitente" not in m and "Nota de ventanilla" not in m  # v1 unchanged


async def test_ingreso_filter_skips_v2_rows(monkeypatch):
    monkeypatch.setattr("app.core.config.settings.codice_oficinas_ingreso", "99")
    textos = []
    async with SessionLocal() as s:
        doc = _doc(1, "N1", "Pliego petitorio de regantes")
        doc.archivo = "codice_v2"
        doc.payload = {**doc.payload, "id_oficina": 1}
        s.add(doc)
        await s.commit()
        await detect(s, _llm(PLIEGO, textos), _hdr())
        fila = await s.scalar(
            select(StagingCodiceDocumento).execution_options(populate_existing=True)
        )
    assert len(textos) == 1 and fila.evaluacion.get("filtro") != "otra_oficina"
