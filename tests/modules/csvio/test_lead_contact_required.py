"""Unit tests — a lead row needs at least one contact channel.

Name stays required (first_name/last_name/full_name are NOT NULL on `leads`);
this adds an any-of rule on top: email OR phone. Unlike the all-of name rule it
cannot ride on `_required_target_fields`.
"""

from __future__ import annotations

from app.modules.csvio.validation import validate_rows

_MAPPINGS = [
    {"column": "first", "target": "first_name"},
    {"column": "last", "target": "last_name"},
    {"column": "email", "target": "email"},
    {"column": "phone", "target": "phone"},
]


def _rows(*dicts):
    return [(i, d) for i, d in enumerate(dicts, start=1)]


def _errors(result, row_index: int = 0) -> set[str]:
    return {e["field"] for e in result["issues"][row_index]["errors"]}


def test_email_only_is_enough() -> None:
    result = validate_rows(
        "lead",
        _rows({"first": "Ada", "last": "Lovelace", "email": "ada@x.io", "phone": ""}),
        _MAPPINGS,
        {},
    )
    assert result["issue_rows"] == 0
    assert result["missing_required"] == []


def test_phone_only_is_enough() -> None:
    result = validate_rows(
        "lead",
        _rows({"first": "Ada", "last": "Lovelace", "email": "", "phone": "+8801712345678"}),
        _MAPPINGS,
        {},
    )
    assert result["issue_rows"] == 0


def test_neither_email_nor_phone_is_a_row_error() -> None:
    result = validate_rows(
        "lead",
        _rows({"first": "Ada", "last": "Lovelace", "email": "", "phone": "   "}),
        _MAPPINGS,
        {},
    )
    assert result["issue_rows"] == 1
    assert "email or phone" in _errors(result)


def test_neither_column_mapped_is_reported_globally_not_per_row() -> None:
    """Every row would fail, so it belongs in missing_required, not the row list."""
    result = validate_rows(
        "lead",
        _rows({"first": "Ada", "last": "Lovelace"}),
        [{"column": "first", "target": "first_name"}, {"column": "last", "target": "last_name"}],
        {},
    )
    assert result["missing_required"] == ["email or phone"]
    assert result["issue_rows"] == 0


def test_only_phone_mapped_and_blank_is_a_row_error() -> None:
    result = validate_rows(
        "lead",
        _rows({"first": "Ada", "last": "Lovelace", "phone": ""}),
        [
            {"column": "first", "target": "first_name"},
            {"column": "last", "target": "last_name"},
            {"column": "phone", "target": "phone"},
        ],
        {},
    )
    assert result["missing_required"] == []
    assert result["issue_rows"] == 1


def test_accounts_are_not_subject_to_the_contact_rule() -> None:
    result = validate_rows(
        "account",
        _rows({"name": "Acme"}),
        [{"column": "name", "target": "name"}],
        {},
    )
    assert result["issue_rows"] == 0
    assert result["missing_required"] == []


def test_a_bad_email_with_a_phone_present_is_only_a_warning() -> None:
    """The contact rule is satisfied by the phone; the email shape is a warning."""
    result = validate_rows(
        "lead",
        _rows({"first": "Ada", "last": "Lovelace", "email": "not-an-email", "phone": "0171"}),
        _MAPPINGS,
        {},
    )
    severities = {e["severity"] for e in result["issues"][0]["errors"]}
    assert severities == {"warning"}
