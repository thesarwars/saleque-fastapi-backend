"""CSV utilities shared across modules."""

from __future__ import annotations

# Characters that trigger formula execution in Excel / Google Sheets
# when they appear at the start of a cell value.
_FORMULA_TRIGGER_CHARS = ("=", "+", "-", "@", "\t", "\r")


def csv_safe(value: str) -> str:
    """Neutralise CSV formula-injection in a string cell value.

    If *value* starts with any of ``= + - @ \\t \\r`` a leading single-quote
    (``'``) is prepended so that spreadsheet applications treat the cell as
    plain text rather than a formula.

    Non-string values should be stringified before being passed here, or
    simply formatted normally (datetime, UUID) since they can never start
    with a trigger character.
    """
    if value and value[0] in _FORMULA_TRIGGER_CHARS:
        return "'" + value
    return value
