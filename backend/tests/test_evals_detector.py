"""evals/detector: an acta example scores each commitment's destination; no network."""

import uuid

from app.agents.detector.schema import DeteccionV3, PuntosV5
from app.models import Cargo, Entidad
from app.services.derivacion import Destinos
from tests.test_evals_riesgo_parecidos import _filas, _modulo

AGUA = Cargo(id=uuid.uuid4(), nombre="Director(a) General de Agua Potable y Saneamiento Basico")
RESIDUOS = Cargo(id=uuid.uuid4(), nombre="Director(a) General de Gestión Integral de Residuos")
GABINETE = Cargo(id=uuid.uuid4(), nombre="Jefe(a) de Gabinete")
DESTINOS = Destinos([AGUA, RESIDUOS, GABINETE], [Entidad(sigla="EPSAS", nombre="EPSAS")])


def _puntos(*destinos):
    return [{"texto": f"Compromiso {n}", **d} for n, d in enumerate(destinos, start=1)]


def test_acta_examples_check_every_commitment_destination():
    ev = _modulo("detector")
    actas = [e for e in _filas("detector") if e["id"].startswith("acta_")]
    assert {e["id"] for e in actas} == {"acta_el_alto", "acta_el_alto_escaneo"}
    clasif = next(e for e in actas if "tipo" in e["esperado"])
    escaneo = next(e for e in actas if "tipo" not in e["esperado"])
    bien = _puntos(
        {"cargo_id": str(AGUA.id), "plazo": "2026-11-30"},
        {"entidad_sigla": "epsas", "plazo": "2026-11-13"},
        {"cargo_id": str(RESIDUOS.id), "plazo": "2026-11-20"},
        {"cargo_id": str(GABINETE.id), "plazo": "2026-12-05"},
    )  # fmt: skip
    datos = DeteccionV3.model_validate(
        {"tipo": "acta", "confianza": 0.9, "justificacion": "ok", "fase": "latente",
         "puntos": bien}
    )  # fmt: skip
    assert ev._bien(clasif, datos, DESTINOS)
    assert ev._bien(escaneo, PuntosV5.model_validate({"puntos": bien, "confianza": 0.9}), DESTINOS)
    mal = [*bien[:3], {"texto": "Compromiso 4", "plazo": "2026-12-05"}]  # meeting: no destination
    datos_mal = datos.model_copy(update={"puntos": DeteccionV3.model_validate(
        {"tipo": "acta", "confianza": 0.9, "justificacion": "ok", "fase": "latente", "puntos": mal}
    ).puntos})  # fmt: skip
    assert not ev._bien(clasif, datos_mal, DESTINOS)
    # no person names or phones in the inline acta
    assert all("Mamani" not in e["hdr"] + e["escaneo"] for e in actas)


def test_the_acta_example_checks_the_relative_deadline():
    ev = _modulo("detector")
    clasif = next(e for e in _filas("detector") if e["id"] == "acta_el_alto")
    assert clasif["esperado"]["plazos"][1] == "2026-11-13"  # 15 days from signing on 29/10
    bien = _puntos(
        {"cargo_id": str(AGUA.id), "plazo": "2026-11-30"},
        {"entidad_sigla": "EPSAS", "plazo_dias": 15},
        {"cargo_id": str(RESIDUOS.id), "plazo": "2026-11-20"},
        {"cargo_id": str(GABINETE.id), "plazo": "2026-12-05"},
    )
    base = {"tipo": "acta", "confianza": 0.9, "justificacion": "ok", "fase": "latente"}
    datos = DeteccionV3.model_validate({**base, "fecha_documento": "2026-10-29", "puntos": bien})
    assert ev._bien(clasif, datos, DESTINOS)
    sin_fecha = DeteccionV3.model_validate({**base, "puntos": bien})  # piletas left undated
    assert not ev._bien(clasif, sin_fecha, DESTINOS)


def _det(**kw):
    base = {"tipo": "pliego", "confianza": 0.9, "justificacion": "ok", "fase": "latente"}
    return DeteccionV3.model_validate(base | kw)


def test_drill_examples_check_organization_place_measures_and_dropped_points():
    """Simulacro 05/11/2026: the organization and the municipality are what failed there."""
    ev = _modulo("detector")
    filas = {e["id"]: e for e in _filas("detector")}
    pucarani = filas["pliego_pucarani"]
    puntos = [{"texto": t} for t in ("Riego", "Pozos", "Río Katari", "Mesa de diálogo")] + [
        {"texto": "Asfaltado Pucarani - Batallas", "fuera_de_competencia": True},
        {"texto": "Ley del lago Titicaca", "fuera_de_competencia": True},
    ]
    medida = [{"codigo": "bloqueo", "situacion": "anunciada", "cita": "bloqueo"}]
    bien = _det(organizacion="Central Agraria Wila Qala", municipio="Pucarani",
                medidas=medida, puntos=puntos)  # fmt: skip
    assert ev._bien(pucarani, bien)
    sin_fuera = [*puntos[:4], {"texto": "Asfaltado Pucarani - Batallas"}, puntos[5]]
    assert not ev._bien(pucarani, bien.model_copy(update={"puntos": _det(puntos=sin_fuera).puntos}))
    assert not ev._bien(pucarani, bien.model_copy(update={"municipio": "Batallas"}))
    assert not ev._bien(pucarani, bien.model_copy(update={"medidas": []}))
    tarija = filas["respuesta_taller_tarija"]
    assert ev._bien(tarija, _det(tipo="respuesta", fase=None, organizacion="APROVIC"))
    assert not ev._bien(tarija, _det(tipo="otro", fase=None))
