from app.api.propuestas import _resumen
from app.models import Propuesta


def _p(tipo, contenido, justificacion=None):
    return Propuesta(objeto_tipo=tipo, contenido=contenido, justificacion=justificacion)


def test_a_manual_upload_says_what_the_document_is_not_carga_manual():
    p = _p(
        "reactivacion_caso",
        {"referencia": "Carga manual"},
        "Nota del Viceministerio sobre las piletas.",
    )
    assert _resumen(p, {}) == "Nota del Viceministerio sobre las piletas."


def test_a_real_reference_is_kept():
    p = _p("reactivacion_caso", {"referencia": "NOTA VAPSB 538/2026"}, "Otra cosa")
    assert _resumen(p, {}) == "NOTA VAPSB 538/2026"


def test_a_cause_tree_shows_its_central_problem():
    p = _p("arbol_causas_caso", {"problema": "Sin riego ni agua segura."})
    assert _resumen(p, {}) == "Causas del conflicto: Sin riego ni agua segura."
