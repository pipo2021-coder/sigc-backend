import uuid

from app.core.db import SessionLocal
from app.models import Cargo, Entidad, Propuesta
from app.models.base import Alcance, Origen
from app.services.detalle_propuesta import armar, vista


async def _ladder(session, inst):
    jg = Cargo(nombre="Jefe(a) de Gabinete", nivel="gabinete", institucion_id=inst.id,
               activo=True, por_defecto=True)  # fmt: skip
    session.add(jg)
    await session.flush()
    vice = Cargo(nombre="Viceministro(a) de Agua", nivel="viceministerio",
                 institucion_id=inst.id, activo=True, superior_id=jg.id)  # fmt: skip
    session.add(vice)
    await session.flush()
    dire = Cargo(nombre="Director(a) General de Riego", nivel="direccion",
                 institucion_id=inst.id, activo=True, superior_id=vice.id)  # fmt: skip
    epsas = Entidad(nombre="Empresa de Agua", sigla="EPSAS", nivel=Alcance.nacional,
                    origen=Origen.manual, padre_id=inst.id, bajo_tuicion=True,
                    cargo_tutor_id=vice.id)  # fmt: skip
    session.add_all([dire, epsas])
    await session.flush()
    return jg, vice, dire


async def _inst(session):
    e = Entidad(nombre=f"Inst {uuid.uuid4().hex[:6]}", nivel=Alcance.nacional, origen=Origen.manual)
    session.add(e)
    await session.flush()
    return e


async def test_detalle_codice_con_derivacion_y_riesgo():
    async with SessionLocal() as s:
        inst = await _inst(s)
        jg, vice, dire = await _ladder(s, inst)
        p = Propuesta(
            agente="detector", objeto_tipo="caso_codice", version_prompt="prompt_v2",
            objeto_id=uuid.uuid4(), confianza=0.92, justificacion="x",
            contenido={
                "nur": "E-1/2026", "fecha": "2026-10-06 16:24:41", "fuente": "codice2",
                "deteccion": {
                    "tipo": "pliego", "organizacion": "Regantes del Valle", "confianza": 0.92,
                    "justificacion": "Anuncian bloqueo.", "departamento": "Cochabamba",
                    "municipio": "Punata",
                    "puntos": [
                        {"texto": "Canal de riego", "que_piden": "Canal de riego",
                         "cargo_id": str(dire.id)},
                        {"texto": "Agua potable", "entidad_sigla": "epsas"},
                        {"texto": "Tierras", "fuera_de_competencia": True},
                        {"texto": "Otra cosa"},
                    ],
                },
            },
        )  # fmt: skip
        d = await armar(s, p, inst.id)
        await s.rollback()

    assert d["titulo"] == "Regantes del Valle"
    assert d["lugar"] == "Punata, Cochabamba"
    assert d["subtitulo"].startswith("Pliego · CÓDICE E-1/2026 · 06/10/2026")
    p1, p2, p3, p4 = d["puntos"]
    assert p1["destino"] == {
        "tipo": "cargo", "nombre": "Director(a) General de Riego",
        "ruta": ["Viceministro(a) de Agua", "Jefe(a) de Gabinete"], "encargado": None,
    }  # fmt: skip
    # An entity under tuición: its tutor viceministerio gets the first aviso.
    assert p2["destino"]["tipo"] == "entidad" and "EPSAS" in p2["destino"]["nombre"]
    assert p2["destino"]["ruta"] == ["Viceministro(a) de Agua", "Jefe(a) de Gabinete"]
    assert p3["destino"]["tipo"] == "fuera" and p3["destino"]["ministerio"] is None
    # Not derived: it would go to the default start.
    assert p4["destino"]["tipo"] == "sin" and "Jefe(a) de Gabinete" in p4["destino"]["nombre"]
    assert d["riesgo"]["nivel"] is None  # CÓDICE proposes no phase; no similar cases either
    assert d["por_que"] == "Anuncian bloqueo."
    assert d["clasificacion"]["confianza"] == 0.92
    assert d["intervalo_texto"].endswith("días hábiles")
    assert d["similares"] == []
    # What the correction panel needs: the point's number, its current destination and choices.
    assert [x["numero"] for x in d["puntos"]] == [1, 2, 3, 4]  # CÓDICE: position
    assert p1["actual"] == {
        "cargo_id": str(dire.id), "entidad_sigla": None, "fuera": False, "ministerio": None,
    }  # fmt: skip
    assert p2["actual"]["entidad_sigla"] == "epsas" and p3["actual"]["fuera"] is True
    assert {"valor": f"cargo:{dire.id}", "nombre": "Director(a) General de Riego"} in d["destinos"]
    assert {"valor": "entidad:EPSAS", "nombre": "EPSAS — Empresa de Agua"} in d["destinos"]


async def test_detalle_simat_numero_es_el_del_punto():
    async with SessionLocal() as s:
        inst = await _inst(s)
        await _ladder(s, inst)
        p = Propuesta(
            agente="classifier", objeto_tipo="clasificacion_caso", version_prompt="prompt_v3",
            objeto_id=uuid.uuid4(), contenido={"clasificacion": {
                "tipo_origen": "pliego", "alcance": "nacional", "organizaciones": ["F"],
                "puntos": [{"numero": 8301, "que_piden": "Riego"}],
            }},
        )  # fmt: skip
        d = await armar(s, p, inst.id)
        await s.rollback()
    assert d["puntos"][0]["numero"] == 8301 and d["puntos"][0]["texto"] == "Riego"


async def test_detalle_simat_sin_puntos_usa_demandas():
    async with SessionLocal() as s:
        inst = await _inst(s)
        await _ladder(s, inst)
        p = Propuesta(
            agente="classifier", objeto_tipo="clasificacion_caso", version_prompt="prompt_v3",
            objeto_id=uuid.uuid4(), confianza=0.8, justificacion="x",
            contenido={"clasificacion": {
                "tipo_origen": "pliego", "sector": None, "fase": "confrontacion",
                "alcance": "nacional",
                "organizaciones": ["Federación X"], "demandas": ["Repoblamiento bovino"],
                "confianza": 0.8, "justificacion": "Solicitud formal.",
                "lugar_mencionado": {"departamento": "LA PAZ", "municipio": None},
            }},
        )  # fmt: skip
        d = await armar(s, p, inst.id)
        await s.rollback()
    assert d["titulo"] == "Federación X" and d["lugar"] == "LA PAZ"
    assert [x["texto"] for x in d["puntos"]] == ["Repoblamiento bovino"]
    assert d["puntos"][0]["destino"]["tipo"] == "sin"
    assert d["puntos"][0]["numero"] is None  # SIMAT demands without PUNTOS: no per-point fix
    assert d["riesgo"]["nivel"] == "alto"  # confrontación = 0.6, Alto on the rubric (B3-17)
    assert d["riesgo"]["motivos"][0].startswith("Fase")


async def test_otros_tipos_sin_detalle():
    async with SessionLocal() as s:
        p = Propuesta(agente="normalizer", objeto_tipo="organizacion", contenido={})
        assert await armar(s, p, uuid.uuid4()) is None


async def test_endpoint_devuelve_detalle(client, institucion, make_user, monkeypatch):
    from app.core.config import settings
    from tests.conftest import login

    monkeypatch.setattr(settings, "admin_institucion", institucion.nombre)  # owner of the cases
    async with SessionLocal() as s:
        p = Propuesta(
            agente="detector", objeto_tipo="caso_codice", version_prompt="prompt_v2",
            objeto_id=uuid.uuid4(), confianza=0.9, justificacion="x",
            contenido={"nur": "E-2/2026", "deteccion": {"tipo": "pliego", "organizacion": "Org Y",
                       "confianza": 0.9, "justificacion": "Por qué.",
                       "puntos": [{"texto": "Algo"}]}},
        )  # fmt: skip
        s.add(p)
        await s.commit()
    user = await make_user()
    await login(client, user.email)
    r = await client.get(f"/api/propuestas/{p.id}")
    assert r.status_code == 200, r.text
    assert r.json()["detalle"]["titulo"] == "Org Y"
    assert r.json()["detalle"]["puntos"][0]["texto"] == "Algo"


def test_vista_de_la_fila_sin_consultas():
    p = Propuesta(objeto_tipo="clasificacion_caso", contenido={"clasificacion": {
        "fase": "confrontacion", "organizaciones": ["Regantes del Valle"],
        "lugar_mencionado": {"municipio": "Punata", "departamento": "Cochabamba"}}})  # fmt: skip
    assert vista(p) == {
        "titulo": "Regantes del Valle",
        "lugar": "Punata",
        "riesgo": "alto",
    }  # B3-17
    deteccion = {"organizacion": "Comunidad X", "municipio": "Tiataco"}
    c = Propuesta(objeto_tipo="caso_codice", contenido={"deteccion": deteccion})
    assert vista(c) == {"titulo": "Comunidad X", "lugar": "Tiataco", "riesgo": None}
    assert vista(Propuesta(objeto_tipo="organizacion", contenido={})) is None


async def test_destino_con_ministerio_y_encargado():
    async with SessionLocal() as s:
        inst = await _inst(s)
        jg, vice, dire = await _ladder(s, inst)
        dire.titular_nombre, vice.titular_nombre = "Ing. Luis Mamani", "Lic. Ana Quispe"
        p = Propuesta(
            agente="detector", objeto_tipo="caso_codice", version_prompt="prompt_v3",
            objeto_id=uuid.uuid4(), contenido={"deteccion": {
                "tipo": "pliego", "organizacion": "Org", "fase": "latente",
                "faltantes": ["lugar"],
                "representante": {"nombre": "Juan Pérez", "cargo": "Ejecutivo"},
                "puntos": [
                    {"texto": "Hospital", "fuera_de_competencia": True,
                     "ministerio": "salud_deportes"},
                    {"texto": "Riego", "cargo_id": str(dire.id)},
                    {"texto": "Agua", "entidad_sigla": "EPSAS"},
                    {"texto": "Otra", "fuera_de_competencia": True},
                    {"texto": "Sin titular", "cargo_id": str(jg.id)},
                ]}, "telefonos": ["71234567"]},
        )  # fmt: skip
        d = await armar(s, p, inst.id)
        await s.rollback()
    fuera, cargo, entidad, sin_min, sin_tit = (x["destino"] for x in d["puntos"])
    assert fuera == {"tipo": "fuera", "nombre": "Ministerio de Salud y Deportes", "ruta": [],
                     "ministerio": "salud_deportes", "encargado": None}  # fmt: skip
    assert sin_min["nombre"] == "Otro ministerio (sin indicar)" and sin_min["ministerio"] is None
    assert cargo["encargado"] == "Ing. Luis Mamani"
    assert entidad["encargado"] == "Lic. Ana Quispe"  # the tutor viceministerio's titular
    assert sin_tit["encargado"] is None
    assert d["puntos"][0]["actual"]["ministerio"] == "salud_deportes"
    assert {"codigo": "salud_deportes", "nombre": "Ministerio de Salud y Deportes"} in d[
        "ministerios"
    ]
    assert d["faltantes"] == ["lugar"] and d["clasificacion"]["fase"] == "Latente"
    assert d["representante"] == {"nombre": "Juan Pérez", "cargo": "Ejecutivo",
                                  "telefonos": ["71234567"]}  # fmt: skip


async def test_representante_solo_para_analistas_y_admin(
    client, institucion, make_user, monkeypatch
):
    import json

    from app.core.config import settings
    from app.models.base import Rol
    from tests.conftest import login

    monkeypatch.setattr(settings, "admin_institucion", institucion.nombre)
    async with SessionLocal() as s:
        p = Propuesta(
            agente="detector", objeto_tipo="caso_codice", version_prompt="prompt_v3",
            objeto_id=uuid.uuid4(), confianza=0.9, justificacion="x",
            contenido={"nur": "E-3/2026", "fuente": "codice2", "telefonos": ["71234567"],
                       "deteccion": {"tipo": "pliego", "organizacion": "Org Z", "fase": "latente",
                                     "confianza": 0.9, "justificacion": "ok",
                                     "representante": {"nombre": "Juan Pérez", "cargo": None},
                                     "puntos": [{"texto": "Algo"}]}},
        )  # fmt: skip
        s.add(p)
        await s.commit()
    for rol, ve in ((Rol.autoridad, False), (Rol.admin, True), (Rol.analista, True)):
        await login(client, (await make_user(rol)).email)
        detalle = (await client.get(f"/api/propuestas/{p.id}")).json()
        lista = (await client.get("/api/propuestas", params={"tipo": "caso_codice"})).json()
        detalle, lista = (json.dumps(x, ensure_ascii=False) for x in (detalle, lista))
        for texto in (detalle, lista):
            assert ("71234567" in texto) == ve and ("Juan Pérez" in texto) == ve, (rol, texto[:200])


async def _escenario_nuevo_tipos(institucion):
    """A case with a demanding organization, a demand and a response with CITE/unit."""
    from datetime import date

    from app.models import CasoActor, Demanda, Organizacion, Respuesta
    from app.models.caso import RolActor
    from tests.test_escalamiento import _escenario

    caso, d, *_ = await _escenario(institucion)
    async with SessionLocal() as s:
        org = Organizacion(nombre_normalizado="Fejuve El Alto", alias=[], origen=Origen.manual)
        unidad = Entidad(nombre="Empresa de Agua", sigla="EPSAS", nivel=Alcance.nacional,
                         origen=Origen.manual)  # fmt: skip
        s.add_all([org, unidad])
        await s.flush()
        s.add(CasoActor(caso_id=caso.id, organizacion_id=org.id, rol=RolActor.demandante))
        r = Respuesta(demanda_id=d.id, entidad_id=unidad.id, fecha=date(2026, 10, 18),
                      cite="456/2026", origen=Origen.manual)  # fmt: skip
        s.add(r)
        await s.commit()
        dem = await s.get(Demanda, d.id)
        return caso, dem, r


async def test_contexto_competencia_trae_el_punto(institucion):
    from app.services.detalle_propuesta import contexto

    caso, d, _ = await _escenario_nuevo_tipos(institucion)
    p = Propuesta(agente="competencia", objeto_tipo="competencia_demanda", objeto_id=d.id,
                  contenido={"caso_id": str(caso.id)})  # fmt: skip
    async with SessionLocal() as s:
        c = await contexto(s, p, institucion.id)
    assert c == {"demanda": {"numero": d.numero, "texto": d.texto}}
    async with SessionLocal() as s:
        assert await contexto(s, p, uuid.uuid4()) is None  # another institution's case (rule 8)


async def test_contexto_evaluacion_trae_respuesta_y_punto(institucion):
    from app.services.detalle_propuesta import contexto

    caso, d, r = await _escenario_nuevo_tipos(institucion)
    p = Propuesta(agente="evaluador", objeto_tipo="evaluacion_respuesta", objeto_id=r.id,
                  contenido={"caso_id": str(caso.id)})  # fmt: skip
    async with SessionLocal() as s:
        c = await contexto(s, p, institucion.id)
    assert c == {"evaluacion": {"unidad": "EPSAS", "cite": "456/2026", "fecha": "2026-10-18",
                                "punto": {"numero": d.numero, "texto": d.texto},
                                "revision_previa": None}}  # fmt: skip


async def test_contexto_escalado_trae_estado_y_organizacion(institucion):
    from app.services.detalle_propuesta import contexto

    caso, *_ = await _escenario_nuevo_tipos(institucion)
    p = Propuesta(
        agente="escalamiento", objeto_tipo="escalado_caso", objeto_id=caso.id, contenido={}
    )
    async with SessionLocal() as s:
        c = await contexto(s, p, institucion.id)
    assert c == {"caso": {"estado": "acuerdo", "organizacion": "Fejuve El Alto"}}


async def test_resumenes_de_la_bandeja(institucion):
    from app.services.detalle_propuesta import resumenes

    caso, d, r = await _escenario_nuevo_tipos(institucion)
    ps = [
        Propuesta(id=uuid.uuid4(), agente="competencia", objeto_tipo="competencia_demanda",
                  objeto_id=d.id, contenido={"caso_id": str(caso.id)}),
        Propuesta(id=uuid.uuid4(), agente="evaluador", objeto_tipo="evaluacion_respuesta",
                  objeto_id=r.id, contenido={"caso_id": str(caso.id)}),
        Propuesta(id=uuid.uuid4(), agente="escalamiento", objeto_tipo="escalado_caso",
                  objeto_id=caso.id, contenido={}),
    ]  # fmt: skip
    casos = {caso.id: {"codigo": caso.codigo, "titulo": caso.titulo}}
    async with SessionLocal() as s:
        out = await resumenes(s, ps, casos, institucion.id)
        assert await resumenes(s, ps, casos, uuid.uuid4()) == {}  # another institution (rule 8)
    assert out[ps[0].id] == f"Punto {d.numero} · {d.texto}"[:160]
    assert out[ps[1].id] == f"Punto {d.numero} · {d.texto}"[:160]
    assert out[ps[2].id] == f"Pase a escalado · {caso.titulo}"


async def test_contexto_sin_caso_id_valido_no_falla(institucion):
    from app.services.detalle_propuesta import contexto

    for contenido in ({}, {"caso_id": "no-es-uuid"}):
        p = Propuesta(agente="evaluador", objeto_tipo="evaluacion_respuesta",
                      objeto_id=uuid.uuid4(), contenido=contenido)  # fmt: skip
        async with SessionLocal() as s:
            assert await contexto(s, p, institucion.id) is None


async def test_objeto_de_otro_caso_no_filtra_texto(institucion):
    """caso_id is ours but objeto_id is another institution's demand/response: nothing leaks."""
    from app.services.detalle_propuesta import contexto, resumenes

    caso, *_ = await _escenario_nuevo_tipos(institucion)
    ajena = await _inst_ajena()
    otro, d2, r2 = await _escenario_nuevo_tipos(ajena)
    ps = [
        Propuesta(id=uuid.uuid4(), agente="competencia", objeto_tipo="competencia_demanda",
                  objeto_id=d2.id, contenido={"caso_id": str(caso.id)}),
        Propuesta(id=uuid.uuid4(), agente="evaluador", objeto_tipo="evaluacion_respuesta",
                  objeto_id=r2.id, contenido={"caso_id": str(caso.id)}),
    ]  # fmt: skip
    async with SessionLocal() as s:
        for p in ps:
            assert await contexto(s, p, institucion.id) is None
        out = await resumenes(s, ps, {}, institucion.id)
    assert out[ps[0].id] == "" and out[ps[1].id] == ""
    assert d2.texto not in str(out)


async def test_contexto_con_objeto_inexistente_no_falla(institucion):
    from app.services.detalle_propuesta import contexto

    caso, *_ = await _escenario_nuevo_tipos(institucion)
    for tipo in ("competencia_demanda", "evaluacion_respuesta"):
        p = Propuesta(agente="x", objeto_tipo=tipo, objeto_id=uuid.uuid4(),
                      contenido={"caso_id": str(caso.id)})  # fmt: skip
        async with SessionLocal() as s:
            assert await contexto(s, p, institucion.id) is None


async def _inst_ajena():
    async with SessionLocal() as s:
        e = await _inst(s)
        await s.commit()
        return e


async def test_detalle_documento_fecha_y_medidas():
    medidas = [
        {"codigo": "bloqueo", "situacion": "anunciada", "cita": "bloquearemos"},
        {"codigo": "ninguna", "situacion": "anunciada", "cita": "n"},
    ]
    base = {"tipo": "pliego", "organizacion": "X", "confianza": 0.9, "justificacion": "j"}

    def _p(**det):
        return Propuesta(
            agente="detector", objeto_tipo="caso_codice", version_prompt="prompt_v5",
            objeto_id=uuid.uuid4(), contenido={"fuente": "codice2", "deteccion": {**base, **det}},
        )  # fmt: skip

    async with SessionLocal() as s:
        inst = await _inst(s)
        nuevo = await armar(s, _p(fecha_documento="2026-10-27", medidas=medidas), inst.id)
        sin_nada = await armar(s, _p(fecha_documento=None, medidas=[]), inst.id)
        antiguo = await armar(s, _p(), inst.id)
        await s.rollback()
    assert nuevo["documento"] == {
        "fecha": "2026-10-27",
        "medidas": [
            {"nombre": "Bloqueo de vías", "situacion": "anunciada", "cita": "bloquearemos"}
        ],
    }
    assert antiguo["documento"] is None  # no keys: made before prompt_v5
    assert sin_nada["documento"] == {"fecha": None, "medidas": []}  # v5 found neither


async def test_detalle_carga_manual_dice_carga_manual_no_codice():
    async with SessionLocal() as s:
        inst = await _inst(s)
        p = Propuesta(
            agente="detector", objeto_tipo="caso_codice", version_prompt="prompt_v2",
            objeto_id=uuid.uuid4(), confianza=0.9,
            contenido={
                "nur": None, "fecha": "2026-10-06 16:24:41", "fuente": "manual",
                "deteccion": {"tipo": "pliego", "organizacion": "Regantes", "puntos": []},
            },
        )  # fmt: skip
        d = await armar(s, p, inst.id)
        await s.rollback()
    assert "Carga manual" in d["subtitulo"] and "CÓDICE" not in d["subtitulo"]
