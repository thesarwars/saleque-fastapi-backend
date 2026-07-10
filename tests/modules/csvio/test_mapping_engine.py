"""Unit tests — the two-phase mapping engine.

Phase 1 matches the normalised header (exact / whole-word contains / fuzzy).
Phase 2 reads the sample values, and is always `low` confidence because the
header gave no signal at all.

Covers the false-positive guards that make the difference between a helpful
suggestion and a silently wrong import: `company phone`, a generic URL, a
low-cardinality column that is not a status, and an address `State` column.
"""

from __future__ import annotations

import pytest
from app.modules.csvio.mapping import (
    Confidence,
    _jaro_winkler,
    normalize_header,
    suggest_mappings,
)


def _propose(columns, rows=None, record_type="lead", cf_labels=None, no_header=False):
    return suggest_mappings(record_type, columns, cf_labels or {}, rows, no_header=no_header)


def _one(column, rows=None, record_type="lead", no_header=False):
    """(target, confidence) for a single-column proposal."""
    p = _propose([column], rows, record_type, no_header=no_header)[0]
    return p["target"], p["confidence"]


def _targets(columns, rows=None, record_type="lead", no_header=False):
    return {
        p["column"]: p["target"]
        for p in _propose(columns, rows, record_type, no_header=no_header)
    }


def _headerless(column, rows=None, record_type="lead"):
    """Values-only inference: the weaker content patterns are in play."""
    return _one(column, rows, record_type, no_header=True)


# ---------------------------------------------------------------------------
# Normalisation
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("raw", "want"),
    [
        ("First_Name*", "first name"),
        ("FIRST-NAME", "first name"),
        ("first.name", "first name"),
        ("First Name (required)", "first name"),
        ("  Email : ", "email"),
        ('"Company Name"', "company name"),
        ("e-mail", "e mail"),
        ("﻿Email", "email"),
        ("", ""),
    ],
)
def test_normalize_header(raw: str, want: str) -> None:
    assert normalize_header(raw) == want


# ---------------------------------------------------------------------------
# Phase 1 — 20+ header variants
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("header", "field"),
    [
        # exact, across punctuation styles
        ("first_name", "first_name"),
        ("First Name", "first_name"),
        ("fname", "first_name"),
        ("Given Name", "first_name"),
        ("forename", "first_name"),
        ("last_name", "last_name"),
        ("surname", "last_name"),
        ("Family Name", "last_name"),
        ("e-mail", "email"),
        ("Email Address", "email"),
        ("email id", "email"),
        ("Phone Number", "phone"),
        ("mobile", "phone"),
        ("whatsapp", "phone"),
        ("Company", "company_name"),
        ("organisation", "company_name"),
        ("employer", "company_name"),
        ("Job Title", "title"),
        ("designation", "title"),
        ("LinkedIn URL", "linkedin_url"),
        ("li profile", "linkedin_url"),
        ("Lead Source", "source"),
        ("utm source", "source"),
        ("Deal Value", "deal_potential_cents"),
        ("budget", "deal_potential_cents"),
        ("expected revenue", "deal_potential_cents"),
        ("Next Step", "next_action"),
        ("follow-up", "next_action"),
        ("remarks", "notes"),
        ("currency code", "currency"),
        ("Lead Status", "status"),
        ("work email", "email"),
        ("contact number", "phone"),
    ],
)
def test_exact_header_aliases(header: str, field: str) -> None:
    target, confidence = _one(header)
    assert target == field
    assert confidence == Confidence.EXACT


@pytest.mark.parametrize(
    ("header", "field"),
    [
        ("customer email address", "email"),
        ("primary phone number", "phone"),
        ("current job title", "title"),
        ("employee last name", "last_name"),
    ],
)
def test_whole_word_containment_is_high_confidence(header: str, field: str) -> None:
    target, confidence = _one(header)
    assert target == field
    assert confidence == Confidence.HIGH


@pytest.mark.parametrize(
    ("header", "field"),
    [("emial", "email"), ("phnoe", "phone"), ("compnay", "company_name"), ("lastnme", "last_name")],
)
def test_typos_match_fuzzily_at_medium_confidence(header: str, field: str) -> None:
    target, confidence = _one(header)
    assert target == field
    assert confidence == Confidence.MEDIUM


def test_jaro_winkler_scores_transpositions_kindly() -> None:
    """Levenshtein charges a swap as two edits; Jaro-Winkler as roughly one."""
    assert _jaro_winkler("emial", "email") > 0.9
    assert _jaro_winkler("phnoe", "phone") > 0.9
    assert _jaro_winkler("email", "phone") < 0.85


def test_an_unrecognisable_header_is_unmapped_not_guessed() -> None:
    assert _one("internal ref code xyz") == ("", Confidence.UNMAPPED)


def test_a_short_header_is_not_fuzzy_matched() -> None:
    """Below four characters a typo is indistinguishable from another word."""
    target, _confidence = _one("id")
    assert target == ""


# ---------------------------------------------------------------------------
# Phase 1 — false-positive guards
# ---------------------------------------------------------------------------


def test_company_phone_is_a_phone_not_a_company() -> None:
    """A header reads `<qualifier> <field>`, so only a trailing alias counts.

    Taking the longest alias anywhere in the header would map this to
    company_name.
    """
    assert _one("company phone") == ("phone", Confidence.HIGH)


@pytest.mark.parametrize("header", ["last counted", "last updated", "first seen"])
def test_a_leading_alias_does_not_claim_the_header(header: str) -> None:
    """`last counted` is a date, not a surname — the alias must trail.

    Bare aliases like `first` and `last` are what make this dangerous.
    """
    target, _c = _one(header)
    assert target == ""


def test_an_alias_must_be_a_whole_word_at_the_end() -> None:
    assert _one("workemail")[0] == ""


def test_state_column_does_not_become_lead_status() -> None:
    """Address exports carry a State column.

    Dropping `state` from the status aliases is not enough: it is one
    substitution from `stage`, so the fuzzy pass claimed it anyway. Real words
    that merely resemble a field name are stop-listed out of fuzzy matching.
    """
    assert _one("State") == ("", Confidence.UNMAPPED)


@pytest.mark.parametrize("header", ["city", "country", "zip code", "address", "date"])
def test_stop_listed_headers_are_never_fuzzy_matched(header: str) -> None:
    target, _c = _one(header)
    assert target == ""


def test_stop_list_does_not_block_a_record_type_that_owns_the_field() -> None:
    """Accounts genuinely have an address; only the fuzzy pass is stop-listed."""
    assert _one("address", record_type="account") == ("address", Confidence.EXACT)


def test_duplicate_headers_keep_one_and_surface_the_other() -> None:
    proposals = _propose(["Phone", "Phone"])
    assert proposals[0]["target"] == "phone"
    assert proposals[1]["target"] == ""
    assert proposals[1]["confidence"] == Confidence.UNMAPPED


def test_a_demoted_column_is_not_then_guessed_from_its_values() -> None:
    """The loser of a conflict already told us what it holds.

    A second Phone column is full of numbers like 555, which read as money —
    inferring from its values would suggest Deal Potential, plainly wrong.
    """
    rows = [{"Phone (1)": "01712345678", "Phone (2)": "555"}]
    proposals = _propose(["Phone (1)", "Phone (2)"], rows)
    assert proposals[0]["target"] == "phone"
    assert proposals[1]["target"] == ""


def test_exact_beats_fuzzy_when_two_columns_want_one_field() -> None:
    proposals = _propose(["emial", "email"])
    assert proposals[0]["target"] == ""  # demoted
    assert proposals[1]["target"] == "email"
    assert proposals[1]["confidence"] == Confidence.EXACT


def test_a_custom_field_label_matches_exactly() -> None:
    proposals = _propose(["Lead Score"], cf_labels={"cf-uuid": "Lead Score"})
    assert proposals[0]["target"] == "cf:cf-uuid"
    assert proposals[0]["confidence"] == Confidence.EXACT


def test_several_columns_may_feed_tags() -> None:
    """tags is exempt from conflict resolution; builtin fields are not."""
    proposals = _propose(["tags", "labels"])
    assert [p["target"] for p in proposals] == ["tags", "tags"]


# ---------------------------------------------------------------------------
# Phase 2 — 10+ headerless content patterns
# ---------------------------------------------------------------------------


def _rows(column: str, *values: str):
    return [{column: v} for v in values]


def test_content_email() -> None:
    assert _one("A", _rows("A", "a@x.io", "b@y.com")) == ("email", Confidence.LOW)


def test_content_phone() -> None:
    target, _c = _one("A", _rows("A", "+8801712345678", "(555) 123-4567", "555-123-4567"))
    assert target == "phone"


def test_a_parenthesised_area_code_is_a_phone() -> None:
    """The pattern demanded a leading + or digit, so (555) 123-4567 never matched."""
    assert _one("A", _rows("A", "(212) 555-1234", "(415) 555-9876"))[0] == "phone"


def test_a_phone_exported_as_an_excel_float_is_still_a_phone() -> None:
    """A spreadsheet stores numbers as floats: 2603565735.0 is a phone, not money."""
    rows = _rows("A", "2603565735.0", "4252284610.0", "9144473319.0")
    assert _headerless("A", rows)[0] == "phone"


def test_an_amount_with_cents_is_not_a_phone_beside_one() -> None:
    """Both columns are digits and a dot; only the digit count tells them apart.

    21222.00 once reached the seven-digit phone threshold by counting its
    decimal zeros.
    """
    rows = [
        {"A": "21222.00", "L": "2603565735.0"},
        {"A": "42561.00", "L": "4252284610.0"},
        {"A": "93449.00", "L": "9144473319.0"},
    ]
    assert _targets(["A", "L"], rows, no_header=True) == {
        "A": "deal_potential_cents",
        "L": "phone",
    }


def test_a_bare_seven_digit_number_is_too_ambiguous_to_be_a_phone() -> None:
    """1234567 could as easily be an amount. Formatting is what marks a phone."""
    assert _headerless("A", _rows("A", "1234567", "7654321"))[0] != "phone"


def test_a_large_amount_is_not_a_phone() -> None:
    assert _headerless("A", _rows("A", "2500000.00", "1750000.00"))[0] != "phone"


def test_content_linkedin() -> None:
    rows = _rows("A", "https://linkedin.com/in/ada", "https://www.linkedin.com/in/bob")
    assert _one("A", rows)[0] == "linkedin_url"


def test_content_generic_url_never_becomes_linkedin() -> None:
    rows = _rows("A", "https://example.com/x", "https://foo.io/y")
    assert _one("A", rows)[0] == ""  # leads have no website field


def test_content_generic_url_is_a_website_for_accounts() -> None:
    rows = _rows("A", "https://example.com", "https://foo.io")
    assert _one("A", rows, record_type="account")[0] == "website"


def test_content_money() -> None:
    rows = _rows("A", "$1,500", "2000.50", "1.500,00")
    assert _headerless("A", rows)[0] == "deal_potential_cents"


def test_a_numeric_column_is_not_guessed_at_when_the_file_has_headers() -> None:
    """A warehouse export's qty_on_hand holds numbers but is not a deal value.

    An amount is suggestive, not self-identifying, so it is only inferred when
    synthetic column labels mean the values are the only evidence there is.
    """
    rows = [{"qty_on_hand": "412"}, {"qty_on_hand": "2210"}]
    assert _one("qty_on_hand", rows)[0] == ""


def test_an_email_column_is_still_recognised_without_a_helpful_header() -> None:
    """Strong patterns identify themselves, so they need no header hint."""
    rows = [{"col_7": "a@x.io"}, {"col_7": "b@y.io"}]
    assert _one("col_7", rows)[0] == "email"


def test_content_currency_code() -> None:
    assert _one("A", _rows("A", "USD", "EUR", "BDT"))[0] == "currency"


def test_content_country_codes_are_not_currency_codes() -> None:
    """USA and GBR are three capitals but not ISO 4217."""
    assert _one("A", _rows("A", "USA", "USA", "GBR"))[0] != "currency"


def test_content_status_vocabulary() -> None:
    assert _headerless("A", _rows("A", "Hot", "Cold", "Warm", "Hot"))[0] == "status"


def test_content_low_cardinality_non_status_column_is_not_a_status() -> None:
    """Few distinct values alone must not imply status."""
    assert _headerless("A", _rows("A", "Blue", "Green", "Blue", "Red"))[0] == ""


def test_content_zip_plus_four_is_not_a_phone() -> None:
    assert _headerless("A", _rows("A", "46750-2660", "98059-3136"))[0] != "phone"


def test_content_an_iso_date_is_not_a_phone() -> None:
    """2026-01-14 is digits and dashes, and has eight of them."""
    assert _headerless("A", _rows("A", "2026-01-14", "2026-02-02"))[0] != "phone"


def test_content_dotted_date_is_not_an_amount() -> None:
    rows = _rows("A", "12.05.2024", "01.02.2023")
    assert _one("A", rows, record_type="deal")[0] != "amount_cents"


def test_content_adjacent_columns_become_a_name_pair() -> None:
    rows = [
        {"A": "RICK", "B": "MEADOWS"},
        {"A": "DAVID", "B": "KLATT"},
    ]
    proposals = _propose(["A", "B"], rows)
    assert [p["target"] for p in proposals] == ["first_name", "last_name"]
    assert all(p["confidence"] == Confidence.LOW for p in proposals)


def test_content_city_and_state_are_not_a_name_pair() -> None:
    rows = [{"A": "HUNTINGTON", "B": "INDIANA"}, {"A": "AUSTIN", "B": "TEXAS"}]
    assert _targets(["A", "B"], rows) == {"A": "", "B": ""}


def test_a_headerless_lead_sheet_end_to_end() -> None:
    rows = [
        {"A": "21222.0", "B": "RICK", "C": "MEADOWS", "D": "261 W MARKET ST", "E": "r@x.io"},
        {"A": "42561.0", "B": "DAVID", "C": "KLATT", "D": "6947 COAL CREEK", "E": "d@x.io"},
    ]
    assert _targets(["A", "B", "C", "D", "E"], rows, no_header=True) == {
        "A": "deal_potential_cents",
        "B": "first_name",
        "C": "last_name",
        "D": "",
        "E": "email",
    }


def test_a_two_decimal_amount_is_not_a_phone_number() -> None:
    """21222.00 has seven digits and only phone-legal characters."""
    rows = _rows("A", "21222.00", "42561.00", "93449.00")
    assert _headerless("A", rows)[0] == "deal_potential_cents"


def test_content_never_overrides_a_header_match() -> None:
    """The email column is claimed by its header; the second stays unmapped."""
    rows = [{"Email": "a@x.io", "B": "b@y.io"}]
    proposals = _propose(["Email", "B"], rows)
    assert proposals[0]["target"] == "email"
    assert proposals[0]["confidence"] == Confidence.EXACT
    assert proposals[1]["target"] == ""


def test_every_column_is_accounted_for() -> None:
    """Nothing is silently dropped: an ignored column comes back as unmapped."""
    proposals = _propose(["email", "who knows"])
    assert len(proposals) == 2
    assert proposals[1] == {"column": "who knows", "target": "", "confidence": Confidence.UNMAPPED}
