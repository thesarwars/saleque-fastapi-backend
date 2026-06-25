"""CSV/XLSX parsing helpers for the csvio module — EPIC-18.

Pure utilities — no DB access, no cross-module imports. Used by the import
preview endpoint and the import worker.

Currency-lenient numeric coercion is the key feature: spreadsheet exports
routinely contain values like ``$1,200``, ``1,200.50``, ``(500)`` (accounting
negative), or trailing whitespace. ``parse_amount_to_cents`` accepts all of
these and returns an integer number of cents, or None when the cell is blank
or unparseable.

Both .csv and .xlsx uploads are supported. The caller passes raw bytes plus an
``is_xlsx`` flag; the correct reader is chosen automatically.
"""

from __future__ import annotations

import csv
import io

import openpyxl

# Re-export the shared core coercers so callers can import them from here.
from app.core.csv_coerce import parse_amount_to_cents, parse_int

__all__ = [
    "decode_csv_bytes",
    "read_header_and_sample",
    "iter_rows",
    "parse_amount_to_cents",
    "parse_int",
    "is_xlsx_content",
]

# XLSX magic bytes (PK\x03\x04)
_XLSX_MAGIC = b"PK\x03\x04"

# Column headers that carry no meaning and should be silently dropped.
_BLANK_HEADERS: frozenset[str] = frozenset({"", "na", "n/a", "none", "null", "-"})


def _is_blank_header(col: str) -> bool:
    return col.strip().lower() in _BLANK_HEADERS


def is_xlsx_content(content: bytes) -> bool:
    """Return True when the raw bytes look like an XLSX (ZIP) file."""
    return content[:4] == _XLSX_MAGIC


def decode_csv_bytes(content: bytes) -> str:
    """Decode raw upload bytes to text, tolerating Excel BOM and latin-1."""
    try:
        return content.decode("utf-8-sig")  # handles BOM from Excel exports
    except UnicodeDecodeError:
        return content.decode("latin-1")


def _xlsx_to_rows(content: bytes) -> tuple[list[str], list[dict[str, str]], list[dict[str, str]]]:
    """Parse XLSX bytes → (columns, all_rows_as_dicts, same).

    Returns every data row as a {column: str} dict so callers can slice
    for sample vs. full iteration without re-reading the file.
    """
    wb = openpyxl.load_workbook(io.BytesIO(content), read_only=True, data_only=True)
    ws = wb.active
    rows_iter = ws.iter_rows(values_only=True)

    header_row = next(rows_iter, None)
    if header_row is None:
        return [], [], []

    raw_columns = [str(c).strip() if c is not None else "" for c in header_row]
    # Keep only columns with meaningful headers; track original indices for data rows.
    kept = [(i, col) for i, col in enumerate(raw_columns) if not _is_blank_header(col)]
    columns = [col for _, col in kept]
    kept_indices = [i for i, _ in kept]

    all_rows: list[dict[str, str]] = []
    for raw in rows_iter:
        raw_list = list(raw)
        row: dict[str, str] = {}
        for i, col in zip(kept_indices, columns):
            val = raw_list[i] if i < len(raw_list) else None
            row[col] = str(val).strip() if val is not None else ""
        all_rows.append(row)

    wb.close()
    return columns, all_rows, all_rows


def _col_letter(n: int) -> str:
    """0-based column index → Excel-style letter (A, B, ..., Z, AA, AB, ...)."""
    label = ""
    n += 1
    while n:
        n, rem = divmod(n - 1, 26)
        label = chr(65 + rem) + label
    return label


def _is_xlsx(content: bytes, *, xlsx: bool | None) -> bool:
    """Resolve whether content should be parsed as XLSX.

    ``xlsx=True``  — caller knows the file is XLSX (extension-based, most reliable).
    ``xlsx=False`` — caller knows the file is CSV.
    ``xlsx=None``  — unknown; fall back to magic-byte detection.
    """
    if xlsx is not None:
        return xlsx
    return is_xlsx_content(content)


def read_header_and_sample(
    content: bytes,
    *,
    sample_rows: int = 50,
    xlsx: bool | None = None,
    no_header: bool = False,
) -> tuple[list[str], list[dict[str, str]]]:
    """Return (columns, sampleRows) reading at most ``sample_rows`` data rows.

    Pass ``xlsx=True`` when the caller knows the upload is an Excel file.
    Pass ``no_header=True`` when the file has no header row; column labels are
    generated as A, B, C … and every row (including the first) is treated as data.
    """
    if _is_xlsx(content, xlsx=xlsx):
        try:
            columns, all_rows, _ = _xlsx_to_rows(content)
        except Exception as exc:
            raise ValueError(
                f"Could not read the XLSX file: {exc}. "
                "Make sure it is a valid .xlsx file (not .xls or a password-protected file)."
            ) from exc
        if no_header and columns:
            # `columns` are the first-row DATA values (openpyxl read them as headers).
            # `all_rows` is keyed by those data values — remap everything to A/B/C labels.
            num_cols = len(columns)
            synthetic_cols = [_col_letter(i) for i in range(num_cols)]
            first_row = dict(zip(synthetic_cols, columns))
            remapped = [
                {synthetic_cols[j]: row.get(columns[j], "") for j in range(num_cols)}
                for row in all_rows
            ]
            return synthetic_cols, ([first_row] + remapped)[:sample_rows]
        return columns, all_rows[:sample_rows]

    text = decode_csv_bytes(content)
    if no_header:
        # Peek at the first line to count columns, then re-read all as data.
        lines = text.splitlines()
        if not lines:
            return [], []
        first_vals = next(csv.reader([lines[0]]))
        num_cols = len(first_vals)
        synthetic_cols = [_col_letter(i) for i in range(num_cols)]
        sample: list[dict[str, str]] = []
        for i, row_vals in enumerate(csv.reader(lines)):
            if i >= sample_rows:
                break
            sample.append({
                _col_letter(j): (v.strip() if v else "")
                for j, v in enumerate(row_vals)
            })
        return synthetic_cols, sample

    reader = csv.DictReader(io.StringIO(text))
    columns = [c.strip() for c in (reader.fieldnames or []) if not _is_blank_header(c.strip())]
    sample = []
    for i, raw in enumerate(reader):
        if i >= sample_rows:
            break
        sample.append({
            k.strip(): (v.strip() if v else "")
            for k, v in raw.items()
            if k is not None and not _is_blank_header(k.strip())
        })
    return columns, sample


def iter_rows(content: bytes, *, xlsx: bool | None = None, no_header: bool = False):
    """Yield (line_number, row_dict) for every data row.

    Pass ``xlsx=True`` when the caller knows the upload is an Excel file.
    Pass ``no_header=True`` when the file has no header row.
    """
    if _is_xlsx(content, xlsx=xlsx):
        try:
            columns, all_rows, _ = _xlsx_to_rows(content)
        except Exception as exc:
            raise ValueError(
                f"Could not read the XLSX file: {exc}. "
                "Make sure it is a valid .xlsx file (not .xls or a password-protected file)."
            ) from exc
        if no_header and columns:
            num_cols = len(columns)
            synthetic_cols = [_col_letter(i) for i in range(num_cols)]
            first_row = dict(zip(synthetic_cols, columns))
            remapped = [
                {synthetic_cols[j]: row.get(columns[j], "") for j in range(num_cols)}
                for row in all_rows
            ]
            all_rows = [first_row] + remapped
        for i, row in enumerate(all_rows, start=1):
            yield i, row
        return

    text = decode_csv_bytes(content)
    if no_header:
        lines = text.splitlines()
        for i, row_vals in enumerate(csv.reader(lines), start=1):
            yield i, {
                _col_letter(j): (v.strip() if v else "")
                for j, v in enumerate(row_vals)
            }
        return

    reader = csv.DictReader(io.StringIO(text))
    for i, raw in enumerate(reader, start=1):
        yield i, {
            k.strip(): (v.strip() if v else "")
            for k, v in raw.items()
            if k is not None and not _is_blank_header(k.strip())
        }
