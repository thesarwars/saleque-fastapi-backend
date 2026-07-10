"""Unit tests — CSV formula-injection is neutralised on export.

Exported cells carry user-supplied record data, and custom-field labels land in
the header row, so both go through ``csv_safe`` before ``csv.writer`` sees them.
Guards the ``_safe_cells`` helper the export worker applies.
"""

from __future__ import annotations

import csv
import io

import pytest
from app.workers.tasks.csvio import _safe_cells


@pytest.mark.parametrize("payload", ["=cmd|'/c calc'!A1", "+1+1", "-1+1", "@SUM(A1)", "\tx", "\rx"])
def test_formula_triggers_are_prefixed(payload: str) -> None:
    (got,) = _safe_cells([payload])
    assert got.startswith("'")
    assert got[1:] == payload


def test_ordinary_values_pass_through_untouched() -> None:
    cells = ["Ada Lovelace", "ada@x.io", "+8801712345678".lstrip("+"), "1500"]
    assert _safe_cells(cells) == cells


def test_none_becomes_empty_string() -> None:
    assert _safe_cells([None]) == [""]


def test_non_string_cells_are_stringified() -> None:
    assert _safe_cells([1500, 3.5, True]) == ["1500", "3.5", "True"]


def test_neutralised_cell_is_inert_when_written_and_read_back() -> None:
    """End-to-end through csv.writer: the round-tripped cell is text, not a formula."""
    buf = io.StringIO()
    csv.writer(buf).writerow(_safe_cells(["=1+1", "safe"]))
    row = next(csv.reader(io.StringIO(buf.getvalue())))
    assert row[0] == "'=1+1"
    assert not row[0].startswith("=")
    assert row[1] == "safe"


def test_a_malicious_custom_field_label_in_the_header_is_neutralised() -> None:
    header = ["first_name", "email", "=HYPERLINK(\"http://evil\",\"click\")"]
    got = _safe_cells(header)
    assert got[:2] == ["first_name", "email"]
    assert got[2].startswith("'=")
