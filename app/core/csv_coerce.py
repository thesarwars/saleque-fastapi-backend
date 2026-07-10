"""Lenient numeric coercion for CSV import (EPIC-18).

Shared core utility so both the csvio orchestrator and the per-record modules
(lead/account/deal) can parse spreadsheet-formatted numbers without creating a
cross-module dependency on the csvio module.
"""

from __future__ import annotations

import re

_CURRENCY_STRIP = re.compile(r"[^0-9.,\-()]")


def _normalise_separators(s: str) -> str:
    """Reduce mixed thousands/decimal separators to a plain ``123.45`` form.

    A spreadsheet cell may be written US-style (``1,200.50``) or EU-style
    (``1.500,00``). When both separators appear, the *last* one is the decimal
    point and the other is a thousands grouper. Repeated separators of one kind
    (``1.234.567``) are always thousands groupers.

    A lone dot stays a decimal point (``1.500`` -> ``1.5``): it is genuinely
    ambiguous, and treating it as a grouper would silently multiply every US
    value by 1000. Deciding it needs whole-column context, which this per-cell
    helper does not have.
    """
    has_comma = "," in s
    has_dot = "." in s

    if has_comma and has_dot:
        decimal_sep = "," if s.rfind(",") > s.rfind(".") else "."
        thousands_sep = "." if decimal_sep == "," else ","
        s = s.replace(thousands_sep, "")
        if decimal_sep == ",":
            s = s.replace(",", ".")
    elif has_comma:
        if s.count(",") > 1:
            s = s.replace(",", "")  # 1,234,567
        else:
            head, _, tail = s.rpartition(",")
            # Exactly three trailing digits reads as a grouper (1,200); anything
            # else is a decimal comma (1,5 / 1,50).
            s = head + tail if len(tail) == 3 else f"{head}.{tail}"
    elif has_dot and s.count(".") > 1:
        s = s.replace(".", "")  # 1.234.567

    return s


def parse_amount_to_cents(raw: str | None) -> int | None:
    """Parse a currency/number cell to an integer number of CENTS.

    ``"$1,200"`` -> 120000, ``"1,200.50"`` -> 120050, ``"1.500,00"`` -> 150000,
    ``"(500)"`` -> -50000, blank/None/unparseable -> None.
    """
    if raw is None:
        return None
    s = raw.strip()
    if not s:
        return None
    negative = s.startswith("(") and s.endswith(")")
    cleaned = _CURRENCY_STRIP.sub("", s).replace("(", "").replace(")", "")
    cleaned = _normalise_separators(cleaned)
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
