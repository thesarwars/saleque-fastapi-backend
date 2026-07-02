"""Exhaustive unit tests for the pure RRULE recurrence engine (EPIC-19 /
STORY-073, T1) — ``app/modules/task/recurrence.py``.

This is a hard DoD gate ("100% coverage on RRULE edge cases" per
STORY-073). No DB/network involved — every test runs against pure
functions only.

Test inventory
---------------
- Frequencies: DAILY / WEEKLY / MONTHLY / YEARLY, INTERVAL > 1.
- BYDAY: multi-day (MO,WE,FR) and the "weekdays" preset (MO,TU,WE,TH,FR).
- COUNT-bounded series: occurrences, then exhaustion.
- UNTIL-bounded series: occurrences, then exhaustion (UNTIL is inclusive).
- DST transitions: America/New_York spring-forward + fall-back, and
  Europe/London spring-forward — wall-clock time-of-day is preserved.
- Invalid RRULE strings: empty/blank, garbage, missing FREQ, unsupported
  FREQ (HOURLY/MINUTELY/SECONDLY/bogus), malformed BYDAY/INTERVAL,
  multi-clause rulesets (RDATE / two RRULE lines).
- `is_series_exhausted` true/false for both COUNT and UNTIL bounds.
- Anchor (`dtstart`) semantics: explicit `dtstart` overrides an embedded
  DTSTART line; omitting `dtstart` falls back to an embedded DTSTART line,
  and then to `after`; the "must pass a fixed series-root dtstart across
  repeated calls to correctly bound COUNT/UNTIL" contract.
- Timezone-naive `after`/`dtstart` raise `RecurrenceError`.
"""

from __future__ import annotations

import datetime as dt
from zoneinfo import ZoneInfo

import pytest
from app.modules.task.recurrence import (
    InvalidRRuleError,
    RecurrenceError,
    is_series_exhausted,
    next_occurrence,
    validate_rrule,
)

UTC = dt.UTC


def _at(y: int, m: int, d: int, h: int = 9, mi: int = 0, tzinfo: dt.tzinfo = UTC) -> dt.datetime:
    return dt.datetime(y, m, d, h, mi, tzinfo=tzinfo)


# ---------------------------------------------------------------------------
# validate_rrule — valid rules (must not raise)
# ---------------------------------------------------------------------------


class TestValidateRruleValid:
    @pytest.mark.parametrize(
        "rule",
        [
            "FREQ=DAILY",
            "FREQ=DAILY;INTERVAL=3",
            "FREQ=WEEKLY",
            "FREQ=WEEKLY;INTERVAL=2;BYDAY=MO",
            "FREQ=WEEKLY;BYDAY=MO,WE,FR",
            "FREQ=WEEKLY;BYDAY=MO,TU,WE,TH,FR",
            "FREQ=MONTHLY",
            "FREQ=MONTHLY;INTERVAL=2",
            "FREQ=MONTHLY;BYMONTHDAY=15",
            "FREQ=YEARLY",
            "FREQ=DAILY;COUNT=5",
            "FREQ=DAILY;UNTIL=20261231T235959Z",
            # lower-case FREQ is accepted (case-insensitive FREQ lookup)
            "freq=daily;count=3",
            # whitespace around the rule is tolerated
            "  FREQ=DAILY;COUNT=1  ",
        ],
    )
    def test_valid_rrules_do_not_raise(self, rule: str) -> None:
        assert validate_rrule(rule) is None

    def test_valid_rrule_with_embedded_dtstart(self) -> None:
        assert validate_rrule("DTSTART:20260101T090000Z\nFREQ=DAILY;COUNT=3") is None


# ---------------------------------------------------------------------------
# validate_rrule — invalid rules (typed error)
# ---------------------------------------------------------------------------


class TestValidateRruleInvalid:
    @pytest.mark.parametrize(
        "rule",
        [
            "",
            "   ",
            "GARBAGE",
            "not an rrule at all",
            "FREQ=BOGUS",
            "FREQ=HOURLY",
            "FREQ=HOURLY;COUNT=3",
            "FREQ=MINUTELY",
            "FREQ=SECONDLY",
            "FREQ=WEEKLY;BYDAY=MO-FR",  # ranges are not valid RFC5545 BYDAY syntax
            "FREQ=WEEKLY;BYDAY=XX",
            "FREQ=DAILY;INTERVAL=abc",
            "COUNT=5",  # missing FREQ entirely
        ],
    )
    def test_invalid_rrules_raise_invalid_rrule_error(self, rule: str) -> None:
        with pytest.raises(InvalidRRuleError):
            validate_rrule(rule)

    def test_invalid_rrule_error_is_a_recurrence_error(self) -> None:
        # InvalidRRuleError is a subclass of the base RecurrenceError so
        # callers can catch either.
        with pytest.raises(RecurrenceError):
            validate_rrule("FREQ=BOGUS")

    def test_multi_clause_rrule_set_rejected(self) -> None:
        # Two RRULE lines -> rrulestr() returns an rruleset, not a single
        # rrule; we only support one RRULE clause per task.
        text = (
            "DTSTART:20260101T090000Z\n"
            "RRULE:FREQ=DAILY;COUNT=3\n"
            "RRULE:FREQ=WEEKLY;COUNT=2"
        )
        with pytest.raises(InvalidRRuleError):
            validate_rrule(text)

    def test_rdate_ruleset_rejected(self) -> None:
        text = (
            "DTSTART:20260101T090000Z\n"
            "RRULE:FREQ=DAILY;COUNT=3\n"
            "RDATE:20260201T090000Z"
        )
        with pytest.raises(InvalidRRuleError):
            validate_rrule(text)


# ---------------------------------------------------------------------------
# next_occurrence — frequencies + INTERVAL
# ---------------------------------------------------------------------------


class TestFrequencies:
    def test_daily(self) -> None:
        root = _at(2026, 1, 1)
        assert next_occurrence("FREQ=DAILY", after=root, dtstart=root) == _at(2026, 1, 2)

    def test_daily_interval_3(self) -> None:
        root = _at(2026, 1, 1)
        assert next_occurrence("FREQ=DAILY;INTERVAL=3", after=root, dtstart=root) == _at(
            2026, 1, 4
        )

    def test_weekly(self) -> None:
        root = _at(2026, 1, 5)  # Monday
        assert next_occurrence("FREQ=WEEKLY", after=root, dtstart=root) == _at(2026, 1, 12)

    def test_weekly_interval_2(self) -> None:
        root = _at(2026, 1, 5)  # Monday
        rule = "FREQ=WEEKLY;INTERVAL=2;BYDAY=MO"
        first = next_occurrence(rule, after=root, dtstart=root)
        second = next_occurrence(rule, after=first, dtstart=root)
        assert first == _at(2026, 1, 19)
        assert second == _at(2026, 2, 2)

    def test_monthly(self) -> None:
        root = _at(2026, 1, 15)
        assert next_occurrence("FREQ=MONTHLY", after=root, dtstart=root) == _at(2026, 2, 15)

    def test_monthly_interval_2(self) -> None:
        root = _at(2026, 1, 15)
        assert next_occurrence("FREQ=MONTHLY;INTERVAL=2", after=root, dtstart=root) == _at(
            2026, 3, 15
        )

    def test_monthly_31st_skips_short_months(self) -> None:
        # Documented dateutil/RFC5545 behavior: a month-end anchor of the
        # 31st only produces occurrences in months that actually have a
        # 31st day (Feb/Apr/Jun are skipped, not clamped).
        root = _at(2026, 1, 31)
        rule = "FREQ=MONTHLY"
        first = next_occurrence(rule, after=root, dtstart=root)
        second = next_occurrence(rule, after=first, dtstart=root)
        assert first == _at(2026, 3, 31)
        assert second == _at(2026, 5, 31)

    def test_yearly(self) -> None:
        root = _at(2026, 6, 1)
        assert next_occurrence("FREQ=YEARLY", after=root, dtstart=root) == _at(2027, 6, 1)


# ---------------------------------------------------------------------------
# BYDAY — multi-day and "weekdays" preset
# ---------------------------------------------------------------------------


class TestByDay:
    def test_byday_multi_day_mo_we_fr(self) -> None:
        root = _at(2026, 1, 5)  # Monday
        rule = "FREQ=WEEKLY;BYDAY=MO,WE,FR"
        occurrences = []
        cur = root
        for _ in range(6):
            cur = next_occurrence(rule, after=cur, dtstart=root)
            assert cur is not None
            occurrences.append(cur)
        assert [o.strftime("%a") for o in occurrences] == [
            "Wed",
            "Fri",
            "Mon",
            "Wed",
            "Fri",
            "Mon",
        ]

    def test_byday_weekdays_preset_skips_weekend(self) -> None:
        # "weekdays" picker preset expands to BYDAY=MO,TU,WE,TH,FR (RFC5545
        # has no "MO-FR" range syntax — see TestValidateRruleInvalid).
        root = _at(2026, 1, 2)  # Friday
        rule = "FREQ=WEEKLY;BYDAY=MO,TU,WE,TH,FR"
        first = next_occurrence(rule, after=root, dtstart=root)
        # Saturday/Sunday (Jan 3-4) must be skipped; next is Monday Jan 5.
        assert first == _at(2026, 1, 5)
        assert first.strftime("%a") == "Mon"


# ---------------------------------------------------------------------------
# COUNT-bounded exhaustion
# ---------------------------------------------------------------------------


class TestCountBounded:
    def test_count_bounded_series_produces_exact_number_of_occurrences(self) -> None:
        root = _at(2026, 1, 5)
        rule = "FREQ=WEEKLY;COUNT=3"
        # dtstart itself is occurrence #1 (COUNT includes dtstart); two more
        # follow before exhaustion.
        first = next_occurrence(rule, after=root, dtstart=root)
        second = next_occurrence(rule, after=first, dtstart=root)
        third = next_occurrence(rule, after=second, dtstart=root)
        assert first == _at(2026, 1, 12)
        assert second == _at(2026, 1, 19)
        assert third is None

    def test_count_one_is_immediately_exhausted_after_dtstart(self) -> None:
        root = _at(2026, 1, 5)
        rule = "FREQ=DAILY;COUNT=1"
        assert next_occurrence(rule, after=root, dtstart=root) is None

    def test_is_series_exhausted_count_false_then_true(self) -> None:
        root = _at(2026, 1, 5)
        rule = "FREQ=WEEKLY;COUNT=2"
        assert is_series_exhausted(rule, after=root, dtstart=root) is False
        second = next_occurrence(rule, after=root, dtstart=root)
        assert second == _at(2026, 1, 12)
        assert is_series_exhausted(rule, after=second, dtstart=root) is True


# ---------------------------------------------------------------------------
# UNTIL-bounded exhaustion
# ---------------------------------------------------------------------------


class TestUntilBounded:
    def test_until_bounded_series_stops_after_boundary(self) -> None:
        root = _at(2026, 1, 1)
        rule = "FREQ=DAILY;UNTIL=20260104T090000Z"
        occurrences = []
        cur = root
        for _ in range(6):
            nxt = next_occurrence(rule, after=cur, dtstart=root)
            if nxt is None:
                break
            occurrences.append(nxt)
            cur = nxt
        assert occurrences == [_at(2026, 1, 2), _at(2026, 1, 3), _at(2026, 1, 4)]

    def test_until_is_inclusive_of_boundary_instant(self) -> None:
        # UNTIL=Jan 4 09:00 with a daily 09:00 rule includes Jan 4 itself.
        root = _at(2026, 1, 1)
        rule = "FREQ=DAILY;UNTIL=20260104T090000Z"
        last = next_occurrence(rule, after=_at(2026, 1, 3), dtstart=root)
        assert last == _at(2026, 1, 4)
        assert next_occurrence(rule, after=last, dtstart=root) is None

    def test_is_series_exhausted_until_false_then_true(self) -> None:
        root = _at(2026, 1, 1)
        rule = "FREQ=DAILY;UNTIL=20260102T090000Z"
        assert is_series_exhausted(rule, after=root, dtstart=root) is False
        last = next_occurrence(rule, after=root, dtstart=root)
        assert is_series_exhausted(rule, after=last, dtstart=root) is True

    def test_is_series_exhausted_true_when_after_is_past_until(self) -> None:
        root = _at(2026, 1, 1)
        rule = "FREQ=DAILY;UNTIL=20260102T090000Z"
        assert is_series_exhausted(rule, after=_at(2026, 6, 1), dtstart=root) is True


# ---------------------------------------------------------------------------
# DST transitions
# ---------------------------------------------------------------------------


class TestDstTransitions:
    def test_spring_forward_new_york_preserves_wall_clock(self) -> None:
        # America/New_York DST begins 2026-03-08 02:00 -> 03:00 local.
        tz = ZoneInfo("America/New_York")
        root = dt.datetime(2026, 3, 6, 9, 0, tzinfo=tz)  # Friday before
        rule = "FREQ=DAILY"
        cur = root
        seen = []
        for _ in range(6):
            cur = next_occurrence(rule, after=cur, dtstart=root)
            assert cur is not None
            seen.append(cur)

        # Wall-clock time-of-day (09:00) is preserved on every occurrence,
        # including the transition day itself.
        assert all(o.hour == 9 and o.minute == 0 for o in seen)

        before = seen[0]  # 2026-03-07, still EST (UTC-5)
        on_transition = seen[1]  # 2026-03-08, now EDT (UTC-4)
        after = seen[2]  # 2026-03-09, EDT (UTC-4)
        assert before.utcoffset() == dt.timedelta(hours=-5)
        assert on_transition.utcoffset() == dt.timedelta(hours=-4)
        assert after.utcoffset() == dt.timedelta(hours=-4)

        # The absolute (UTC) instant shifts by an hour across the
        # transition even though local wall-clock time did not.
        assert on_transition.astimezone(UTC) - before.astimezone(UTC) == dt.timedelta(hours=23)

    def test_fall_back_new_york_preserves_wall_clock(self) -> None:
        # America/New_York DST ends 2026-11-01 02:00 -> 01:00 local.
        tz = ZoneInfo("America/New_York")
        root = dt.datetime(2026, 10, 30, 9, 0, tzinfo=tz)  # Friday before
        rule = "FREQ=DAILY"
        cur = root
        seen = []
        for _ in range(6):
            cur = next_occurrence(rule, after=cur, dtstart=root)
            assert cur is not None
            seen.append(cur)

        assert all(o.hour == 9 and o.minute == 0 for o in seen)

        before = seen[0]  # 2026-10-31, still EDT (UTC-4)
        on_transition = seen[1]  # 2026-11-01, now EST (UTC-5)
        after = seen[2]  # 2026-11-02, EST (UTC-5)
        assert before.utcoffset() == dt.timedelta(hours=-4)
        assert on_transition.utcoffset() == dt.timedelta(hours=-5)
        assert after.utcoffset() == dt.timedelta(hours=-5)

        # Falling back adds an hour to the absolute gap between local days.
        assert on_transition.astimezone(UTC) - before.astimezone(UTC) == dt.timedelta(hours=25)

    def test_spring_forward_london_preserves_wall_clock(self) -> None:
        # Europe/London BST begins 2026-03-29 01:00 -> 02:00 local.
        tz = ZoneInfo("Europe/London")
        root = dt.datetime(2026, 3, 27, 9, 0, tzinfo=tz)  # Friday before
        rule = "FREQ=DAILY"
        cur = root
        seen = []
        for _ in range(4):
            cur = next_occurrence(rule, after=cur, dtstart=root)
            assert cur is not None
            seen.append(cur)

        assert all(o.hour == 9 and o.minute == 0 for o in seen)
        before = seen[0]  # 2026-03-28, GMT (UTC+0)
        on_transition = seen[1]  # 2026-03-29, now BST (UTC+1)
        assert before.utcoffset() == dt.timedelta(hours=0)
        assert on_transition.utcoffset() == dt.timedelta(hours=1)

    def test_dst_weekly_byday_series_stays_on_correct_weekday(self) -> None:
        # A weekly BYDAY rule crossing a DST boundary must still land on
        # the right calendar weekday with the wall-clock time preserved.
        tz = ZoneInfo("America/New_York")
        root = dt.datetime(2026, 3, 2, 9, 0, tzinfo=tz)  # Monday
        rule = "FREQ=WEEKLY;BYDAY=MO"
        first = next_occurrence(rule, after=root, dtstart=root)  # 2026-03-09
        second = next_occurrence(rule, after=first, dtstart=root)  # 2026-03-16
        assert first.date() == dt.date(2026, 3, 9)
        assert second.date() == dt.date(2026, 3, 16)
        assert first.hour == 9 and second.hour == 9
        # DST began 2026-03-08, so both occurrences (after it) are EDT.
        assert first.utcoffset() == dt.timedelta(hours=-4)
        assert second.utcoffset() == dt.timedelta(hours=-4)


# ---------------------------------------------------------------------------
# Anchor (dtstart) semantics
# ---------------------------------------------------------------------------


class TestAnchorSemantics:
    def test_explicit_dtstart_overrides_embedded_dtstart_line(self) -> None:
        embedded = "DTSTART:20260601T090000Z\nFREQ=DAILY;COUNT=3"
        override = _at(2026, 1, 1)
        result = next_occurrence(embedded, after=override, dtstart=override)
        assert result == _at(2026, 1, 2)

    def test_embedded_dtstart_used_when_no_explicit_dtstart_given(self) -> None:
        embedded = "DTSTART:20260601T090000Z\nFREQ=DAILY;COUNT=3"
        result = next_occurrence(embedded, after=_at(2026, 6, 1))
        assert result == _at(2026, 6, 2)

    def test_omitting_dtstart_falls_back_to_after_as_anchor(self) -> None:
        # No embedded DTSTART and no explicit dtstart -> `after` itself is
        # used as the anchor for that single call.
        anchor = _at(2026, 1, 1)
        result = next_occurrence("FREQ=DAILY;COUNT=2", after=anchor)
        assert result == _at(2026, 1, 2)

    def test_omitting_dtstart_across_repeated_calls_does_not_bound_count(self) -> None:
        # Documented footgun: each call re-anchors COUNT/UNTIL to its own
        # `after` value when `dtstart` is omitted, so a COUNT-bounded
        # series never actually exhausts if the caller forgets to pass a
        # fixed series-root `dtstart` on every call. Real callers (the
        # spawn worker) MUST always pass the series root as `dtstart`.
        rule = "FREQ=DAILY;COUNT=2"
        cur = _at(2026, 1, 1)
        for _ in range(5):
            cur = next_occurrence(rule, after=cur)
            assert cur is not None  # never exhausts without a fixed dtstart

    def test_fixed_series_root_dtstart_correctly_bounds_count_across_calls(self) -> None:
        # The correct usage pattern: always pass the same series-root
        # dtstart, only `after` (the cursor) advances.
        root = _at(2026, 1, 1)
        rule = "FREQ=DAILY;COUNT=2"
        first = next_occurrence(rule, after=root, dtstart=root)
        assert first == _at(2026, 1, 2)
        second = next_occurrence(rule, after=first, dtstart=root)
        assert second is None


# ---------------------------------------------------------------------------
# Timezone-naive input rejection
# ---------------------------------------------------------------------------


class TestNaiveDatetimeRejected:
    def test_naive_after_raises_recurrence_error(self) -> None:
        with pytest.raises(RecurrenceError):
            next_occurrence("FREQ=DAILY", after=dt.datetime(2026, 1, 1))

    def test_naive_dtstart_raises_recurrence_error(self) -> None:
        with pytest.raises(RecurrenceError):
            next_occurrence(
                "FREQ=DAILY",
                after=_at(2026, 1, 1),
                dtstart=dt.datetime(2026, 1, 1),
            )

    def test_is_series_exhausted_naive_after_raises(self) -> None:
        with pytest.raises(RecurrenceError):
            is_series_exhausted("FREQ=DAILY", after=dt.datetime(2026, 1, 1))


# ---------------------------------------------------------------------------
# next_occurrence / is_series_exhausted also validate the RRULE itself
# ---------------------------------------------------------------------------


class TestNextOccurrencePropagatesInvalidRRule:
    def test_next_occurrence_raises_on_malformed_rrule(self) -> None:
        with pytest.raises(InvalidRRuleError):
            next_occurrence("FREQ=BOGUS", after=_at(2026, 1, 1))

    def test_is_series_exhausted_raises_on_malformed_rrule(self) -> None:
        with pytest.raises(InvalidRRuleError):
            is_series_exhausted("FREQ=HOURLY", after=_at(2026, 1, 1))


# ---------------------------------------------------------------------------
# Unbounded series never report exhausted
# ---------------------------------------------------------------------------


class TestUnboundedSeriesNeverExhausted:
    def test_unbounded_daily_series_far_in_the_future(self) -> None:
        root = _at(2026, 1, 1)
        far_future = _at(2099, 1, 1)
        assert is_series_exhausted("FREQ=DAILY", after=far_future, dtstart=root) is False
        assert next_occurrence("FREQ=DAILY", after=far_future, dtstart=root) == _at(2099, 1, 2)
