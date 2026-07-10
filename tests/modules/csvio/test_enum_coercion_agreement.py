"""The Validate step and the import must agree about enum values.

If the preview says a row is clean but the import quietly rewrites its status,
the user is misled. Both sides now share `coerce_enum` and the same tables.
"""

from __future__ import annotations

import pytest
from app.core.csv_enums import LEAD_STATUS_SYNONYMS, coerce_enum
from app.modules.csvio.validation import validate_rows
from app.modules.lead.schemas import VALID_STATUSES

_MAPPINGS = [
    {"column": "first", "target": "first_name"},
    {"column": "last", "target": "last_name"},
    {"column": "email", "target": "email"},
    {"column": "status", "target": "status"},
]


def _validate(status: str):
    rows = [(1, {"first": "Ada", "last": "Lovelace", "email": "ada@x.io", "status": status})]
    return validate_rows("lead", rows, _MAPPINGS, {})


def _write_path(status: str) -> str:
    value, _recognised = coerce_enum(
        status, valid=VALID_STATUSES, default="Natural", synonyms=LEAD_STATUS_SYNONYMS
    )
    return value


@pytest.mark.parametrize("status", ["Hot", "hot", "HOT", "Hot Lead", "contacted", "new", ""])
def test_recognised_statuses_raise_no_warning(status: str) -> None:
    assert _validate(status)["issue_rows"] == 0


@pytest.mark.parametrize(
    ("status", "canonical"),
    [
        ("hot", "Hot"),
        ("HOT", "Hot"),
        ("Hot Lead", "Hot"),
        ("contacted", "Warm"),
        ("new", "Natural"),
    ],
)
def test_the_value_the_import_writes_is_a_valid_status(status: str, canonical: str) -> None:
    assert _write_path(status) == canonical
    assert _write_path(status) in VALID_STATUSES


def test_an_unknown_status_still_warns() -> None:
    result = _validate("Sizzling")
    assert result["issue_rows"] == 1
    error = result["issues"][0]["errors"][0]
    assert error["field"] == "status"
    assert error["severity"] == "warning"
    assert "Natural" in error["message"]


def test_the_warning_and_the_write_path_agree_on_the_fallback() -> None:
    """The preview names the default; the import must actually use it."""
    result = _validate("Sizzling")
    assert "Natural" in result["issues"][0]["errors"][0]["message"]
    assert _write_path("Sizzling") == "Natural"
