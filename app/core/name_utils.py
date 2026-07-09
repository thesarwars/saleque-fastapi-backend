"""Name split/compose helpers shared across modules.

``users.full_name`` and ``leads.full_name`` are maintained (derived) columns
composed from ``first_name`` / ``last_name`` on every write. These helpers keep
that composition — and the reverse split used when only a single name string is
available (OAuth profile name, CSV ``full_name`` column, migration backfill) —
in one place.
"""

from __future__ import annotations


def compose_full_name(first: str | None, last: str | None) -> str:
    """Join the non-empty, stripped name parts with a single space."""
    return " ".join(p.strip() for p in (first, last) if p and p.strip())


def split_full_name(full: str | None) -> tuple[str, str]:
    """Split a single name string into (first, last).

    The first whitespace-separated token is the first name; everything after
    it is the last name (so composing the parts round-trips the original).

    - 0 tokens -> ("", "")
    - 1 token  -> (tokens[0], "")
    - 2+ tokens-> (tokens[0], " ".join(tokens[1:]))
    """
    tokens = (full or "").split()
    if not tokens:
        return "", ""
    return tokens[0], " ".join(tokens[1:])
