"""Unit tests — the parser's tolerance for real-world spreadsheets.

Each case here is a file that used to parse into something wrong and quiet:
a semicolon export collapsing to one column, a UTF-16 file arriving as mojibake,
a title row becoming the headers, a phone number losing its leading zero.
"""

from __future__ import annotations

import datetime as dt
import io

import openpyxl
import pytest
from app.modules.csvio.parsing import (
    clean_cell,
    decode_csv_bytes,
    first_data_sheet,
    iter_rows,
    list_sheets,
    read_header_and_sample,
    sniff_delimiter,
)


def _rows(content: bytes, **kw):
    return [row for _line, row in iter_rows(content, **kw)]


# ---------------------------------------------------------------------------
# Delimiters
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("text", "delimiter"),
    [
        ("a,b,c\n1,2,3\n", ","),
        ("a;b;c\n1;2;3\n", ";"),
        ("a\tb\tc\n1\t2\t3\n", "\t"),
        ("a|b|c\n1|2|3\n", "|"),
    ],
)
def test_sniff_delimiter(text: str, delimiter: str) -> None:
    assert sniff_delimiter(text) == delimiter


def test_a_semicolon_export_is_not_one_giant_column() -> None:
    columns, sample = read_header_and_sample(b"first_name;email\nAda;ada@x.io\n")
    assert columns == ["first_name", "email"]
    assert sample[0] == {"first_name": "Ada", "email": "ada@x.io"}


def test_a_tab_separated_file_parses() -> None:
    columns, _s = read_header_and_sample(b"first_name\temail\nAda\tada@x.io\n")
    assert columns == ["first_name", "email"]


def test_a_single_column_file_has_no_delimiter_to_find() -> None:
    columns, sample = read_header_and_sample(b"email\nada@x.io\n")
    assert columns == ["email"]
    assert sample[0]["email"] == "ada@x.io"


# ---------------------------------------------------------------------------
# Encodings
# ---------------------------------------------------------------------------


def test_utf8_with_bom() -> None:
    assert decode_csv_bytes("email\n".encode("utf-8-sig")) == "email\n"


def test_utf16_is_detected_by_its_bom() -> None:
    """UTF-16 decodes 'successfully' as latin-1, into mojibake — the BOM wins."""
    content = "first_name,email\nAda,ada@x.io\n".encode("utf-16")
    columns, sample = read_header_and_sample(content)
    assert columns == ["first_name", "email"]
    assert sample[0]["first_name"] == "Ada"


def test_latin1_is_the_last_resort() -> None:
    assert decode_csv_bytes(b"caf\xe9") == "café"


def test_unicode_and_emoji_survive() -> None:
    content = "first_name,email\nAdá 🎉,a@x.io\n".encode()
    _c, sample = read_header_and_sample(content)
    assert sample[0]["first_name"] == "Adá 🎉"


# ---------------------------------------------------------------------------
# Header row detection
# ---------------------------------------------------------------------------


def test_header_on_row_three_after_a_title_and_a_blank() -> None:
    content = b"Lead export 2026\n\nfirst_name,email\nAda,ada@x.io\n"
    columns, sample = read_header_and_sample(content)
    assert columns == ["first_name", "email"]
    assert len(sample) == 1
    assert sample[0]["first_name"] == "Ada"


def test_a_normal_file_still_uses_row_one() -> None:
    columns, _s = read_header_and_sample(b"first_name,email\nAda,ada@x.io\n")
    assert columns == ["first_name", "email"]


def test_headerless_columns_are_lettered() -> None:
    columns, sample = read_header_and_sample(b"Ada,ada@x.io\nBob,bob@x.io\n", no_header=True)
    assert columns == ["A", "B"]
    assert sample[0] == {"A": "Ada", "B": "ada@x.io"}
    assert len(sample) == 2  # the first row is data, not a header


# ---------------------------------------------------------------------------
# Columns and rows
# ---------------------------------------------------------------------------


def test_duplicate_headers_are_suffixed_not_shadowed() -> None:
    columns, sample = read_header_and_sample(b"Phone,Phone\n555,666\n")
    assert columns == ["Phone (1)", "Phone (2)"]
    assert sample[0] == {"Phone (1)": "555", "Phone (2)": "666"}


def test_unlabelled_columns_are_dropped() -> None:
    columns, sample = read_header_and_sample(b"first_name,,email\nAda,junk,ada@x.io\n")
    assert columns == ["first_name", "email"]
    assert "junk" not in sample[0].values()


def test_wholly_empty_rows_are_dropped() -> None:
    rows = _rows(b"first_name,email\nAda,ada@x.io\n,\nBob,bob@x.io\n")
    assert len(rows) == 2
    assert [r["first_name"] for r in rows] == ["Ada", "Bob"]


def test_line_numbers_start_at_one_for_the_first_data_row() -> None:
    numbered = list(iter_rows(b"first_name\nAda\nBob\n"))
    assert [n for n, _r in numbered] == [1, 2]


# ---------------------------------------------------------------------------
# Cell cleaning
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("raw", ["NULL", "null", "N/A", "n/a", "None", "-", "--", "  "])
def test_placeholder_nulls_become_empty(raw: str) -> None:
    assert clean_cell(raw) == ""


def test_excel_text_apostrophe_is_stripped_keeping_the_leading_zero() -> None:
    assert clean_cell("'01712345678") == "01712345678"


def test_zero_width_characters_are_removed() -> None:
    assert clean_cell("Ada​﻿") == "Ada"


def test_internal_whitespace_is_preserved() -> None:
    assert clean_cell("  Ada  Lovelace  ") == "Ada  Lovelace"


def test_a_date_cell_renders_as_iso_not_a_timestamp() -> None:
    assert clean_cell(dt.datetime(2024, 5, 12, 0, 0)) == "2024-05-12"
    assert clean_cell(dt.date(2024, 5, 12)) == "2024-05-12"


def test_a_real_timestamp_keeps_its_time() -> None:
    assert clean_cell(dt.datetime(2024, 5, 12, 9, 30)) == "2024-05-12 09:30:00"


def test_cleaning_applies_to_cells_not_just_headers() -> None:
    rows = _rows(b"first_name,notes\nAda,N/A\n")
    assert rows[0]["notes"] == ""


# ---------------------------------------------------------------------------
# XLSX
# ---------------------------------------------------------------------------


def _xlsx(rows: list[list], *, sheets: list[str] | None = None) -> bytes:
    wb = openpyxl.Workbook()
    if sheets:
        wb.active.title = sheets[0]
        for name in sheets[1:]:
            wb.create_sheet(name)
        ws = wb[sheets[-1]]
    else:
        ws = wb.active
    for row in rows:
        ws.append(row)
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def test_xlsx_round_trip() -> None:
    content = _xlsx([["first_name", "email"], ["Ada", "ada@x.io"]])
    columns, sample = read_header_and_sample(content, xlsx=True)
    assert columns == ["first_name", "email"]
    assert sample[0]["email"] == "ada@x.io"


def test_xlsx_whole_numbers_lose_their_float_tail() -> None:
    """openpyxl hands back a float, so a phone column arrives as 2603565735.0."""
    content = _xlsx([["phone", "employees", "revenue"], [2603565735, 42, 1500.5]])
    _c, sample = read_header_and_sample(content, xlsx=True)
    assert sample[0]["phone"] == "2603565735"
    assert sample[0]["employees"] == "42"
    # A real decimal keeps its fraction.
    assert sample[0]["revenue"] == "1500.5"


def test_xlsx_date_cell_becomes_an_iso_date() -> None:
    content = _xlsx([["name", "close"], ["D1", dt.datetime(2026, 12, 31)]])
    _c, sample = read_header_and_sample(content, xlsx=True)
    assert sample[0]["close"] == "2026-12-31"


def test_xlsx_falls_through_an_empty_leading_sheet() -> None:
    """wb.active can point at a blank sheet the author left selected."""
    content = _xlsx([["first_name"], ["Ada"]], sheets=["Instructions", "Data"])
    columns, sample = read_header_and_sample(content, xlsx=True)
    assert columns == ["first_name"]
    assert sample[0]["first_name"] == "Ada"


def test_xlsx_header_row_detection() -> None:
    content = _xlsx([["Lead export"], [], ["first_name", "email"], ["Ada", "ada@x.io"]])
    columns, sample = read_header_and_sample(content, xlsx=True)
    assert columns == ["first_name", "email"]
    assert len(sample) == 1


def test_a_corrupt_xlsx_raises_a_readable_error() -> None:
    with pytest.raises(ValueError, match="Could not read the XLSX file"):
        read_header_and_sample(b"PK\x03\x04not-really-a-zip", xlsx=True)


# ---------------------------------------------------------------------------
# Sheet selection
# ---------------------------------------------------------------------------


def test_list_sheets_returns_every_tab_in_order() -> None:
    content = _xlsx([["first_name"], ["Ada"]], sheets=["Instructions", "Data"])
    assert list_sheets(content) == ["Instructions", "Data"]


def test_first_data_sheet_skips_the_empty_cover_sheet() -> None:
    content = _xlsx([["first_name"], ["Ada"]], sheets=["Instructions", "Data"])
    assert first_data_sheet(content) == "Data"


def test_a_named_sheet_is_read_even_when_another_has_data() -> None:
    wb = openpyxl.Workbook()
    wb.active.title = "Leads"
    wb["Leads"].append(["first_name"])
    wb["Leads"].append(["Ada"])
    wb.create_sheet("Accounts")
    wb["Accounts"].append(["name"])
    wb["Accounts"].append(["Acme"])
    buf = io.BytesIO()
    wb.save(buf)
    content = buf.getvalue()

    columns, sample = read_header_and_sample(content, xlsx=True, sheet="Accounts")
    assert columns == ["name"]
    assert sample[0]["name"] == "Acme"

    # And the default still picks the first sheet with data.
    columns, _s = read_header_and_sample(content, xlsx=True)
    assert columns == ["first_name"]


def test_naming_a_sheet_that_does_not_exist_is_a_readable_error() -> None:
    content = _xlsx([["first_name"], ["Ada"]], sheets=["Data"])
    with pytest.raises(ValueError, match="no sheet named"):
        read_header_and_sample(content, xlsx=True, sheet="Nope")


def test_the_sample_and_the_import_read_the_same_sheet() -> None:
    wb = openpyxl.Workbook()
    wb.active.title = "One"
    wb["One"].append(["email"])
    wb["One"].append(["a@x.io"])
    wb.create_sheet("Two")
    wb["Two"].append(["email"])
    wb["Two"].append(["b@y.io"])
    buf = io.BytesIO()
    wb.save(buf)
    content = buf.getvalue()

    _c, sample = read_header_and_sample(content, xlsx=True, sheet="Two")
    rows = [row for _line, row in iter_rows(content, xlsx=True, sheet="Two")]
    assert sample == rows
    assert rows[0]["email"] == "b@y.io"


# ---------------------------------------------------------------------------
# The preview and the import must see the same rows
# ---------------------------------------------------------------------------


def test_sample_and_iteration_agree() -> None:
    content = b"Title row\n\nfirst_name;email\nAda;a@x.io\n\nBob;b@x.io\n"
    columns, sample = read_header_and_sample(content)
    rows = _rows(content)
    assert columns == ["first_name", "email"]
    assert sample == rows
    assert len(rows) == 2
