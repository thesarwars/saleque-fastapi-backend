"""CSV/XLSX parsing helpers for the csvio module.

Pure utilities — no DB access, no cross-module imports. Used by the import
preview endpoint and the import worker.

Real-world spreadsheets are messy, and every accommodation here exists because
the alternative is silent corruption rather than a clean failure:

* the delimiter is sniffed, so a semicolon-separated export does not parse as a
  single giant column;
* the encoding is detected from the BOM, so a UTF-16 export from Excel does not
  arrive as mojibake;
* the header row is found rather than assumed, so a title row above the data
  does not become the column names;
* duplicate headers are suffixed instead of shadowing one another;
* ``'0171...`` keeps its leading zero, because Excel's text-marker apostrophe is
  stripped;
* ``NULL`` / ``N/A`` / ``-`` become empty, in cells as well as in headers.

Both reads walk the same ``_parse`` so a fix cannot land in the preview and miss
the import.
"""

from __future__ import annotations

import csv
import datetime as dt
import io

import openpyxl

# Re-export the shared core coercers so callers can import them from here.
from app.core.csv_coerce import parse_amount_to_cents, parse_int

__all__ = [
    "clean_cell",
    "decode_csv_bytes",
    "first_data_sheet",
    "is_xlsx_content",
    "iter_rows",
    "list_sheets",
    "parse_amount_to_cents",
    "parse_int",
    "read_header_and_sample",
    "sniff_delimiter",
]

# XLSX magic bytes (PK\x03\x04)
_XLSX_MAGIC = b"PK\x03\x04"

# Values that carry no meaning, in a header or in a cell.
_BLANK_VALUES: frozenset[str] = frozenset({"", "na", "n/a", "none", "null", "-", "--"})

# Zero-width joiners/marks and the BOM, built from code points so no invisible
# characters live in this source file.
_ZERO_WIDTH = str.maketrans(
    {c: None for c in (0x200B, 0x200C, 0x200D, 0x200E, 0x200F, 0xFEFF)}
)

_DELIMITERS = ",;\t|"

# How far to look for the header row before giving up and using the first row.
_HEADER_SCAN_ROWS = 10


def is_xlsx_content(content: bytes) -> bool:
    """Return True when the raw bytes look like an XLSX (ZIP) file."""
    return content[:4] == _XLSX_MAGIC


def clean_cell(value: object) -> str:
    """Normalise one spreadsheet cell to a plain string.

    Strips whitespace and zero-width characters, drops the leading apostrophe
    Excel uses to force text (``'01712`` -> ``01712``, keeping the zero), turns
    placeholder nulls into the empty string, and renders dates as ISO rather
    than ``2024-05-12 00:00:00``.
    """
    if value is None:
        return ""

    if isinstance(value, dt.datetime):
        # Midnight almost always means "a date", not "a timestamp".
        if value.time() == dt.time(0, 0):
            return value.date().isoformat()
        return value.isoformat(sep=" ")
    if isinstance(value, dt.date):
        return value.isoformat()

    # A spreadsheet holds every number as a float, so a phone number arrives as
    # 2603565735.0 and a headcount as 42.0. Render a whole number as one.
    if isinstance(value, float) and value.is_integer():
        return str(int(value))

    text = value if isinstance(value, str) else str(value)
    text = text.translate(_ZERO_WIDTH).strip()
    if text.startswith("'"):
        text = text[1:].strip()
    if text.lower() in _BLANK_VALUES:
        return ""
    return text


def _is_blank_header(col: str) -> bool:
    return clean_cell(col).lower() in _BLANK_VALUES or clean_cell(col) == ""


def decode_csv_bytes(content: bytes) -> str:
    """Decode raw upload bytes to text.

    The BOM is authoritative when present — a UTF-16 file happens to decode
    "successfully" as latin-1, into mojibake, so sniffing must come first.
    """
    if content[:2] in (b"\xff\xfe", b"\xfe\xff"):
        return content.decode("utf-16")
    for encoding in ("utf-8-sig", "utf-8"):
        try:
            return content.decode(encoding)
        except UnicodeDecodeError:
            continue
    return content.decode("latin-1")


def sniff_delimiter(text: str) -> str:
    """Detect the field separator among , ; tab and pipe.

    Scored over several lines rather than one: a file may open with a title row
    that contains no separator at all, which fools both csv.Sniffer and a
    naive count of the first line. The winner is the candidate appearing on the
    most lines, then the one splitting them into the most fields.

    A single-column file has no separator to find and falls back to a comma,
    which parses it identically.
    """
    lines = [line for line in text.splitlines()[:10] if line.strip()]
    if not lines:
        return ","

    def score(delimiter: str) -> tuple[int, int]:
        counts = [line.count(delimiter) for line in lines]
        return (sum(1 for c in counts if c), sum(counts))

    best = max(_DELIMITERS, key=score)
    if score(best)[0]:
        return best

    try:
        return csv.Sniffer().sniff("\n".join(lines), delimiters=_DELIMITERS).delimiter
    except csv.Error:
        return ","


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


def _find_header_index(rows: list[list[str]]) -> int:
    """Index of the header row, which is not always the first one.

    Exports often open with a title or a blank spacer, and those rows have one
    populated cell or none. The header is the first row within the scan window
    carrying at least two labelled cells, with data under it.
    """
    for index, row in enumerate(rows[:_HEADER_SCAN_ROWS]):
        filled = sum(1 for cell in row if clean_cell(cell))
        if filled < 2:
            continue
        if index + 1 < len(rows):
            return index
    return 0


def _dedupe_headers(columns: list[str]) -> list[str]:
    """Suffix repeated headers so one cannot shadow the other.

    ``Phone, Phone`` becomes ``Phone (1), Phone (2)``. Both still normalise to
    ``phone`` for the mapping engine, which drops parenthetical suffixes — so
    they compete for the field and the leftmost wins, rather than one silently
    overwriting the other's values.
    """
    seen: dict[str, int] = {}
    for col in columns:
        seen[col] = seen.get(col, 0) + 1
    duplicated = {col for col, count in seen.items() if count > 1}
    if not duplicated:
        return columns

    running: dict[str, int] = {}
    out: list[str] = []
    for col in columns:
        if col in duplicated:
            running[col] = running.get(col, 0) + 1
            out.append(f"{col} ({running[col]})")
        else:
            out.append(col)
    return out


def _rows_to_dicts(
    header: list[str], data_rows: list[list[str]]
) -> tuple[list[str], list[dict[str, str]]]:
    """Build {column: value} rows, dropping unlabelled columns and empty rows."""
    kept = [(i, clean_cell(col)) for i, col in enumerate(header) if not _is_blank_header(col)]
    columns = _dedupe_headers([col for _, col in kept])
    indices = [i for i, _ in kept]

    rows: list[dict[str, str]] = []
    for raw in data_rows:
        row = {
            columns[position]: clean_cell(raw[i]) if i < len(raw) else ""
            for position, i in enumerate(indices)
        }
        if any(row.values()):  # a wholly empty row carries nothing
            rows.append(row)
    return columns, rows


def _headerless_to_dicts(data_rows: list[list[str]]) -> tuple[list[str], list[dict[str, str]]]:
    width = max((len(r) for r in data_rows), default=0)
    columns = [_col_letter(i) for i in range(width)]
    rows: list[dict[str, str]] = []
    for raw in data_rows:
        row = {
            columns[i]: clean_cell(raw[i]) if i < len(raw) else "" for i in range(width)
        }
        if any(row.values()):
            rows.append(row)
    return columns, rows


def _load_workbook(content: bytes):  # noqa: ANN202
    try:
        return openpyxl.load_workbook(io.BytesIO(content), read_only=True, data_only=True)
    except Exception as exc:  # noqa: BLE001
        raise ValueError(
            f"Could not read the XLSX file: {exc}. "
            "Make sure it is a valid .xlsx file (not .xls or a password-protected file)."
        ) from exc


def _sheet_has_data(ws) -> bool:  # noqa: ANN001
    return any(
        any(cell is not None for cell in row) for row in ws.iter_rows(values_only=True)
    )


def list_sheets(content: bytes) -> list[str]:
    """Every worksheet name in the workbook, in tab order."""
    wb = _load_workbook(content)
    try:
        return [ws.title for ws in wb.worksheets]
    finally:
        wb.close()


def first_data_sheet(content: bytes) -> str | None:
    """The sheet the parser reads when the caller does not name one.

    ``wb.active`` points at whichever tab the author last had selected, which is
    often an instructions or cover sheet, so the first sheet with any data wins.
    """
    wb = _load_workbook(content)
    try:
        for ws in wb.worksheets:
            if _sheet_has_data(ws):
                return ws.title
        return None
    finally:
        wb.close()


def _xlsx_rows(content: bytes, sheet: str | None = None) -> list[list[str]]:
    """Every cell of the chosen sheet — or the first with data — as raw values."""
    wb = _load_workbook(content)
    try:
        if sheet is not None:
            if sheet not in wb.sheetnames:
                raise ValueError(
                    f"The file has no sheet named {sheet!r}. "
                    f"Available sheets: {', '.join(wb.sheetnames)}."
                )
            return [list(r) for r in wb[sheet].iter_rows(values_only=True)]

        for ws in wb.worksheets:
            rows = [list(r) for r in ws.iter_rows(values_only=True)]
            if any(any(cell is not None for cell in row) for row in rows):
                return rows
        return []
    finally:
        wb.close()


def _csv_rows(content: bytes) -> list[list[str]]:
    text = decode_csv_bytes(content)
    if not text.strip():
        return []
    delimiter = sniff_delimiter(text)
    return [list(r) for r in csv.reader(io.StringIO(text), delimiter=delimiter)]


def _parse(
    content: bytes, *, xlsx: bool | None, no_header: bool, sheet: str | None = None
) -> tuple[list[str], list[dict[str, str]]]:
    """The single parse both readers share."""
    is_excel = _is_xlsx(content, xlsx=xlsx)
    raw_rows = _xlsx_rows(content, sheet) if is_excel else _csv_rows(content)
    if not raw_rows:
        return [], []

    if no_header:
        return _headerless_to_dicts(raw_rows)

    header_index = _find_header_index(raw_rows)
    return _rows_to_dicts(raw_rows[header_index], raw_rows[header_index + 1 :])


def read_header_and_sample(
    content: bytes,
    *,
    sample_rows: int = 50,
    xlsx: bool | None = None,
    no_header: bool = False,
    sheet: str | None = None,
) -> tuple[list[str], list[dict[str, str]]]:
    """Return (columns, sampleRows) reading at most ``sample_rows`` data rows.

    Pass ``xlsx=True`` when the caller knows the upload is an Excel file.
    Pass ``no_header=True`` when the file has no header row; column labels are
    generated as A, B, C … and every row is treated as data.
    Pass ``sheet`` to read a named worksheet instead of the first with data.
    """
    columns, rows = _parse(content, xlsx=xlsx, no_header=no_header, sheet=sheet)
    return columns, rows[:sample_rows]


def iter_rows(
    content: bytes,
    *,
    xlsx: bool | None = None,
    no_header: bool = False,
    sheet: str | None = None,
):
    """Yield (line_number, row_dict) for every data row, numbered from 1."""
    _columns, rows = _parse(content, xlsx=xlsx, no_header=no_header, sheet=sheet)
    yield from enumerate(rows, start=1)
