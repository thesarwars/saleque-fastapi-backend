"""Unit tests — enum coercion for CSV import.

The bug this closes: an exact, case-sensitive membership test meant a column of
`hot` / `HOT` / `Hot Lead` matched nothing and every row silently took the
default status.
"""

from __future__ import annotations

import pytest
from app.core.csv_enums import (
    DEAL_PRIORITY_SYNONYMS,
    LEAD_STATUS_SYNONYMS,
    coerce_enum,
)

LEAD_STATUSES = {"Qualified", "Hot", "Warm", "Natural", "Cold"}


def _lead(raw):
    return coerce_enum(raw, valid=LEAD_STATUSES, default="Natural", synonyms=LEAD_STATUS_SYNONYMS)


def test_exact_value_passes_through() -> None:
    assert _lead("Hot") == ("Hot", True)


@pytest.mark.parametrize("raw", ["hot", "HOT", "hOt", " Hot "])
def test_case_and_whitespace_are_ignored(raw: str) -> None:
    assert _lead(raw) == ("Hot", True)


@pytest.mark.parametrize(
    ("raw", "want"),
    [
        ("new", "Natural"),
        ("open", "Natural"),
        ("contacted", "Warm"),
        ("in progress", "Warm"),
        ("Hot Lead", "Hot"),
        ("hot_lead", "Hot"),
        ("hot-lead", "Hot"),
        ("unqualified", "Cold"),
        ("sales qualified", "Qualified"),
    ],
)
def test_synonyms_map_to_canonical_values(raw: str, want: str) -> None:
    assert _lead(raw) == (want, True)


def test_blank_takes_the_default_without_complaint() -> None:
    """An empty cell is not a mistake; it just means 'unset'."""
    assert _lead("") == ("Natural", True)
    assert _lead("   ") == ("Natural", True)
    assert _lead(None) == ("Natural", True)


def test_an_unknown_value_falls_back_and_is_reported() -> None:
    value, recognised = _lead("Sizzling")
    assert value == "Natural"
    assert recognised is False


def test_a_synonym_pointing_outside_the_enum_is_not_trusted() -> None:
    """Guards a typo in the synonym table itself."""
    value, recognised = coerce_enum(
        "weird", valid={"A", "B"}, default="A", synonyms={"weird": "NotInEnum"}
    )
    assert value == "A"
    assert recognised is False


def _priority(raw):
    return coerce_enum(
        raw, valid={"High", "Medium", "Low"}, default="Medium", synonyms=DEAL_PRIORITY_SYNONYMS
    )


def test_deal_priority_synonyms() -> None:
    assert _priority("urgent") == ("High", True)
    assert _priority("p3") == ("Low", True)
    assert _priority("whatever") == ("Medium", False)


def test_no_synonym_table_still_matches_case_insensitively() -> None:
    assert coerce_enum("seed", valid={"Seed", "Growth"}, default="Seed") == ("Seed", True)
