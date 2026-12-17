import uuid
from datetime import UTC, datetime, timedelta

from sqlalchemy import select

from app.core.db import SessionLocal
from app.integrations.codice import FUENTE_V2, verificar_sql
from app.integrations.codice.recorrido import Paso
from app.models import CasoHdr, Demanda, Entidad, Respuesta, Seguimiento
from app.models.base import Alcance, Origen
from app.services import avances_hdr
from app.services import respuestas as svc
from app.services.etiquetas_codice import cargar_entidades
from tests.test_asignacion import _analista, _caso

FUENTE = "codice_avances"
DIA = datetime(2026, 8, 10, 17, 43)


def _of():
    return uuid.uuid4().int % 2_000_000_000


def _doc(doc_id, nur, oficina, fecha, codigo=None, referencia="x"):
    return {
        "id": doc_id, "nur": nur, "codigo": codigo or f"CITE-{doc_id}", "id_tipo": 1,
        "referencia": referencia, "id_oficina": oficina, "fecha_creacion": fecha,
    }  # fmt: skip


def _paso(i, de, a, fecha=DIA, estado=4, accion=1, texto="Su atencion", obs=""):
    return Paso(i, de, a, estado, accion, fecha, f"{obs} {texto}".strip(), texto)


def _id():
    return uuid.uuid4().int % 2_000_000_000


async def _ent(padre_id, nombre, oficina) -> Entidad:
    async with SessionLocal() as s:
        e = Entidad(
            nombre=nombre, nivel=Alcance.nacional, origen=Origen.codice, padre_id=padre_id,
            codice_fuente=FUENTE, codice_oficina_id=oficina,
        )  # fmt: skip
        s.add(e)
        await s.commit()
        return e


async def _escenario(institucion, estado="derivado"):
    """APIA-like tree: Despacho, a vice ministry, Pecuaria with its Avicultura unit, and the
    assigned unit (SENASAG) of the case's open demand."""
    of = {k: _of() for k in ("despacho", "vice", "pecuaria", "avicultura", "senasag")}
    await _ent(institucion.id, "Despacho", of["despacho"])
    vice = await _ent(institucion.id, "Viceministerio de Desarrollo Agropecuario", of["vice"])
    pecuaria = await _ent(vice.id, "Dirección General de Producción Pecuaria", of["pecuaria"])
    await _ent(pecuaria.id, "Unidad de Ganado Menor y Avicultura", of["avicultura"])
    senasag = await _ent(institucion.id, "SENASAG", of["senasag"])
    caso, demanda, _ = await _caso(institucion, estado=estado)
    nur = f"NUR-{uuid.uuid4().hex[:8]}"
    async with SessionLocal() as s:
        d = await s.get(Demanda, demanda.id)
        d.entidad_responsable_id = senasag.id
        d.asignado_at = datetime.now(UTC) - timedelta(days=90)
        s.add(CasoHdr(caso_id=caso.id, fuente=FUENTE, nur=nur, origen="manual"))
        await s.commit()
    return caso, nur, of


async def _registrar(caso, nur, docs=(), pasos=(), siglas=None):
    async with SessionLocal() as s:
        r = await avances_hdr.registrar(
            s, FUENTE, nur, [caso.id], list(docs), list(pasos), await cargar_entidades(s),
            siglas=siglas or {},
        )  # fmt: skip
        await s.commit()
        return r


async def _segs(caso_id):
    async with SessionLocal() as s:
        q = select(Seguimiento).where(Seguimiento.caso_id == caso_id)
        return list(await s.scalars(q.order_by(Seguimiento.fecha, Seguimiento.situacion)))


async def test_other_units_internal_doc_becomes_a_seguimiento(institucion):
    caso, nur, of = await _escenario(institucion)
    sin_mapa = _of()
    docs = [
        _doc(
            _id(), nur, of["avicultura"], "2026-08-19 10:00:00", codigo="NI 0127/2026",
            referencia="remisión de la solicitud APIA/APRISA, consultas al 71234567",
        ),
        _doc(_id(), nur, sin_mapa, "2026-08-20 09:00:00", codigo="NI 9"),
    ]  # fmt: skip
    r = await _registrar(caso, nur, docs, siglas={sin_mapa: "UGA"})
    assert r == {"documentos": 2, "derivaciones": 0}
    a, b = await _segs(caso.id)
    assert a.situacion == (
        "Unidad de Ganado Menor y Avicultura (Dirección General de Producción Pecuaria) emitió "
        "NI 0127/2026: remisión de la solicitud APIA/APRISA, consultas al [contacto omitido]"
    )
    assert b.situacion == "UGA emitió NI 9: x"
    assert a.origen == Origen.codice and a.fuente_tipo == "codice" and a.autor_id is None
    assert a.codice_documento_id == docs[0]["id"] and a.codice_nur == nur
    assert a.codice_fuente == FUENTE and a.codice_cite == "NI 0127/2026"
    assert str(a.fecha) == "2026-08-19" and a.calidad == "original"


async def test_assigned_units_doc_is_a_response_not_a_seguimiento(institucion):
    caso, nur, of = await _escenario(institucion)
    ahora = (datetime.now(UTC) - timedelta(hours=1)).astimezone(svc.LA_PAZ)
    viejo = ahora - timedelta(days=200)  # before the assignment: no response, still not "other"
    docs = [
        _doc(_id(), nur, of["senasag"], ahora.strftime("%Y-%m-%d %H:%M:%S")),
        _doc(_id(), nur, of["senasag"], viejo.strftime("%Y-%m-%d %H:%M:%S")),
    ]
    async with SessionLocal() as s:
        await svc.registrar_respuestas(s, FUENTE, docs)
        r = await avances_hdr.registrar(
            s, FUENTE, nur, [caso.id], docs, [], await cargar_entidades(s)
        )
        await s.commit()
        resp = await s.scalars(select(Respuesta).where(Respuesta.cite == docs[0]["codigo"]))
        assert len(resp.all()) == 1
    assert r["documentos"] == 0 and await _segs(caso.id) == []


async def test_dispatch_derivation_to_two_units_is_one_seguimiento(institucion):
    caso, nur, of = await _escenario(institucion)
    texto = "Su atencion y fines correspondientes, cel 71234567"
    pasos = [
        _paso(_id(), of["despacho"], of["vice"], texto=texto),
        _paso(_id(), of["despacho"], of["senasag"], fecha=DIA + timedelta(seconds=4), texto=texto),
        _paso(
            _id(), of["despacho"], of["senasag"], fecha="2026-08-12 11:22:50", estado=2,
            texto="Se procede a  ACEPTAR   EN SISTEMA.", obs="Recibido conforme",
        ),
    ]  # fmt: skip
    r = await _registrar(caso, nur, pasos=pasos)
    assert r == {"documentos": 0, "derivaciones": 2}
    deriva, acepta = await _segs(caso.id)
    assert deriva.situacion == (
        "Despacho derivó la hoja de ruta a Viceministerio de Desarrollo Agropecuario y a SENASAG: "
        "Su atencion y fines correspondientes, cel [contacto omitido]"
    )
    assert deriva.codice_paso_id == pasos[0].id and str(deriva.fecha) == "2026-08-10"
    assert acepta.situacion == "SENASAG aceptó la hoja de ruta"
    async with SessionLocal() as s:  # the acting unit: who derived, who accepted
        oficina = dict(
            (await s.execute(select(Entidad.id, Entidad.codice_oficina_id).where(
                Entidad.id.in_([deriva.entidad_id, acepta.entidad_id])
            ))).all()
        )  # fmt: skip
    assert oficina[deriva.entidad_id] == of["despacho"]
    assert oficina[acepta.entidad_id] == of["senasag"]
    assert acepta.codice_paso_id == pasos[2].id and str(acepta.fecha) == "2026-08-12"


async def test_sync_twice_does_not_duplicate(institucion):
    caso, nur, of = await _escenario(institucion)
    docs = [_doc(_id(), nur, of["avicultura"], "2026-08-19 10:00:00")]
    pasos = [_paso(_id(), of["despacho"], of["vice"])]
    assert await _registrar(caso, nur, docs, pasos) == {"documentos": 1, "derivaciones": 1}
    assert await _registrar(caso, nur, docs, pasos) == {"documentos": 0, "derivaciones": 0}
    assert len(await _segs(caso.id)) == 2


async def test_returns_and_mesa_de_entrada_steps_are_skipped(institucion, monkeypatch):
    caso, nur, of = await _escenario(institucion)
    mesa = _of()
    monkeypatch.setattr("app.core.config.settings.codice_oficinas_ingreso", str(mesa))
    pasos = [
        _paso(_id(), 0, 0, accion=9, texto="DEVOLUCION AUTOMATICA: x"),  # automatic return
        _paso(_id(), of["despacho"], mesa, texto="Para registro"),  # mesa de entrada
        _paso(_id(), of["despacho"], of["pecuaria"], texto="Su atencion"),  # later returned
        _paso(_id(), of["pecuaria"], of["despacho"], estado=9, texto="No es de su competencia"),
        _paso(_id(), mesa, of["despacho"], texto=",.-"),  # no useful proveído
    ]
    assert await _registrar(caso, nur, pasos=pasos) == {"documentos": 0, "derivaciones": 0}
    assert await _segs(caso.id) == []


async def test_closed_case_gets_no_avances(institucion):
    caso, nur, of = await _escenario(institucion, estado="cerrado")
    docs = [_doc(_id(), nur, of["avicultura"], "2026-08-19 10:00:00")]
    pasos = [_paso(_id(), of["despacho"], of["vice"])]
    assert await _registrar(caso, nur, docs, pasos) == {"documentos": 0, "derivaciones": 0}
    assert await _segs(caso.id) == []


class FakeCodice:
    """CÓDICE falso por tabla: documentos, recorrido (seguimiento) y siglas (oficinas)."""

    def __init__(self, docs, pasos, siglas):
        self.docs, self.pasos, self.siglas = docs, pasos, siglas

    def __call__(self, fuente):
        return self

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def cursor(self):
        return self

    def execute(self, sql, args):
        verificar_sql(sql)
        if "FROM documentos" in sql:
            self._filas = [d for d in self.docs if d["nur"] in args[:-1]]
        elif "FROM seguimiento" in sql:
            self._filas = [p for p in self.pasos if p["nur"] in args]
        else:
            self._filas = [{"id": k, "sigla": v} for k, v in self.siglas.items() if k in args]

    def fetchall(self):
        return self._filas


async def test_sync_reads_route_and_siglas_and_ficha_exposes_them(institucion, client, make_user):
    caso, nur, of = await _escenario(institucion)
    sin_mapa = _of()
    docs = [_doc(_id(), nur, of["avicultura"], "2026-08-19 10:00:00", codigo="NI 0127/2026")]
    pasos = [
        {
            "id": _id(), "nur": nur, "id_de_oficina": sin_mapa, "id_a_oficina": of["vice"],
            "estado": 4, "accion": 1, "fecha_emision": "2026-08-10 17:43:11",
            "observacion": None, "proveido": "Su atencion",
        }
    ]  # fmt: skip
    fake = FakeCodice(docs, pasos, {sin_mapa: "DESP"})
    async with SessionLocal() as s:
        r = await svc.sincronizar(s, fake)
    assert r["errores"] == {}
    textos = {x.situacion for x in await _segs(caso.id)}
    assert (
        "DESP derivó la hoja de ruta a Viceministerio de Desarrollo Agropecuario: "
        "Su atencion" in textos
    )
    await _analista(client, make_user)
    ficha = (await client.get(f"/api/casos/{caso.id}")).json()
    (doc,) = [x for x in ficha["seguimientos"] if x["codice_cite"]]
    assert doc["origen"] == "codice" and doc["codice_cite"] == "NI 0127/2026"
    assert doc["documento_id"] is None and doc["puede_subir"] is True


async def test_doc_from_a_unit_above_the_assigned_one_is_not_a_seguimiento(institucion):
    caso, nur, of = await _escenario(institucion)
    async with SessionLocal() as s:
        d = (await s.scalars(select(Demanda).where(Demanda.caso_id == caso.id))).one()
        avicultura = await s.scalar(
            select(Entidad).where(
                Entidad.codice_fuente == FUENTE, Entidad.codice_oficina_id == of["avicultura"]
            )
        )
        d.entidad_responsable_id = avicultura.id  # Pecuaria is now above the assigned unit
        await s.commit()
    docs = [_doc(_id(), nur, of["pecuaria"], "2026-08-19 10:00:00")]
    assert (await _registrar(caso, nur, docs))["documentos"] == 0
    assert await _segs(caso.id) == []


async def test_entity_under_tuicion_has_no_parent_and_missing_office_is_skipped(institucion):
    caso, nur, of = await _escenario(institucion)
    tuicion = _of()
    async with SessionLocal() as s:
        vice = await s.scalar(select(Entidad).where(Entidad.codice_oficina_id == of["vice"]))
        s.add(
            Entidad(
                nombre="EMAPA", nivel=Alcance.nacional, origen=Origen.codice, padre_id=vice.id,
                codice_fuente=FUENTE, codice_oficina_id=tuicion, bajo_tuicion=True,
            )
        )  # fmt: skip
        await s.commit()
    docs = [
        _doc(_id(), nur, tuicion, "2026-08-19 10:00:00", codigo="NE 1"),
        _doc(_id(), nur, None, "2026-08-19 10:00:00"),
    ]
    pasos = [_paso(_id(), None, of["vice"])]
    assert await _registrar(caso, nur, docs, pasos) == {"documentos": 1, "derivaciones": 0}
    (seg,) = await _segs(caso.id)
    assert seg.situacion == "EMAPA emitió NE 1: x"


async def test_failing_avances_keep_the_batch_responses(institucion, monkeypatch):
    caso, nur, of = await _escenario(institucion)
    ahora = (datetime.now(UTC) - timedelta(hours=1)).astimezone(svc.LA_PAZ)
    cite = f"CITE-{uuid.uuid4().hex[:6]}"
    docs = [_doc(_id(), nur, of["senasag"], ahora.strftime("%Y-%m-%d %H:%M:%S"), codigo=cite)]

    async def falla(*a, **k):
        raise RuntimeError("boom")

    monkeypatch.setattr(avances_hdr, "registrar", falla)
    async with SessionLocal() as s:
        r = await svc.sincronizar(s, FakeCodice(docs, [], {}))
    assert r["avances_error"] >= 1 and r["errores"] == {}
    async with SessionLocal() as s:
        assert (await s.scalars(select(Respuesta).where(Respuesta.cite == cite))).all()


async def test_derivation_without_destination_office_never_reads_none(institucion):
    caso, nur, of = await _escenario(institucion)
    pasos = [
        _paso(_id(), of["despacho"], None, texto="Su atencion"),
        _paso(_id(), of["despacho"], of["vice"], fecha=DIA + timedelta(seconds=4)),
    ]
    r = await _registrar(caso, nur, pasos=pasos)
    assert r["derivaciones"] == 1
    (s,) = await _segs(caso.id)
    assert "None" not in s.situacion


async def test_v2_units_with_only_a_v2_id_resolve_like_v1(institucion):
    async def ent(padre_id, nombre, oficina):
        async with SessionLocal() as s:
            e = Entidad(
                nombre=nombre, nivel=Alcance.nacional, origen=Origen.codice, padre_id=padre_id,
                codice_v2_oficina_id=oficina,
            )  # fmt: skip
            s.add(e)
            await s.commit()
            return e

    vice = await ent(institucion.id, "Viceministerio V2", _of())
    pecuaria = await ent(vice.id, "Dirección V2", _of())
    uga = await ent(pecuaria.id, "Unidad V2", _of())
    senasag = await ent(institucion.id, "SENASAG V2", _of())
    caso, demanda, _ = await _caso(institucion, estado="derivado")
    nur = f"NUR-{uuid.uuid4().hex[:8]}"
    async with SessionLocal() as s:
        d = await s.get(Demanda, demanda.id)
        d.entidad_responsable_id = senasag.id
        d.asignado_at = datetime.now(UTC) - timedelta(days=90)
        s.add(CasoHdr(caso_id=caso.id, fuente=FUENTE_V2, nur=nur, origen="manual"))
        await s.commit()
    async with SessionLocal() as s:
        await avances_hdr.registrar(
            s, FUENTE_V2, nur, [caso.id],
            [_doc(_id(), nur, uga.codice_v2_oficina_id, "2026-08-19 10:00:00", codigo="NI 1")],
            [], await cargar_entidades(s), siglas={},
        )  # fmt: skip
        await s.commit()
    (seg,) = await _segs(caso.id)
    assert seg.situacion == "Unidad V2 (Dirección V2) emitió NI 1: x"
