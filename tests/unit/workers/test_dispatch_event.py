"""Unit tests for the integrations.dispatch_event Celery task — EPIC-24, STORY-075 (T8).

Test inventory
--------------
 1.  test_dispatch_event_calls_notify_for_slack    — async helper calls svc.notify for 'slack'.
 2.  test_dispatch_event_returns_dispatched_dict   — returns dict with dispatched=True.
 3.  test_dispatch_event_passes_correct_args       — ws_id/org_id/event_kind/payload forwarded.
 4.  test_dispatch_event_resilient_for_disconnected — IntegrationService.notify silently no-ops when
                                                      row disconnected (no retry triggered).
 5.  test_dispatch_event_retries_on_unexpected_error — unhandled exception triggers task.retry().

All tests operate on the async helper ``_dispatch_event_async`` directly so we
avoid invoking ``asyncio.run()`` from within an already-running event loop.

Tokens are NEVER logged in these tests.
"""

from __future__ import annotations

import uuid
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from app.workers.tasks.integrations import _dispatch_event_async

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

_WS_ID = uuid.uuid7()
_ORG_ID = uuid.uuid7()


def _make_task_mock() -> MagicMock:
    """Stub Celery task self argument."""
    task = MagicMock()
    task.retry = MagicMock(side_effect=Exception("retry triggered"))
    return task


def _make_session_context(svc: AsyncMock) -> tuple[Any, Any]:
    """Build mock worker_session_factory and IntegrationService class for patching."""
    mock_session = AsyncMock()

    # session.begin() must be an async context manager
    begin_cm = MagicMock()
    begin_cm.__aenter__ = AsyncMock(return_value=None)
    begin_cm.__aexit__ = AsyncMock(return_value=False)
    mock_session.begin = MagicMock(return_value=begin_cm)

    # worker_session_factory() must be an async context manager yielding the session
    factory_cm = MagicMock()
    factory_cm.__aenter__ = AsyncMock(return_value=mock_session)
    factory_cm.__aexit__ = AsyncMock(return_value=False)
    mock_factory = MagicMock(return_value=factory_cm)

    return mock_factory, mock_session


# ===========================================================================
# Tests
# ===========================================================================


class TestDispatchEventAsync:
    @pytest.mark.asyncio
    async def test_dispatch_event_calls_notify_for_slack(self) -> None:
        mock_svc = AsyncMock()
        mock_svc.notify = AsyncMock(return_value=None)
        mock_factory, _ = _make_session_context(mock_svc)

        with (
            patch("app.workers.tasks.integrations.worker_session_factory", mock_factory),
            patch(
                "app.modules.integration.service.IntegrationService",
                return_value=mock_svc,
            ),
            patch("app.workers.tasks.integrations.set_rls_bypass", return_value=object()),
            patch("app.workers.tasks.integrations.reset_rls_context"),
        ):
            result = await _dispatch_event_async(
                workspace_id=str(_WS_ID),
                organization_id=str(_ORG_ID),
                event_kind="deal.stage_changed",
                payload={"deal_name": "Test Deal"},
                task=_make_task_mock(),
            )

        assert result["dispatched"] is True
        assert result["event_kind"] == "deal.stage_changed"
        assert result["workspace_id"] == str(_WS_ID)
        mock_svc.notify.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_dispatch_event_returns_dispatched_dict(self) -> None:
        mock_svc = AsyncMock()
        mock_svc.notify = AsyncMock(return_value=None)
        mock_factory, _ = _make_session_context(mock_svc)

        with (
            patch("app.workers.tasks.integrations.worker_session_factory", mock_factory),
            patch(
                "app.modules.integration.service.IntegrationService",
                return_value=mock_svc,
            ),
            patch("app.workers.tasks.integrations.set_rls_bypass", return_value=object()),
            patch("app.workers.tasks.integrations.reset_rls_context"),
        ):
            result = await _dispatch_event_async(
                workspace_id=str(_WS_ID),
                organization_id=str(_ORG_ID),
                event_kind="deal.won",
                payload={},
                task=_make_task_mock(),
            )

        assert isinstance(result, dict)
        assert result["dispatched"] is True
        assert "workspace_id" in result
        assert "event_kind" in result

    @pytest.mark.asyncio
    async def test_dispatch_event_passes_correct_args(self) -> None:
        mock_svc = AsyncMock()
        mock_svc.notify = AsyncMock(return_value=None)
        mock_factory, _ = _make_session_context(mock_svc)
        payload = {"deal_name": "Acme Corp", "amount_cents": 50000}

        with (
            patch("app.workers.tasks.integrations.worker_session_factory", mock_factory),
            patch(
                "app.modules.integration.service.IntegrationService",
                return_value=mock_svc,
            ),
            patch("app.workers.tasks.integrations.set_rls_bypass", return_value=object()),
            patch("app.workers.tasks.integrations.reset_rls_context"),
        ):
            await _dispatch_event_async(
                workspace_id=str(_WS_ID),
                organization_id=str(_ORG_ID),
                event_kind="deal.lost",
                payload=payload,
                task=_make_task_mock(),
            )

        call_kwargs = mock_svc.notify.call_args.kwargs
        assert call_kwargs["workspace_id"] == _WS_ID
        assert call_kwargs["organization_id"] == _ORG_ID
        assert call_kwargs["kind"] == "slack"
        assert call_kwargs["event_kind"] == "deal.lost"
        assert call_kwargs["payload"] == payload

    @pytest.mark.asyncio
    async def test_dispatch_event_resilient_for_disconnected(self) -> None:
        """svc.notify returns silently (no-op) when slack is disconnected —
        the task must succeed without triggering retry."""
        mock_svc = AsyncMock()
        mock_svc.notify = AsyncMock(return_value=None)  # silent no-op
        mock_factory, _ = _make_session_context(mock_svc)
        task = _make_task_mock()

        with (
            patch("app.workers.tasks.integrations.worker_session_factory", mock_factory),
            patch(
                "app.modules.integration.service.IntegrationService",
                return_value=mock_svc,
            ),
            patch("app.workers.tasks.integrations.set_rls_bypass", return_value=object()),
            patch("app.workers.tasks.integrations.reset_rls_context"),
        ):
            result = await _dispatch_event_async(
                workspace_id=str(_WS_ID),
                organization_id=str(_ORG_ID),
                event_kind="deal.won",
                payload={},
                task=task,
            )

        # task.retry should NOT have been called
        task.retry.assert_not_called()
        assert result["dispatched"] is True

    @pytest.mark.asyncio
    async def test_dispatch_event_retries_on_unexpected_error(self) -> None:
        """An unhandled exception causes task.retry() to be called."""
        mock_svc = AsyncMock()
        mock_svc.notify = AsyncMock(side_effect=RuntimeError("DB exploded"))
        mock_factory, _ = _make_session_context(mock_svc)
        task = _make_task_mock()

        with (
            patch("app.workers.tasks.integrations.worker_session_factory", mock_factory),
            patch(
                "app.modules.integration.service.IntegrationService",
                return_value=mock_svc,
            ),
            patch("app.workers.tasks.integrations.set_rls_bypass", return_value=object()),
            patch("app.workers.tasks.integrations.reset_rls_context"),
            pytest.raises(Exception, match="retry triggered"),
        ):
            await _dispatch_event_async(
                workspace_id=str(_WS_ID),
                organization_id=str(_ORG_ID),
                event_kind="deal.stage_changed",
                payload={},
                task=task,
            )

        task.retry.assert_called_once()
