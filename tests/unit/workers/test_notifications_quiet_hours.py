"""STORY-045 T7: quiet-hours evaluation, including crossing midnight.

`_is_in_quiet_hours` already shipped in STORY-044; this test pins its behaviour
(no production change). Time is frozen by patching datetime.datetime, which the
function imports locally as `from datetime import UTC, datetime`.
"""

from __future__ import annotations

import datetime
from datetime import time
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from app.workers.tasks.notifications import _is_in_quiet_hours


class _Frozen(datetime.datetime):
    """datetime subclass whose .now() returns a fixed instant."""

    _now: datetime.datetime | None = None

    @classmethod
    def now(cls, tz=None):  # noqa: ANN001, ANN206
        assert cls._now is not None
        return cls._now if tz is None else cls._now.astimezone(tz)


def _utc(hour: int, minute: int = 0) -> datetime.datetime:
    return datetime.datetime(2026, 6, 21, hour, minute, tzinfo=datetime.UTC)


def _pref(start, end, tz: str = "UTC") -> SimpleNamespace:
    return SimpleNamespace(quiet_hours_start=start, quiet_hours_end=end, timezone=tz)


def _eval(now_dt: datetime.datetime, pref) -> bool:
    _Frozen._now = now_dt
    with patch("datetime.datetime", _Frozen):
        return _is_in_quiet_hours(pref)


# ── Overnight range (crosses midnight): 22:00 – 07:00 ─────────────────────────


def test_overnight_true_before_midnight() -> None:
    assert _eval(_utc(23, 30), _pref(time(22, 0), time(7, 0))) is True


def test_overnight_true_after_midnight() -> None:
    assert _eval(_utc(3, 0), _pref(time(22, 0), time(7, 0))) is True


def test_overnight_false_midday() -> None:
    assert _eval(_utc(12, 0), _pref(time(22, 0), time(7, 0))) is False


def test_overnight_boundary_start_inclusive() -> None:
    assert _eval(_utc(22, 0), _pref(time(22, 0), time(7, 0))) is True


def test_overnight_boundary_end_exclusive() -> None:
    assert _eval(_utc(7, 0), _pref(time(22, 0), time(7, 0))) is False


# ── Same-day range: 09:00 – 17:00 ─────────────────────────────────────────────


def test_sameday_true_inside() -> None:
    assert _eval(_utc(13, 0), _pref(time(9, 0), time(17, 0))) is True


def test_sameday_false_outside() -> None:
    assert _eval(_utc(8, 0), _pref(time(9, 0), time(17, 0))) is False


# ── Unset bounds → never quiet ────────────────────────────────────────────────


@pytest.mark.parametrize(
    "pref",
    [_pref(None, time(7, 0)), _pref(time(22, 0), None), _pref(None, None)],
)
def test_none_bounds_false(pref) -> None:
    assert _eval(_utc(3, 0), pref) is False


# ── Timezone is honoured ──────────────────────────────────────────────────────


def test_timezone_conversion() -> None:
    # 02:00 UTC is 22:00 the previous day in America/New_York (EDT, UTC-4 in June),
    # which falls inside a 22:00–07:00 overnight quiet window.
    assert _eval(_utc(2, 0), _pref(time(22, 0), time(7, 0), tz="America/New_York")) is True
