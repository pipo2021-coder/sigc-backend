"""Deterministic, per-field normalization rules. No LLM involved."""

import re
import unicodedata
from datetime import date, datetime

import ftfy

from app.agents.normalizer import config

_DATE_FORMATS = ("%Y-%m-%d", "%Y-%m-%d %H:%M:%S", "%d/%m/%Y", "%d/%m/%Y %H:%M:%S", "%d-%m-%Y")


def canon(text: str) -> str:
    """Uppercase, no accents, no punctuation, single spaces: for matching only."""
    text = unicodedata.normalize("NFKD", text)
    text = "".join(c for c in text if not unicodedata.combining(c))
    text = re.sub(r"[^\w\s]", " ", text.upper())
    return re.sub(r"\s+", " ", text).strip()


def fix_text(value: str) -> str:
    """Repair double-encoded UTF-8 ("COMITÃ©" -> "COMITé") and tidy whitespace."""
    return re.sub(r"\s+", " ", ftfy.fix_text(value)).strip()


def has_mojibake(value: str) -> bool:
    return ftfy.fix_text(value) != value


def is_test_value(value: str) -> bool:
    return value.strip().upper() in config.TEST_VALUES


def is_date_field(field: str) -> bool:
    field = field.lower()
    return "fecha" in field or "plazo" in field


def parse_date(value) -> tuple[date | None, str | None]:
    """Return (date, problem). Problem is None when the value is a valid date."""
    if value in (None, ""):
        return None, None
    text = str(value).strip()
    if text.startswith("0000-00-00"):
        return None, "fecha_cero"
    for fmt in _DATE_FORMATS:
        try:
            parsed = datetime.strptime(text, fmt).date()
            break
        except ValueError:
            continue
    else:
        return None, "fecha_ilegible"
    if parsed.year < config.MIN_YEAR:
        return None, "fecha_anterior_2000"
    return parsed, None


def map_catalog(value: str, catalog: dict[str, str]) -> str | None:
    """Exact match of a free-text value against a closed catalog {canon(name|code): code}."""
    return catalog.get(canon(value))
