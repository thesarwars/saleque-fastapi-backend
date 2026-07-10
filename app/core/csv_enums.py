"""Enum coercion for CSV import — synonym tables and the matcher.

Spreadsheets carry ``hot``, ``HOT`` and ``Hot Lead`` where the app stores ``Hot``.
Before this, an exact case-sensitive membership test rejected all three and the
row silently took the default status.

Lives in ``core`` rather than ``csvio`` because the per-record services
(lead/account/deal) apply it on the write path and must not depend on the csvio
module — the same reason ``csv_coerce`` lives here. The header synonym tables
are the csvio module's own concern and live in ``csvio/field_config.py``.
"""

from __future__ import annotations

import re

_NORMALISE_RE = re.compile(r"[_\-./]+")
_WHITESPACE_RE = re.compile(r"\s+")


def _key(value: str) -> str:
    """Lowercase, collapse separators — ``Hot_Lead`` and ``hot lead`` agree."""
    s = _NORMALISE_RE.sub(" ", value.strip().lower())
    return _WHITESPACE_RE.sub(" ", s).strip()


# Spreadsheet value -> canonical app value. Keys are already normalised by _key.
#
# Deliberately conservative: only phrasings whose intent is unambiguous. A guess
# here silently mislabels a lead, which is worse than leaving it at the default
# and warning the user.
LEAD_STATUS_SYNONYMS: dict[str, str] = {
    "new": "Natural",
    "open": "Natural",
    "fresh": "Natural",
    "untouched": "Natural",
    "none": "Natural",
    "contacted": "Warm",
    "engaged": "Warm",
    "interested": "Warm",
    "in progress": "Warm",
    "nurturing": "Warm",
    "hot lead": "Hot",
    "very interested": "Hot",
    "high priority": "Hot",
    "cold lead": "Cold",
    "unqualified": "Cold",
    "not interested": "Cold",
    "sql": "Qualified",
    "sales qualified": "Qualified",
    "qualified lead": "Qualified",
}

# The account statuses (Champion / Strategic / Growth / Seed) are house
# vocabulary with no common spreadsheet equivalents, so there is nothing honest
# to map. Case-insensitive matching still applies.
ACCOUNT_STATUS_SYNONYMS: dict[str, str] = {}

DEAL_PRIORITY_SYNONYMS: dict[str, str] = {
    "urgent": "High",
    "critical": "High",
    "p1": "High",
    "normal": "Medium",
    "standard": "Medium",
    "p2": "Medium",
    "p3": "Low",
    "minor": "Low",
    "nice to have": "Low",
}


def coerce_enum(
    raw: str | None,
    *,
    valid: set[str],
    default: str,
    synonyms: dict[str, str] | None = None,
) -> tuple[str, bool]:
    """Resolve a spreadsheet cell to a canonical enum value.

    Returns ``(value, recognised)``. ``recognised`` is False only when the cell
    held something we could not place — the caller falls back to *default* and
    should tell the user. A blank cell is not a failure: it simply takes the
    default.

    Matching order: exact, case-insensitive, then the synonym table.
    """
    if raw is None:
        return (default, True)
    text = raw.strip()
    if not text:
        return (default, True)

    if text in valid:
        return (text, True)

    folded = text.casefold()
    for candidate in valid:
        if candidate.casefold() == folded:
            return (candidate, True)

    mapped = (synonyms or {}).get(_key(text))
    if mapped and mapped in valid:
        return (mapped, True)

    return (default, False)
