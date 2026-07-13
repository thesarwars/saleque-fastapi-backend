"""Unit tests — first_name / last_name column inference in suggest_mappings.

Header aliases cover sheets that have a header row. A headerless sheet gives
columns named A, B, C..., so the pair can only be found from the data: two
adjacent columns of single alphabetic words. Leads have no city/state field,
so an address block's columns stay unmapped and look like a name pair unless
explicitly excluded.
"""

from __future__ import annotations

from app.modules.csvio.mapping import suggest_mappings


def _targets(
    record_type: str,
    columns: list[str],
    rows: list[dict[str, str]],
    *,
    no_header: bool = False,
) -> dict[str, str]:
    proposals = suggest_mappings(record_type, columns, {}, rows, no_header=no_header)
    return {m["column"]: m["target"] for m in proposals}


def test_header_aliases_map_first_and_last_name() -> None:
    got = _targets(
        "lead",
        ["First Name", "Last Name", "Email"],
        [{"First Name": "Rick", "Last Name": "Meadows", "Email": "rick@acme.com"}],
    )
    assert got["First Name"] == "first_name"
    assert got["Last Name"] == "last_name"


def test_headerless_adjacent_columns_infer_name_pair() -> None:
    rows = [
        {"A": "21222.0", "B": "RICK", "C": "MEADOWS", "D": "261 W MARKET ST"},
        {"A": "42561.0", "B": "DAVID", "C": "KLATT", "D": "6947 COAL CREEK"},
        {"A": "93449.0", "B": "WAYNE", "C": "PFEILER", "D": "812 PALISADE AVE"},
    ]
    got = _targets("lead", ["A", "B", "C", "D"], rows, no_header=True)
    assert got["B"] == "first_name"
    assert got["C"] == "last_name"
    # The amount column is still claimed by the existing content inference.
    assert got["A"] == "deal_potential_cents"


def test_city_and_state_code_are_not_a_name_pair() -> None:
    rows = [{"C1": "HUNTINGTON", "C2": "IN"}, {"C1": "NEWCASTLE", "C2": "WA"}]
    got = _targets("lead", ["C1", "C2"], rows)
    assert got["C1"] == ""
    assert got["C2"] == ""


def test_city_and_spelled_out_state_are_not_a_name_pair() -> None:
    rows = [{"C1": "HUNTINGTON", "C2": "INDIANA"}, {"C1": "AUSTIN", "C2": "TEXAS"}]
    got = _targets("lead", ["C1", "C2"], rows)
    assert got["C1"] == ""
    assert got["C2"] == ""


def test_city_and_country_are_not_a_name_pair() -> None:
    rows = [{"C1": "HUNTINGTON", "C2": "USA"}, {"C1": "AUSTIN", "C2": "USA"}]
    got = _targets("lead", ["C1", "C2"], rows)
    assert got["C2"] == ""


def test_combined_name_column_is_not_importable_for_leads() -> None:
    """full_name is derived, not an import target — a combined column stays unmapped."""
    rows = [{"X": "Rick Meadows", "Y": "ACME"}, {"X": "David Klatt", "Y": "GLOBEX"}]
    got = _targets("lead", ["X", "Y"], rows)
    assert got["X"] == ""
    assert got["Y"] == ""


def test_explicit_first_name_header_blocks_pair_inference() -> None:
    """A mapped name field means the data-driven pair pass must stand down."""
    rows = [{"first_name": "Rick", "B": "MEADOWS", "C": "SMITH"}]
    got = _targets("lead", ["first_name", "B", "C"], rows)
    assert got["first_name"] == "first_name"
    assert got["B"] == ""
    assert got["C"] == ""


def test_name_pair_inference_does_not_apply_to_accounts() -> None:
    rows = [{"C1": "RICK", "C2": "MEADOWS"}, {"C1": "DAVID", "C2": "KLATT"}]
    got = _targets("account", ["C1", "C2"], rows)
    assert got["C1"] == ""
    assert got["C2"] == ""
