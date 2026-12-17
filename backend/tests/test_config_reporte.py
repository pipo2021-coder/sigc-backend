"""Review 4: the new report and consultor settings are validated when the app starts, so a
plausible wrong value says what is wrong instead of breaking the beat schedule."""

import pytest
from pydantic import ValidationError

from app.core.config import Settings


def _con(**kw) -> Settings:
    return Settings(**kw)


def test_defaults_are_valid_and_the_retry_window_follows_the_report_hour():
    s = _con()
    assert 0 <= s.reporte_urgente_hora < s.reporte_reintento_hasta_hora <= 23


def test_the_report_goes_with_its_pdf_unless_the_deployment_says_otherwise():
    # the default itself: a deployment without the variable must not send the HTML alone (B6-03)
    assert Settings.model_fields["reporte_urgente_pdf"].default is True


@pytest.mark.parametrize(
    "kw",
    [
        {"reporte_reintento_hasta_hora": 24},  # «until midnight»: crontab rejects 24
        {"reporte_urgente_hora": -1},
        {"reporte_urgente_hora": 13, "reporte_reintento_hasta_hora": 12},  # wraps every hour
        {"reporte_urgente_hora": 12, "reporte_reintento_hasta_hora": 12},  # no retry window
        {"consultor_preguntas_por_dia": -1},
        {"reporte_espera_recomendador_min": -5},
    ],
)
def test_out_of_range_values_are_refused_with_a_message(kw):
    with pytest.raises(ValidationError):
        _con(**kw)


def test_edge_values_still_load():
    s = _con(reporte_urgente_hora=0, reporte_reintento_hasta_hora=23,
             consultor_preguntas_por_dia=0, reporte_espera_recomendador_min=0)  # fmt: skip
    assert (s.reporte_urgente_hora, s.reporte_reintento_hasta_hora) == (0, 23)


def test_formato_parte_es_valido_y_default_sigue_html():
    assert _con(reporte_urgente_formato="parte").reporte_urgente_formato == "parte"
    s = _con()
    assert s.reporte_urgente_formato == "html"
    assert (
        s.reporte_parte_max_casos,
        s.reporte_parte_sostenido_dias,
        s.reporte_parte_vence_horas,
        s.reporte_parte_viene_horas,
        s.reporte_parte_detenido_dias,
    ) == (5, 7, 48, 72, 5)
    with pytest.raises(ValidationError):
        _con(reporte_parte_max_casos=0)


def test_config_accepts_tablero():
    assert _con(reporte_urgente_formato="tablero").reporte_urgente_formato == "tablero"
