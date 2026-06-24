"""CSV parsing helpers for the csvio module — EPIC-18.

Pure utilities — no DB access, no cross-module imports. Used by the import
preview endpoint and the import worker.

Currency-lenient numeric coercion is the key feature: spreadsheet exports
routinely contain values like ``$1,200``, ``1,200.50``, ``(500)`` (accounting
negative), or trailing whitespace. ``parse_amount_to_cents`` accepts all of
these and returns an integer number of cents, or None when the cell is blank
or unparseable.
"""

from __future__ import annotations

import csv
import io

# Re-export the shared core coercers so callers can import them from here.
from app.core.csv_coerce import parse_amount_to_cents, parse_int

__all__ = [
    "decode_csv_bytes",
    "read_header_and_sample",
    "iter_rows",
    "parse_amount_to_cents",
    "parse_int",
]


def decode_csv_bytes(content: bytes) -> str:
    """Decode raw upload bytes to text, tolerating Excel BOM and latin-1."""
    try:
        return content.decode("utf-8-sig")  # handles BOM from Excel exports
    except UnicodeDecodeError:
        return content.decode("latin-1")


def read_header_and_sample(
    content: bytes, *, sample_rows: int = 50
) -> tuple[list[str], list[dict[str, str]]]:
    """Return (columns, sampleRows) reading at most ``sample_rows`` data rows.

    ``columns`` is the header in file order. ``sampleRows`` is a list of
    ``{column: value}`` dicts (values stripped). Bounded — never materializes
    the whole file.
    """
    text = decode_csv_bytes(content)
    reader = csv.DictReader(io.StringIO(text))
    columns = [c.strip() for c in (reader.fieldnames or [])]
    sample: list[dict[str, str]] = []
    for i, raw in enumerate(reader):
        if i >= sample_rows:
            break
        sample.append({(k or "").strip(): (v.strip() if v else "") for k, v in raw.items()})
    return columns, sample


def iter_rows(content: bytes):
    """Yield (line_number, row_dict) for every data row in the CSV.

    ``line_number`` is 1-based over data rows (header excluded). Keys are the
    original (stripped) header names; values are stripped strings.
    """
    text = decode_csv_bytes(content)
    reader = csv.DictReader(io.StringIO(text))
    for i, raw in enumerate(reader, start=1):
        yield i, {(k or "").strip(): (v.strip() if v else "") for k, v in raw.items()}
