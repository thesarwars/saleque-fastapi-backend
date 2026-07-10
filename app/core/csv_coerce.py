"""Lenient numeric coercion for CSV import (EPIC-18).

Shared core utility so both the csvio orchestrator and the per-record modules
(lead/account/deal) can parse spreadsheet-formatted numbers without creating a
cross-module dependency on the csvio module.
"""

from __future__ import annotations

import re

_CURRENCY_STRIP = re.compile(r"[^0-9.\-()]")


def parse_amount_to_cents(raw: str | None) -> int | None:
    """Parse a currency/number cell to an integer number of CENTS.

    ``"$1,200"`` -> 120000, ``"1,200.50"`` -> 120050, ``"(500)"`` -> -50000,
    blank/None/unparseable -> None.
    """
    if raw is None:
        return None
    s = raw.strip()
    if not s:
        return None
    negative = s.startswith("(") and s.endswith(")")
    cleaned = _CURRENCY_STRIP.sub("", s).replace("(", "").replace(")", "")
    if not cleaned or cleaned in {"-", "."}:
        return None
    try:
        value = float(cleaned)
    except ValueError:
        return None
    if negative:
        value = -abs(value)
    return int(round(value * 100))


def parse_int(raw: str | None) -> int | None:
    """Leniently parse an integer cell (strips commas/whitespace)."""
    if raw is None:
        return None
    s = raw.strip().replace(",", "")
    if not s:
        return None
    try:
        return int(float(s))
    except ValueError:
        return None
