"""Unit tests — lenient numeric coercion for CSV import.

Covers the US/EU separator ambiguity: a spreadsheet cell may be written
``1,200.50`` or ``1.500,00``, and reading the latter US-style silently divides
the value by 1000.
"""

from __future__ import annotations

import pytest
from app.core.csv_coerce import parse_amount_to_cents, parse_int


@pytest.mark.parametrize(
    ("raw", "cents"),
    [
        # US style
        ("$1,200", 120000),
        ("1,200.50", 120050),
        ("2000.50", 200050),
        ("0.50", 50),
        ("1,234,567", 123456700),
        # EU style — the last separator is the decimal point
        ("1.500,00", 150000),
        ("1.234.567,89", 123456789),
        ("1,5", 150),
        ("1,50", 150),
        # Signs and symbols
        ("(500)", -50000),
        ("-1,200.50", -120050),
        ("৳1500", 150000),
        ("€1.500,00", 150000),
        # Unparseable
        ("", None),
        (None, None),
        ("abc", None),
        ("-", None),
        (".", None),
    ],
)
def test_parse_amount_to_cents(raw: str | None, cents: int | None) -> None:
    assert parse_amount_to_cents(raw) == cents


def test_lone_dot_stays_a_decimal_point() -> None:
    """``1.500`` is genuinely ambiguous; per-cell we keep the US reading.

    Treating it as a thousands grouper would multiply every US value by 1000.
    Resolving it properly needs whole-column context.
    """
    assert parse_amount_to_cents("1.500") == 150


def test_eu_amount_is_not_silently_divided_by_a_thousand() -> None:
    """Regression: the old currency strip dropped the comma, so 1.500,00 -> 1.50."""
    assert parse_amount_to_cents("1.500,00") != 150
    assert parse_amount_to_cents("1.500,00") == 150000


@pytest.mark.parametrize(
    ("raw", "want"),
    [("1,200", 1200), ("42", 42), ("42.9", 42), ("", None), (None, None), ("abc", None)],
)
def test_parse_int(raw: str | None, want: int | None) -> None:
    assert parse_int(raw) == want
