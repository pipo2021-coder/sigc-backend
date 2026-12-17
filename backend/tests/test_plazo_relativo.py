from datetime import date

from app.agents.detector.schema import DeteccionV3

BASE = {
    "tipo": "acta", "confianza": 0.9, "justificacion": "Acta.", "fase": "f",
    "fecha_documento": "2026-10-29",
}  # fmt: skip


def _plazo(**punto) -> date | None:
    d = DeteccionV3.model_validate({**BASE, "puntos": [{"texto": "Piletas", **punto}]})
    return d.puntos[0].plazo


def test_days_from_signing_become_a_date():
    # El Alto acta: "en un plazo de 15 días desde la firma" (29/10) → 13/11.
    assert _plazo(plazo_dias=15) == date(2026, 11, 13)


def test_business_days_skip_weekends():
    # 29/10/2026 is a Thursday: 5 business days → Thursday 05/11.
    assert _plazo(plazo_dias=5, plazo_habiles=True) == date(2026, 11, 5)


def test_a_written_date_wins_over_days():
    assert _plazo(plazo="2026-11-30", plazo_dias=15) == date(2026, 11, 30)


def test_no_document_date_no_deadline():
    d = DeteccionV3.model_validate(
        {**BASE, "fecha_documento": None, "puntos": [{"texto": "Piletas", "plazo_dias": 15}]}
    )
    assert d.puntos[0].plazo is None


def test_end_of_month_is_the_last_day_of_the_document_month():
    # Drill 06/11 (E18): Tarata "hasta fin de mes" left the point with no deadline.
    assert _plazo(plazo_fin_de_mes=True) == date(2026, 10, 31)
    d = DeteccionV3.model_validate(
        {**BASE, "fecha_documento": "2026-12-05",
         "puntos": [{"texto": "Piletas", "plazo_fin_de_mes": True}]}
    )  # fmt: skip
    assert d.puntos[0].plazo == date(2026, 12, 31)
    assert _plazo(plazo="2026-11-15", plazo_fin_de_mes=True) == date(2026, 11, 15)
