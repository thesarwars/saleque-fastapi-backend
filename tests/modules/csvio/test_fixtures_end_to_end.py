"""The five reference import files, parsed and mapped end to end.

Each fixture is a shape people actually upload. Together they pin the behaviour
the wizard promises: a clean file maps itself, a messy one still maps, a
headerless one falls back to the values, a title row does not become the header,
and an unrelated sheet maps nothing rather than guessing.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from app.core.csv_enums import LEAD_STATUS_SYNONYMS, coerce_enum
from app.core.csv_normalize import normalize_phone, split_tags
from app.modules.csvio.mapping import Confidence, suggest_mappings
from app.modules.csvio.parsing import parse_amount_to_cents, read_header_and_sample
from app.modules.lead.schemas import VALID_STATUSES

FIXTURES = Path(__file__).resolve().parents[2] / "fixtures" / "csv"


def _load(name: str, *, no_header: bool = False):
    content = (FIXTURES / name).read_bytes()
    columns, rows = read_header_and_sample(content, no_header=no_header)
    proposals = suggest_mappings("lead", columns, {}, rows, no_header=no_header)
    targets = {p["column"]: p["target"] for p in proposals}
    confidence = {p["column"]: p["confidence"] for p in proposals}
    return columns, rows, targets, confidence


def _mapped_fields(targets: dict[str, str]) -> set[str]:
    return {t for t in targets.values() if t}


# ---------------------------------------------------------------------------
# (a) clean file with exact headers
# ---------------------------------------------------------------------------


def test_a_clean_file_maps_every_column_confidently() -> None:
    columns, rows, targets, confidence = _load("a_clean.csv")

    assert len(rows) == 3
    assert targets["first_name"] == "first_name"
    assert targets["email"] == "email"
    assert targets["deal_potential"] == "deal_potential_cents"
    assert targets["tags"] == "tags"

    # Nothing was left for the user to fix.
    assert all(c == Confidence.EXACT for c in confidence.values()), confidence
    assert not [c for c in columns if not targets[c]]


def test_a_clean_file_round_trips_its_values() -> None:
    _c, rows, _t, _conf = _load("a_clean.csv")
    assert rows[0]["phone"] == "+8801712345678"
    assert split_tags(rows[0]["tags"]) == ["vip", "founder"]
    assert parse_amount_to_cents(rows[0]["deal_potential"]) == 15_000_000


# ---------------------------------------------------------------------------
# (b) messy synonyms, a typo, semicolons, EU money, mixed-case enums
# ---------------------------------------------------------------------------


def test_a_messy_file_still_maps_every_field() -> None:
    _columns, _rows, targets, confidence = _load("b_messy_synonyms.csv")

    assert targets["First_Name*"] == "first_name"
    assert targets["Surname"] == "last_name"
    assert targets["Mobile Number"] == "phone"
    assert targets["Employer"] == "company_name"
    assert targets["Designation"] == "title"
    assert targets["How Found"] == "source"
    assert targets["Deal Value"] == "deal_potential_cents"
    assert targets["Labels"] == "tags"
    assert targets["Remarks"] == "notes"

    # The typo is caught, but only at medium confidence — the user confirms it.
    assert targets["emial"] == "email"
    assert confidence["emial"] == Confidence.MEDIUM


def test_a_messy_file_coerces_its_values() -> None:
    _c, rows, _t, _conf = _load("b_messy_synonyms.csv")

    # Semicolon-delimited, so the columns split at all.
    assert rows[0]["First_Name*"] == "Ada"
    # EU money: 1.500,00 is fifteen hundred, not one and a half.
    assert parse_amount_to_cents(rows[0]["Deal Value"]) == 150_000
    # N/A becomes empty rather than the literal string.
    assert rows[1]["Remarks"] == ""

    for raw, canonical in (("hot", "Hot"), ("QUALIFIED", "Qualified"), ("Hot Lead", "Hot")):
        value, recognised = coerce_enum(
            raw, valid=VALID_STATUSES, default="Natural", synonyms=LEAD_STATUS_SYNONYMS
        )
        assert (value, recognised) == (canonical, True)


# ---------------------------------------------------------------------------
# (c) headerless
# ---------------------------------------------------------------------------


def test_a_headerless_file_is_mapped_from_its_values_alone() -> None:
    columns, rows, targets, confidence = _load("c_headerless.csv", no_header=True)

    assert columns[:3] == ["A", "B", "C"]
    assert len(rows) == 3
    assert targets["B"] == "first_name"
    assert targets["C"] == "last_name"
    assert targets["J"] == "email"
    assert targets["A"] == "deal_potential_cents"

    # A phone exported as an Excel float. Both this and column A are digits and
    # a dot; only the digit count tells them apart.
    assert targets["I"] == "phone"

    # The address block has nowhere to go and must not be guessed at.
    assert targets["D"] == ""  # street
    assert targets["E"] == ""  # city
    assert targets["F"] == ""  # state code
    assert targets["G"] == ""  # ZIP+4, not a phone
    assert targets["H"] == ""  # country

    # Values-only evidence is never better than low.
    for column in ("A", "B", "C", "I", "J"):
        assert confidence[column] == Confidence.LOW


def test_a_headerless_phone_normalises_once_the_float_artifact_is_gone() -> None:
    """The mapping is only half the job — the stored value must be a phone too."""
    _c, rows, _t, _conf = _load("c_headerless.csv", no_header=True)
    assert rows[0]["I"] == "2603565735.0"
    assert normalize_phone(rows[0]["I"], region="US") == "+12603565735"


# ---------------------------------------------------------------------------
# (d) header on row three, with a combined name column
# ---------------------------------------------------------------------------


def test_a_title_row_does_not_become_the_header() -> None:
    columns, rows, targets, _conf = _load("d_header_on_row_three.csv")

    assert columns == ["Full Name", "Email", "Phone"]
    assert len(rows) == 2
    assert targets["Email"] == "email"
    assert targets["Phone"] == "phone"


def test_a_combined_name_column_has_nowhere_to_go() -> None:
    """full_name is derived, so the user must split it before importing.

    Documented here because it is the visible cost of dropping full_name as an
    import target: this file maps its email and phone but not its names.
    """
    _columns, _rows, targets, _conf = _load("d_header_on_row_three.csv")
    assert targets["Full Name"] == ""
    assert "first_name" not in _mapped_fields(targets)


def test_the_excel_apostrophe_is_stripped_from_the_phone() -> None:
    _c, rows, _t, _conf = _load("d_header_on_row_three.csv")
    assert rows[0]["Phone"] == "01712345678"
    # Local format, no region: kept exactly as typed rather than guessed at.
    assert normalize_phone(rows[0]["Phone"]) == "01712345678"
    assert normalize_phone(rows[0]["Phone"], region="BD") == "+8801712345678"


# ---------------------------------------------------------------------------
# (e) an unrelated sheet
# ---------------------------------------------------------------------------


def test_an_unrelated_sheet_maps_nothing() -> None:
    """A warehouse stock export is not a lead list. Guessing would be worse."""
    columns, _rows, targets, _conf = _load("e_unrelated.csv")

    assert columns == ["sku", "warehouse", "qty_on_hand", "reorder_level", "last_counted"]
    assert _mapped_fields(targets) == set(), targets


@pytest.mark.parametrize(
    ("fixture", "no_header"),
    [
        ("a_clean.csv", False),
        ("b_messy_synonyms.csv", False),
        ("c_headerless.csv", True),
        ("d_header_on_row_three.csv", False),
        ("e_unrelated.csv", False),
    ],
)
def test_every_column_is_accounted_for(fixture: str, no_header: bool) -> None:
    """No column is silently dropped: each gets a target or an explicit unmapped."""
    columns, _rows, targets, confidence = _load(fixture, no_header=no_header)
    assert set(targets) == set(columns)
    for column in columns:
        if not targets[column]:
            assert confidence[column] == Confidence.UNMAPPED
