"""Unit tests — phone, LinkedIn and tag normalisation on import."""

from __future__ import annotations

import pytest
from app.core.csv_normalize import (
    normalize_linkedin_url,
    normalize_phone,
    region_from_locale,
    split_tags,
)

# ---------------------------------------------------------------------------
# region_from_locale
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("locale", "region"),
    [("en-US", "US"), ("en-GB", "GB"), ("en-SG", "SG"), ("en", None), ("", None), (None, None)],
)
def test_region_from_locale(locale, region) -> None:
    assert region_from_locale(locale) == region


# ---------------------------------------------------------------------------
# normalize_phone
# ---------------------------------------------------------------------------


def test_an_international_number_loses_its_formatting() -> None:
    assert normalize_phone("+880 1712-345678") == "+8801712345678"
    assert normalize_phone("+1 (650) 253-0000") == "+16502530000"


def test_a_local_number_uses_the_workspace_region() -> None:
    assert normalize_phone("(650) 253-0000", region="US") == "+16502530000"
    assert normalize_phone("01712345678", region="BD") == "+8801712345678"


def test_a_reserved_fictional_number_is_not_rewritten() -> None:
    """555 exchanges are not valid numbers, so they stay exactly as typed."""
    assert normalize_phone("(555) 234-5678", region="US") == "(555) 234-5678"


def test_a_number_invalid_for_the_region_is_left_alone() -> None:
    """A Bangladeshi number in a US workspace must not become a bogus +1."""
    assert normalize_phone("01712345678", region="US") == "01712345678"


def test_a_local_number_without_a_region_is_left_alone() -> None:
    assert normalize_phone("01712345678") == "01712345678"


def test_a_leading_plus_ignores_the_region_hint() -> None:
    assert normalize_phone("+8801712345678", region="US") == "+8801712345678"


@pytest.mark.parametrize("raw", ["", "   ", None])
def test_blank_phone_is_empty(raw) -> None:
    assert normalize_phone(raw) == ""


def test_unparseable_junk_survives_untouched() -> None:
    assert normalize_phone("call me maybe") == "call me maybe"


def test_a_leading_zero_is_preserved_when_nothing_can_be_done() -> None:
    assert normalize_phone("0171") == "0171"


def test_an_excel_float_artifact_is_dropped_before_parsing() -> None:
    """A spreadsheet exports a phone column as 2603565735.0."""
    assert normalize_phone("2603565735.0", region="US") == "+12603565735"
    assert normalize_phone("+8801712345678.0") == "+8801712345678"


def test_the_artifact_is_only_dropped_when_a_real_number_results() -> None:
    """Never invent a phone: an unparseable value keeps its original text."""
    assert normalize_phone("123.0", region="US") == "123.0"


def test_a_genuine_decimal_is_not_treated_as_an_artifact() -> None:
    assert normalize_phone("1500.50", region="US") == "1500.50"


# ---------------------------------------------------------------------------
# normalize_linkedin_url
# ---------------------------------------------------------------------------


def test_a_bare_host_gains_https() -> None:
    assert normalize_linkedin_url("linkedin.com/in/ada") == "https://linkedin.com/in/ada"


def test_an_existing_scheme_is_kept() -> None:
    assert normalize_linkedin_url("http://linkedin.com/in/ada") == "http://linkedin.com/in/ada"


def test_tracking_parameters_are_stripped() -> None:
    got = normalize_linkedin_url("https://www.linkedin.com/in/ada?trk=copy&utm_source=x")
    assert got == "https://www.linkedin.com/in/ada"


def test_a_meaningful_query_parameter_is_kept() -> None:
    """Unknown parameters may be load-bearing; only known trackers are dropped."""
    got = normalize_linkedin_url("https://linkedin.com/in/ada?locale=en_US&trk=x")
    assert got == "https://linkedin.com/in/ada?locale=en_US"


def test_a_trailing_slash_is_dropped() -> None:
    assert normalize_linkedin_url("https://linkedin.com/in/ada/") == "https://linkedin.com/in/ada"


def test_free_text_is_not_a_url() -> None:
    assert normalize_linkedin_url("ask her for it") == "ask her for it"
    assert normalize_linkedin_url("ada") == "ada"


@pytest.mark.parametrize("raw", ["", "  ", None])
def test_blank_linkedin_is_empty(raw) -> None:
    assert normalize_linkedin_url(raw) == ""


# ---------------------------------------------------------------------------
# split_tags
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "raw", ["vip,priority", "vip;priority", "vip|priority", " vip , priority "]
)
def test_tags_split_on_each_separator(raw: str) -> None:
    assert split_tags(raw) == ["vip", "priority"]


def test_tags_dedupe_case_insensitively_keeping_the_first_spelling() -> None:
    assert split_tags("VIP;vip;Priority;PRIORITY") == ["VIP", "Priority"]


def test_empty_chunks_are_dropped() -> None:
    assert split_tags("vip,,;priority,") == ["vip", "priority"]


@pytest.mark.parametrize("raw", ["", None, " , ; "])
def test_blank_tag_cell_yields_nothing(raw) -> None:
    assert split_tags(raw) == []
