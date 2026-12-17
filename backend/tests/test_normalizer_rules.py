import csv
from datetime import date
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.agents.normalizer.geo import GeoResolver
from app.agents.normalizer.orgs import (
    LiteLLMEmbedder,
    cluster_organizations,
    looks_like_person,
    sigla_explicit,
)
from app.agents.normalizer.rules import fix_text, has_mojibake, is_test_value, parse_date
from app.core.config import settings
from app.models.base import Alcance


def mojibake(text: str) -> str:
    """Reproduce the SIMAT double encoding: UTF-8 bytes read as cp1252."""
    return text.encode("utf-8").decode("cp1252")


@pytest.mark.parametrize("texto", ["COMITÉ DE REGANTES", "FEDERACIÓN ÚNICA", "Señora Niñez"])
def test_mojibake_is_repaired(texto):
    roto = mojibake(texto)
    assert has_mojibake(roto)
    assert fix_text(roto) == texto
    assert not has_mojibake(texto)


def test_spec_mojibake_sample():
    assert fix_text("COMITÃ©") == "COMITé"


@pytest.mark.parametrize(
    ("valor", "esperado"),
    [
        ("0000-00-00", (None, "fecha_cero")),
        ("0000-00-00 00:00:00", (None, "fecha_cero")),
        ("1995-03-01", (None, "fecha_anterior_2000")),
        ("2024-03-15", (date(2024, 3, 15), None)),
        ("15/03/2024", (date(2024, 3, 15), None)),
        ("2024-03-15 10:30:00", (date(2024, 3, 15), None)),
        ("ayer", (None, "fecha_ilegible")),
    ],
)
def test_dates(valor, esperado):
    assert parse_date(valor) == esperado


@pytest.mark.parametrize("valor", ["FASDFASDFASD", "ASFD", "sdfa", " SFAD ", "JHGVHGFHG"])
def test_spec_test_values(valor):
    assert is_test_value(valor)


def test_real_words_are_not_test_values():
    assert not is_test_value("SALA") and not is_test_value("BLOQUEO")


@pytest.fixture(scope="module")
def geo():
    path = Path(settings.catalogs_dir) / "municipios.csv"
    with path.open(encoding="utf-8") as f:
        rows = [(r["codigo_ine"], r["nombre"], r["departamento"]) for r in csv.DictReader(f)]
    return GeoResolver(rows, settings.normalizer_geo_threshold)


def test_municipality_resolved_against_ine_catalog(geo):
    m = geo.resolve("LA PAZ", "LA PAZ")
    assert m.municipio_ine == "020101" and m.alcance == Alcance.municipal
    assert geo.resolve("POTOSI", "UYUNI").municipio_ine is not None
    assert geo.resolve("CHUQUISACA", "SUCRE").municipio_ine == "010101"


def test_todos_becomes_scope_without_municipality(geo):
    dep = geo.resolve("POTOSI", "TODOS")
    assert dep.municipio_ine is None and dep.alcance == Alcance.departamental
    assert dep.departamento == "Potosí"
    nac = geo.resolve("TODOS", "TODOS")
    assert nac.municipio_ine is None and nac.alcance == Alcance.nacional


def test_unknown_place_is_flagged_not_invented(geo):
    m = geo.resolve("ORURO", "CIUDAD QUE NO EXISTE")
    assert m.municipio_ine is None and m.problema == "municipio_no_reconocido"
    assert geo.resolve("NARNIA", "X").problema == "departamento_no_reconocido"


def test_municipality_without_department_only_when_unique(geo):
    m = geo.resolve(None, "ACHACACHI")
    assert m.municipio_ine and m.departamento == "La Paz" and m.alcance == Alcance.municipal
    assert geo.resolve("CBBA", "COLOMI").departamento == "Cochabamba"
    # "Totora" exists in more than one department: a human decides.
    assert geo.resolve(None, "TOTORA").municipio_ine is None


def test_the_usual_full_name_of_a_repeated_municipality_settles_it(geo):
    # Simulacro San Ignacio (05/11/2026): "San Ignacio" is in Santa Cruz and in Beni; the
    # document says "San Ignacio de Velasco" and names no department.
    assert geo.resolve(None, "San Ignacio de Velasco").municipio_ine == "070301"
    assert geo.resolve(None, "SAN IGNACIO DE MOXOS").municipio_ine == "080501"
    assert geo.resolve(None, "Santa Rosa de Yacuma").municipio_ine == "080303"
    # The bare name stays ambiguous.
    assert geo.resolve(None, "San Ignacio").municipio_ine is None


def test_vdadi_three_variants_become_one_organization():
    nombres = [
        "VDADI",
        "V.D.A.D.I.",
        "VICEMINISTERIO DE DESARROLLO AGROPECUARIO Y DESARROLLO INTEGRAL",
        "FEDERACION DE REGANTES DE COCHABAMBA",
    ]
    clusters = cluster_organizations(nombres, settings.normalizer_org_fuzzy_threshold)
    assert len(clusters) == 2
    vdadi = next(c for c in clusters if c.sigla == "VDADI")
    assert vdadi.nombre_normalizado.startswith("VICEMINISTERIO")
    assert len(vdadi.variantes) == 3 and vdadi.reglas == {"sigla"}


def test_spelling_variants_are_joined_by_similarity():
    clusters = cluster_organizations(
        [
            "FEDERACION DE REGANTES DE COCHABAMBA",
            "FEDERACIÓN DE REGANTES DE COCHABAMBA",
            "FEDERACION REGANTES COCHABAMBA",
        ],
        settings.normalizer_org_fuzzy_threshold,
    )
    assert len(clusters) == 1
    assert clusters[0].nombre_normalizado == "FEDERACIÓN DE REGANTES DE COCHABAMBA"


def test_embeddings_join_what_rules_miss():
    class FakeEmbedder:
        def encode(self, texts):
            return [[1.0, 0.0] if "AGUA" in t or "HIDRIC" in t else [0.0, 1.0] for t in texts]

    nombres = ["COMITE DE AGUA POTABLE DE SACABA", "COMITE DE RECURSOS HIDRICOS SACABA"]
    assert len(cluster_organizations(nombres, 92)) == 2
    assert len(cluster_organizations(nombres, 92, FakeEmbedder(), 0.9)) == 1


def test_litellm_embedder_batches_and_asks_for_1024_dimensions(monkeypatch):
    import litellm

    llamadas = []

    def fake_embedding(**kwargs):
        llamadas.append(kwargs)
        return SimpleNamespace(data=[{"embedding": [0.0] * 1024} for _ in kwargs["input"]])

    monkeypatch.setattr(litellm, "embedding", fake_embedding)
    vectores = LiteLLMEmbedder("text-embedding-3-large", 1024, "sk-test").encode(["X"] * 600)
    assert len(vectores) == 600 and len(vectores[0]) == 1024
    assert [len(c["input"]) for c in llamadas] == [512, 88]
    assert all(c["dimensions"] == 1024 and c["model"] == "text-embedding-3-large" for c in llamadas)


@pytest.mark.parametrize(
    ("nombre", "persona"),
    [
        ("JUAN PEREZ MAMANI", True),
        ("SR. CARLOS QUISPE", True),
        ("FEDERACION DE REGANTES", False),
        ("CSUTCB", False),
        ("JUNTA VECINAL VILLA FATIMA", False),
    ],
)
def test_person_detection(nombre, persona):
    assert looks_like_person(nombre) is persona


def test_uppercase_two_word_name_is_not_an_acronym():
    assert sigla_explicit("JUAN PEREZ") is None
    assert sigla_explicit("V.D.A.D.I.") == sigla_explicit("V.D.A.D.I") == "VDADI"
