import re
from datetime import datetime
from pathlib import Path

from app.core.config import settings
from app.services.simat_mapeo import (
    ESTADO_COMPROMISO,
    ESTADO_PUNTO,
    identificador,
    registros,
)

AHORA = datetime(2026, 10, 31, 12, 0, 0)


def _foto(**cambios):
    foto = {
        "codigo": "SIGC-2026-00150",
        "titulo": "Pliego de regantes",
        "estado": "activo",
        "fecha_inicio": "2026-10-01",
        "actores": {"demandantes": ["Federación de Regantes Tiquipaya"], "demandado": "VDAyA"},
        "presentado_por": None,
        "hdr": {"nur": "NUR-77", "fecha": None},
        "viceministerio": "VDAYA",
        "municipio": {"nombre": "Tiquipaya", "departamento": "Cochabamba"},
        "seguimientos": [
            {
                "id": "s1",
                "fecha": "2026-10-02",
                "fase": "manifiesta",
                "tendencia": "crece",
                "situacion": "Bloqueo",
                "fuente": "Prensa",
                "fuente_tipo": "Terreno",
                "medida_presion": "Amenaza o ultimátum",
                "origen": "ia",
            }
        ],
        "demandas": [
            {
                "id": "d1",
                "numero": 1,
                "texto": "Agua para riego",
                "estado": "pendiente",
                "plazo": "2026-12-01",
                "unidad": "VRHR",
                "simat_punto_id": None,
                "origen": "ia",
                "respuestas": [
                    {
                        "id": "r1",
                        "fecha": "2026-10-10",
                        "entidad": "VRHR",
                        "texto": "Nota 12",
                        "origen": "ia",
                    }
                ],
            }
        ],
        "acuerdos": [
            {
                "id": "a1",
                "origen": "ia",
                "fecha_firma": "2026-10-20",
                "es_cumplimiento": False,
                "compromisos": [
                    {
                        "id": "c1",
                        "origen": "ia",
                        "texto": "Perforar pozo",
                        "estado": "cumplido",
                        "fecha_limite": "2027-01-01",
                        "unidad": "VDAyA",
                        "demanda_numero": 1,
                        "respuestas": [
                            {
                                "id": "r2",
                                "fecha": "2026-10-25T10:30:00",
                                "entidad": None,
                                "texto": "Informe",
                                "origen": "ia",
                            }
                        ],
                    }
                ],
            }
        ],
    }
    foto.update(cambios)
    return foto


def _reg(foto=None):
    return registros(foto or _foto(), AHORA, 7, settings.simat_institucion_texto)


def test_pliego_with_agreement_and_phase_gives_three_records():
    assert [r.tipo for r in _reg()] == ["DEMANDA", "ACUERDO", "CONFLICTO"]


def test_principal_literals():
    p = _reg()[0].principal
    assert p["descripcion"] == (
        "Federación de Regantes Tiquipaya Demanda a VDAyA por Pliego de regantes"
    )
    assert p["activo"] == "activo"
    assert p["alarmfecha"] == "0000-00-00 00:00:00"
    assert p["institucion"] == settings.simat_institucion_texto
    assert p["detallecda"] == "SIGC-2026-00150"
    assert (p["identidad"], p["entidadsigla"]) == (4, "VDAYA")
    assert p["fecharegistro"] == "2026-10-31 12:00:00"


def test_identificador_format_and_collision():
    t = datetime(2026, 10, 3, 9, 5, 7)
    assert identificador("DEMANDA", t, set()) == "D2026103957"
    assert identificador("DEMANDA", t, {"D2026103957"}) == "D2026103958"


def test_estado_mapping():
    assert ESTADO_PUNTO == {
        "pendiente": "EN PROCESO", "en_atencion": "EN PROCESO",
        "atendida": "CONCLUIDO", "cumplida": "CONCLUIDO",
        "incumplida": "NO ATENDIDO", "rechazada": "NO ATENDIDO",
    }  # fmt: skip
    assert ESTADO_COMPROMISO == {
        "pendiente": "EN PROCESO", "en_cumplimiento": "EN PROCESO",
        "cumplido": "CONCLUIDO", "incumplido": "NO ATENDIDO",
    }  # fmt: skip


def test_no_actor_no_presentado_gives_empty_string():
    f = _foto(actores={"demandantes": [], "demandado": "VDAyA"}, presentado_por=None)
    assert _reg(f)[0].principal["Actor"] == ""
    f = _foto(actores={"demandantes": [], "demandado": "VDAyA"}, presentado_por="Juan")
    assert _reg(f)[0].principal["Actor"] == "Juan"


def test_followup_without_phase_gives_no_conflict_record():
    f = _foto()
    f["seguimientos"][0]["fase"] = None
    assert "CONFLICTO" not in [r.tipo for r in _reg(f)]


def test_children_and_links():
    dem, acu, conf = _reg()
    assert [h.tabla for h in dem.hijas] == ["demanda", "demandapunto", "demandaseguimiento"]
    d, pto, seg = (h.valores for h in dem.hijas)
    assert d["tipopresentacion"] == "HR Externa" and d["citehrfechadoc"] == "NUR-77"
    assert d["fecharecepcion"] == "2026-10-01"  # hdr date missing: case date
    assert pto["fechaplazo"] == "2026-12-01 00:00:00" and pto["puntonro"] == "1"
    assert seg["estado"] == "EN PROCESO" and seg["fechasegdem"] == "2026-10-10"
    assert dem.hijas[2].padre == "demandapunto:d1" and dem.hijas[1].padre == "principal:DEMANDA"
    assert acu.objeto_id == "a1"
    assert [h.tabla for h in acu.hijas] == ["convenio", "conveniopunto", "convenioseguimiento"]
    cs = acu.hijas[2]
    assert cs.padre == "conveniopunto:c1"
    assert cs.valores["estado"] == "CONCLUIDO" and cs.valores["fuente"] == ""
    assert cs.valores["fechasegconv"] == "2026-10-25 10:30:00"
    s = conf.hijas[0].valores
    assert (s["fase"], s["tendencia"], s["departamento"]) == ("Manifiesta", "Crece", "COCHABAMBA")
    assert (s["fuente"], s["medidaspresion"]) == ("Prensa", "Amenaza o ultimátum")
    assert s["municipio"] == "TIQUIPAYA" and s["fechaseg"] == "2026-10-02 00:00:00"


def test_contacts_blanked_and_lengths_truncated():
    f = _foto()
    f["demandas"][0]["texto"] = "Llamar al 71234567 o a juan@mail.com por agua"
    f["actores"]["demandantes"] = ["X" * 400]
    r = _reg(f)
    texto = r[0].hijas[1].valores["descripcionpto"]
    assert "71234567" not in texto and "juan@mail.com" not in texto
    assert len(r[0].principal["Actor"]) == 350


def test_nur_is_an_identifier_not_free_text():
    for nur in ("E-MDPRyA/2026-2345678", "2345678"):
        f = _foto(hdr={"nur": nur, "fecha": None})
        assert _reg(f)[0].hijas[0].valores["citehrfechadoc"] == nur


def test_identificador_chained_collisions():
    t = datetime(2026, 10, 3, 9, 5, 7)
    assert identificador("DEMANDA", t, {"D2026103957", "D2026103958"}) == "D2026103959"


def test_unknown_sigla_and_missing_numero():
    f = _foto(viceministerio="XYZ")
    f["demandas"][0]["numero"] = None
    r = _reg(f)
    assert (r[0].principal["identidad"], r[0].principal["entidadsigla"]) == (None, None)
    assert r[0].hijas[1].valores["puntonro"] == ""


def test_places_upper_without_accents():
    f = _foto(municipio={"nombre": "Villa Ñuflo", "departamento": "Potosí"})
    s = _reg(f)[2].hijas[0].valores
    assert (s["departamento"], s["municipio"]) == ("POTOSI", "VILLA NUFLO")


def test_text_columns_capped_by_bytes():
    f = _foto()
    f["demandas"][0]["texto"] = "ñ" * 40000  # 80000 bytes
    texto = _reg(f)[0].hijas[1].valores["descripcionpto"]
    assert len(texto.encode()) <= 65535


def _esquema():
    sql = (Path(__file__).parent / "fixtures" / "simat_schema.sql").read_text()
    tablas = {}
    for nombre, cuerpo in re.findall(r"CREATE TABLE `(\w+)` \((.*?)\n\)", sql, re.S):
        cols = {}
        for col, resto in re.findall(r"^\s*`(\w+)` (.*?),?$", cuerpo, re.M):
            cols[col] = "NOT NULL" in resto and "DEFAULT" not in resto
        tablas[nombre] = cols
    return tablas


def test_emitted_keys_match_schema():
    esquema = _esquema()
    for reg in _reg():
        grupos = [("principal", reg.principal)] + [(h.tabla, h.valores) for h in reg.hijas]
        for tabla, valores in grupos:
            cols = esquema[tabla]
            assert set(valores) <= set(cols), (tabla, set(valores) - set(cols))
            # ids (AUTO_INCREMENT and parent keys) are filled by the writer
            faltan = {c for c, obligatoria in cols.items() if obligatoria} - set(valores)
            faltan = {c for c in faltan if not c.startswith("id")}
            assert not faltan, (tabla, faltan)


def test_followup_source_falls_back_to_catalog_and_pressure_may_be_empty():
    f = _foto()
    f["seguimientos"][0].update(fuente=None, medida_presion=None)
    s = _reg(f)[2].hijas[0].valores
    assert (s["fuente"], s["medidaspresion"]) == ("Terreno", "")


def test_entidadsigla_is_upper_case():
    f = _foto(viceministerio="vdaya")
    p = _reg(f)[0].principal
    assert (p["identidad"], p["entidadsigla"]) == (4, "VDAYA")
