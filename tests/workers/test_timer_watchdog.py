"""Unit tests for the task timer watchdog Celery task (EPIC-07, Gap 3).

All DB/session interactions are mocked — no real DB needed.

Patch targets use the *source* module paths for deferred imports since
_run_watchdog does its imports lazily inside the function body.
"""

from __future__ import annotations

import datetime
import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _make_entry(*, started_at: datetime.datetime) -> SimpleNamespace:
    """Build a fake TaskTimeEntry with just the fields _run_watchdog touches."""
    return SimpleNamespace(
        id=uuid.uuid7(),
        task_id=uuid.uuid7(),
        user_id=uuid.uuid7(),
        workspace_id=uuid.uuid7(),
        started_at=started_at,
        ended_at=None,
        seconds=None,
    )


def _utcnow() -> datetime.datetime:
    return datetime.datetime.now(datetime.timezone.utc)


def _build_session_mock(entries: list) -> tuple[MagicMock, AsyncMock, MagicMock]:
    """Return (mock_factory, mock_session, mock_te_repo) wired up for given entries."""
    mock_scalars = MagicMock()
    mock_scalars.all.return_value = entries
    mock_result = MagicMock()
    mock_result.scalars.return_value = mock_scalars

    mock_session = AsyncMock()
    mock_session.execute = AsyncMock(return_value=mock_result)

    mock_begin = AsyncMock()
    mock_begin.__aenter__ = AsyncMock(return_value=None)
    mock_begin.__aexit__ = AsyncMock(return_value=False)
    mock_session.begin = MagicMock(return_value=mock_begin)

    mock_factory_cm = AsyncMock()
    mock_factory_cm.__aenter__ = AsyncMock(return_value=mock_session)
    mock_factory_cm.__aexit__ = AsyncMock(return_value=False)
    mock_factory = MagicMock(return_value=mock_factory_cm)

    mock_te_repo = AsyncMock()
    mock_te_repo.close_entry = AsyncMock()
    mock_te_repo.bump_spent = AsyncMock()

    return mock_factory, mock_session, mock_te_repo


# _run_watchdog does lazy imports; patch their *source* modules so the
# deferred `from ... import ...` inside the function gets our fakes.
# The watchdog imports ``worker_session_factory as async_session_factory``
# from app.db.session, so we must patch ``worker_session_factory`` (the
# source symbol) — patching ``async_session_factory`` would have no effect.
_PATCHES = {
    "session_factory": "app.db.session.worker_session_factory",
    "te_repo_cls":     "app.modules.task.repository.TaskTimeEntryRepository",
    "get_settings":    "app.core.config.get_settings",
    "set_bypass":      "app.db.rls.set_rls_bypass",
    "reset_ctx":       "app.db.rls.reset_rls_context",
}


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_watchdog_closes_stale_entry() -> None:
    """A >12 h entry must be closed; elapsed seconds and bump_spent are called."""
    now = _utcnow()
    stale = _make_entry(started_at=now - datetime.timedelta(hours=13))

    mock_factory, _session, mock_te_repo = _build_session_mock([stale])
    fake_settings = SimpleNamespace(timer_watchdog_max_hours=12)

    with (
        patch(_PATCHES["session_factory"], mock_factory),
        patch(_PATCHES["te_repo_cls"], return_value=mock_te_repo),
        patch(_PATCHES["get_settings"], return_value=fake_settings),
        patch(_PATCHES["set_bypass"], return_value=object()),
        patch(_PATCHES["reset_ctx"]),
    ):
        # Import after patching so deferred imports inside the func pick up mocks.
        from app.workers.tasks.task_timers import _run_watchdog

        result = await _run_watchdog()

    assert result["closed"] == 1
    mock_te_repo.close_entry.assert_awaited_once()
    mock_te_repo.bump_spent.assert_awaited_once()

    call_kwargs = mock_te_repo.close_entry.await_args.kwargs
    # seconds must be positive (entry is 13 h old)
    assert call_kwargs["seconds"] > 0
    assert call_kwargs["ended_at"] is not None


@pytest.mark.asyncio
async def test_watchdog_fresh_entry_not_closed() -> None:
    """The DB query filters by started_at < cutoff; a fresh entry never appears."""
    # Model this by returning an empty list (the real query would exclude it).
    mock_factory, _session, mock_te_repo = _build_session_mock([])
    fake_settings = SimpleNamespace(timer_watchdog_max_hours=12)

    with (
        patch(_PATCHES["session_factory"], mock_factory),
        patch(_PATCHES["te_repo_cls"], return_value=mock_te_repo),
        patch(_PATCHES["get_settings"], return_value=fake_settings),
        patch(_PATCHES["set_bypass"], return_value=object()),
        patch(_PATCHES["reset_ctx"]),
    ):
        from app.workers.tasks.task_timers import _run_watchdog

        result = await _run_watchdog()

    assert result["closed"] == 0
    mock_te_repo.close_entry.assert_not_awaited()
    mock_te_repo.bump_spent.assert_not_awaited()


@pytest.mark.asyncio
async def test_watchdog_no_stale_entries_returns_zero() -> None:
    """When no running entries exist the watchdog reports closed=0."""
    mock_factory, _session, mock_te_repo = _build_session_mock([])
    fake_settings = SimpleNamespace(timer_watchdog_max_hours=12)

    with (
        patch(_PATCHES["session_factory"], mock_factory),
        patch(_PATCHES["te_repo_cls"], return_value=mock_te_repo),
        patch(_PATCHES["get_settings"], return_value=fake_settings),
        patch(_PATCHES["set_bypass"], return_value=object()),
        patch(_PATCHES["reset_ctx"]),
    ):
        from app.workers.tasks.task_timers import _run_watchdog

        result = await _run_watchdog()

    assert result["closed"] == 0


@pytest.mark.asyncio
async def test_watchdog_respects_configured_threshold() -> None:
    """With max_hours=1, a 2-hour-old entry is stale and gets closed."""
    now = _utcnow()
    stale = _make_entry(started_at=now - datetime.timedelta(hours=2))

    mock_factory, _session, mock_te_repo = _build_session_mock([stale])
    # Override threshold to 1 hour.
    fake_settings = SimpleNamespace(timer_watchdog_max_hours=1)

    with (
        patch(_PATCHES["session_factory"], mock_factory),
        patch(_PATCHES["te_repo_cls"], return_value=mock_te_repo),
        patch(_PATCHES["get_settings"], return_value=fake_settings),
        patch(_PATCHES["set_bypass"], return_value=object()),
        patch(_PATCHES["reset_ctx"]),
    ):
        from app.workers.tasks.task_timers import _run_watchdog

        result = await _run_watchdog()

    assert result["closed"] == 1
    mock_te_repo.close_entry.assert_awaited_once()
    mock_te_repo.bump_spent.assert_awaited_once()
