"""Pure RRULE (RFC 5545) recurrence engine for recurring tasks (EPIC-19 /
STORY-073).

Pure functions only: no DB access, no I/O, no network calls, no imports of
this module's own SQLAlchemy models or any other module — safe to import
from any layer (service, worker, tests) without pulling in the ORM. The
task service layer (T3) calls :func:`validate_rrule` to turn a malformed or
unsupported RRULE into an HTTP 422; the spawn worker (T4) calls
:func:`next_occurrence` / :func:`is_series_exhausted` to compute the next
instance of a recurring series.

``dtstart`` / anchor semantics
-------------------------------
``tasks.recurring_rule`` stores only the RRULE clause (e.g.
``"FREQ=WEEKLY;BYDAY=MO,WE,FR;COUNT=5"``), never a ``DTSTART`` line, so the
*anchor* that fixes the recurrence pattern (day-of-week / day-of-month, and
where ``COUNT`` / ``UNTIL`` bounding starts counting from) must be supplied
by the caller via ``dtstart``. Callers (the T4 spawn worker) MUST pass the
**series root's** original timestamp as ``dtstart`` on every call — never
the previous instance's timestamp — because ``COUNT`` / ``UNTIL`` are
evaluated relative to ``dtstart``. Re-anchoring ``dtstart`` on every spawn
would silently reset a ``COUNT``-bounded series and it would never exhaust.
``after`` is only the cursor: "give me the first occurrence strictly after
this point in time" (typically the previous instance's ``completed_at`` or
``due_at``, per ``recurrence_spawn_on``).

If ``dtstart`` is omitted, ``after`` is used as the anchor instead — a
convenience for ad-hoc/one-off queries and for RRULE strings that embed
their own ``DTSTART`` line. An explicit ``dtstart`` argument always
overrides an embedded ``DTSTART`` line in ``rrule_str``.

Timezones and DST
------------------
``after`` and ``dtstart`` MUST be timezone-aware; naive datetimes raise
:class:`RecurrenceError`. Occurrences are generated against the *wall-clock*
time of the anchor's tzinfo, so e.g. a daily 09:00 ``America/New_York`` rule
stays at 09:00 local time across DST transitions — the UTC offset shifts,
the local wall-clock time does not. This is the correct calendar-app
behavior and is exercised by the DST tests in
``tests/modules/task/test_recurrence.py``.

Supported ``FREQ``
--------------------
``DAILY``, ``WEEKLY``, ``MONTHLY``, ``YEARLY``. Sub-daily frequencies
(``HOURLY``, ``MINUTELY``, ``SECONDLY``) are not meaningful for task
recurrence and are rejected as unsupported even though the underlying
``dateutil`` parser would otherwise accept them.
"""

from __future__ import annotations

import datetime as dt
import re

from dateutil.rrule import rrule, rrulestr

__all__ = [
    "RecurrenceError",
    "InvalidRRuleError",
    "validate_rrule",
    "next_occurrence",
    "is_series_exhausted",
]


class RecurrenceError(ValueError):
    """Base error for the recurrence engine (bad arguments or bad RRULE).

    Subclasses ``ValueError`` so it is catchable by generic "bad input"
    handling; the service layer (T3) should catch this (or the more
    specific :class:`InvalidRRuleError`) and translate it into an HTTP 422.
    """


class InvalidRRuleError(RecurrenceError):
    """Raised when an RRULE string is malformed or uses an unsupported
    feature (empty string, unparsable syntax, unsupported/missing ``FREQ``,
    multi-clause RDATE/EXRULE sets, ...).
    """


_SUPPORTED_FREQ = frozenset({"DAILY", "WEEKLY", "MONTHLY", "YEARLY"})
_FREQ_RE = re.compile(r"FREQ=([A-Za-z]+)")
_DTSTART_LINE_RE = re.compile(r"(?im)^DTSTART[^:\r\n]*:[^\r\n]*\r?\n?")

# Used only when the caller gives no `dtstart` and `rrule_str` has no
# embedded DTSTART line — a neutral UTC anchor purely to make the string
# parseable for syntax validation (`validate_rrule`) or for callers that
# genuinely want "next after `after`" with no independent series anchor.
_FALLBACK_ANCHOR = dt.datetime(1970, 1, 1, tzinfo=dt.UTC)


def _require_aware(value: dt.datetime, *, name: str) -> None:
    if value.tzinfo is None or value.utcoffset() is None:
        raise RecurrenceError(f"`{name}` must be a timezone-aware datetime")


def _extract_freq(rrule_str: str) -> str:
    match = _FREQ_RE.search(rrule_str.upper())
    if not match:
        raise InvalidRRuleError("RRULE must include a FREQ component")
    return match.group(1)


def _compile(
    rrule_str: str, *, dtstart: dt.datetime | None, fallback_anchor: dt.datetime
) -> rrule:
    """Parse + validate ``rrule_str`` into a `dateutil` `rrule` bound to an anchor.

    Anchor resolution order: explicit ``dtstart`` (always overrides an
    embedded ``DTSTART`` line) > an embedded ``DTSTART`` line in
    ``rrule_str`` > ``fallback_anchor`` (the caller-supplied default when
    neither of the above is available — ``after`` for
    :func:`next_occurrence`/:func:`is_series_exhausted`, a neutral epoch for
    :func:`validate_rrule`).

    Raises :class:`InvalidRRuleError` on malformed/unsupported RRULE text
    and :class:`RecurrenceError` when ``dtstart`` is timezone-naive.
    """
    if not rrule_str or not rrule_str.strip():
        raise InvalidRRuleError("RRULE string must not be empty")

    text = rrule_str.strip()
    freq = _extract_freq(text)
    if freq not in _SUPPORTED_FREQ:
        raise InvalidRRuleError(
            f"Unsupported FREQ={freq!r}; supported: {sorted(_SUPPORTED_FREQ)}"
        )

    has_dtstart_line = bool(_DTSTART_LINE_RE.search(text))
    kwargs: dict[str, dt.datetime] = {}

    if dtstart is not None:
        _require_aware(dtstart, name="dtstart")
        # An explicit `dtstart` argument always overrides an embedded
        # DTSTART line — strip it so `rrulestr`'s `dtstart=` kwarg (below)
        # is actually honored (rrulestr ignores the kwarg when the text
        # already carries its own DTSTART line).
        text = _DTSTART_LINE_RE.sub("", text) if has_dtstart_line else text
        kwargs["dtstart"] = dtstart
    elif not has_dtstart_line:
        kwargs["dtstart"] = fallback_anchor
    # else: no explicit dtstart given and the text embeds its own DTSTART —
    # let rrulestr parse that DTSTART line as-is.

    try:
        parsed = rrulestr(text, **kwargs)
    except (ValueError, TypeError, OverflowError) as exc:
        raise InvalidRRuleError(f"Malformed RRULE: {exc}") from exc

    if not isinstance(parsed, rrule):
        # rrulestr() returns an rruleset for multi-line text (multiple
        # RRULE clauses, or RDATE/EXRULE/EXDATE lines) — we only support a
        # single bounded/unbounded RRULE clause.
        raise InvalidRRuleError(
            "Only a single RRULE clause is supported (no RDATE/EXRULE/multi-rule sets)"
        )

    return parsed


def validate_rrule(rrule_str: str) -> None:
    """Validate ``rrule_str`` in isolation (no anchor required).

    Raises :class:`InvalidRRuleError` if the string is empty, malformed, has
    a missing/unsupported ``FREQ``, or describes more than a single RRULE
    clause. Used by the task service layer (T3) on create/update to produce
    an HTTP 422 for bad user input.
    """
    _compile(rrule_str, dtstart=None, fallback_anchor=_FALLBACK_ANCHOR)


def next_occurrence(
    rrule_str: str,
    after: dt.datetime,
    dtstart: dt.datetime | None = None,
) -> dt.datetime | None:
    """Return the first occurrence of ``rrule_str`` strictly after ``after``.

    Returns ``None`` when the series is exhausted (``COUNT`` reached or
    ``UNTIL`` passed) with no further occurrence after ``after``. See the
    module docstring for the ``dtstart`` anchor semantics — pass the
    series root's original timestamp, not the previous instance's.

    Raises :class:`InvalidRRuleError` on a malformed/unsupported
    ``rrule_str`` and :class:`RecurrenceError` if ``after``/``dtstart`` are
    timezone-naive.
    """
    _require_aware(after, name="after")
    compiled = _compile(rrule_str, dtstart=dtstart, fallback_anchor=after)
    occurrence: dt.datetime | None = compiled.after(after, inc=False)
    return occurrence


def is_series_exhausted(
    rrule_str: str,
    after: dt.datetime,
    dtstart: dt.datetime | None = None,
) -> bool:
    """``True`` iff no occurrence of ``rrule_str`` exists strictly after ``after``.

    Equivalent to ``next_occurrence(...) is None``; see that function for
    the full contract (anchor semantics, timezone requirements, errors).
    """
    return next_occurrence(rrule_str, after, dtstart) is None
