"""Name split/compose helpers shared across modules.

``users.full_name`` and ``leads.full_name`` are maintained (derived) columns
composed from ``first_name`` / ``middle_name`` / ``last_name`` on every write.
These helpers keep that composition — and the reverse split used when only a
single name string is available (OAuth profile name, CSV ``full_name``
column, migration backfill) — in one place.
"""

from __future__ import annotations


def compose_full_name(first: str | None, middle: str | None, last: str | None) -> str:
    """Join the non-empty, stripped name parts with a single space."""
    return " ".join(p.strip() for p in (first, middle, last) if p and p.strip())


def split_full_name(full: str | None) -> tuple[str, str | None, str]:
    """Split a single name string into (first, middle, last).

    - 0 tokens -> ("", None, "")
    - 1 token  -> (tokens[0], None, "")
    - 2 tokens -> (tokens[0], None, tokens[1])
    - 3+ tokens-> (tokens[0], " ".join(tokens[1:-1]), tokens[-1])
    """
    tokens = (full or "").split()
    if not tokens:
        return "", None, ""
    if len(tokens) == 1:
        return tokens[0], None, ""
    if len(tokens) == 2:
        return tokens[0], None, tokens[1]
    return tokens[0], " ".join(tokens[1:-1]), tokens[-1]
