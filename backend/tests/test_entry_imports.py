"""The real entry points import in a clean interpreter.

pytest loads modules in its own order, so a circular import that only shows up when
Celery imports `app.agents.detector.tasks` first (ptest02, 10/11/2026) never fails here
unless each entry is imported alone, the way the worker, beat and API start.
"""

import subprocess
import sys

import pytest

ENTRADAS = ("app.workers.celery_app", "app.agents.detector.tasks", "app.main")


@pytest.mark.parametrize("modulo", ENTRADAS)
def test_entry_point_imports_in_a_clean_interpreter(modulo: str) -> None:
    r = subprocess.run(  # noqa: S603
        [sys.executable, "-c", f"import {modulo}"], capture_output=True, text=True, timeout=120
    )
    assert r.returncode == 0, r.stderr[-1500:]
