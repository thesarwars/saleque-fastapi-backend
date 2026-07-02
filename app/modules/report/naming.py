"""Pure report-name auto-generation helper — optional report name.

Builds a human-readable, server-side, authoritative fallback name for a
saved report when the caller omits ``name`` (or supplies a blank one) on
``POST /api/internal/reports``.  Deliberately kept pure — no DB access, no
I/O — so it can be unit tested exhaustively and reused verbatim by both the
service layer and (if ever needed) a frontend preview that mirrors this
exact algorithm.

Format
------
``{workspace_name} — {Kind label} ({date-range})``, with `` · {owner_name}``
appended when ``visibility == "private"``.  See ``_format_date_range`` for
the exact date-range formatting rules (EN-DASH for ranges, no leading zero
on the day).
"""

from __future__ import annotations

import datetime

from app.core.schemas import ReportKind

_MAX_NAME_LENGTH = 256

# Explicit singular-DSL-value → plural, human-friendly label mapping.  The
# ReportKind StrEnum values are singular ("deal", "lead", "task", "activity")
# but the approved UX preview reads "Acme Sales — Deals (...)" — plural,
# Title Case.  "activity" is included even though every current ReportKind
# is covered, for safety against future additions.
_KIND_LABELS: dict[str, str] = {
    "deal": "Deals",
    "lead": "Leads",
    "task": "Tasks",
    "activity": "Activities",
}


def _kind_label(kind: ReportKind | str) -> str:
    """Human-readable, plural, Title Case label for a report kind.

    Known ``ReportKind`` DSL values are resolved via the explicit
    ``_KIND_LABELS`` map (``"deal"`` → ``"Deals"``).  An unrecognized value
    falls back to ``Title Case`` (with '_' replaced by ' ') plus a trailing
    "s", e.g. ``"invoice"`` → ``"Invoices"``.
    """
    raw = kind.value if isinstance(kind, ReportKind) else str(kind)
    if raw in _KIND_LABELS:
        return _KIND_LABELS[raw]
    return f"{raw.replace('_', ' ').title()}s"


def _d(value: datetime.date) -> str:
    """Format a single date as ``{Mon} {day}, {year}`` — no leading zero on day."""
    return f"{value:%b} {value.day}, {value.year}"


def _format_date_range(
    date_from: datetime.date | None,
    date_to: datetime.date | None,
) -> str:
    """Human-readable date-range string using EN-DASH (U+2013) for ranges."""
    if date_from is None and date_to is None:
        return "All time"
    if date_from is not None and date_to is None:
        return f"From {_d(date_from)}"
    if date_from is None and date_to is not None:
        return f"Through {_d(date_to)}"

    assert date_from is not None and date_to is not None  # narrows for mypy
    if date_from.year != date_to.year:
        return f"{_d(date_from)} – {_d(date_to)}"
    if date_from.month == date_to.month:
        return f"{date_from:%b} {date_from.day}–{date_to.day}, {date_from.year}"
    return (
        f"{date_from:%b} {date_from.day} – {date_to:%b} {date_to.day}, {date_from.year}"
    )


def build_report_name(
    *,
    workspace_name: str,
    kind: ReportKind | str,
    date_from: datetime.date | None,
    date_to: datetime.date | None,
    visibility: str,
    owner_name: str,
) -> str:
    """Build a human-readable, auto-generated report name.

    Pure function — no DB/IO.  Called by ``ReportService.create_report``
    whenever the caller's ``name`` is ``None``/blank, so raw API clients get
    the same authoritative name a UI preview would show.

    Parameters
    ----------
    workspace_name:
        The workspace's display name.
    kind:
        The report kind (``definition.kind``) — accepts either a
        ``ReportKind`` enum member or a raw string, handled robustly.
    date_from, date_to:
        The report definition's inclusive date range (either/both may be
        ``None``).
    visibility:
        ``"private"`` or ``"workspace"``. Only ``"private"`` appends the
        owner's name.
    owner_name:
        The creating user's display name; only used when ``visibility``
        is ``"private"``.
    """
    kind_label = _kind_label(kind)
    date_range = _format_date_range(date_from, date_to)
    name = f"{workspace_name} — {kind_label} ({date_range})"
    if visibility == "private":
        name = f"{name} · {owner_name}"
    name = name.strip()
    if len(name) > _MAX_NAME_LENGTH:
        name = name[:_MAX_NAME_LENGTH]
    return name
