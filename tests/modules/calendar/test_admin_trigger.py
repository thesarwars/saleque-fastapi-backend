"""Unit tests for ``CalendarService.admin_trigger`` — EPIC-19, STORY-072 (T11).

Placed under ``tests/modules/calendar/`` (allowed test location for T11) —
mirrors the mocking approach in ``tests/unit/modules/calendar/
test_service_oauth.py`` (no real DB/Redis/network/Celery broker): the
repository is monkeypatched directly on the service instance, and the two
Celery entry points (``poll_calendar_inbound`` / ``enqueue_task_sync``) are
patched at their source module, ``app.workers.tasks.calendar_sync`` — this
works because ``admin_trigger`` imports them LOCALLY (at call time, to avoid
a circular import with that module), so the patched objects are what it
actually picks up.

Test inventory
---------------
1. 422 when Google Calendar sync is not configured — neither the inbound
   poll nor any outbound reconcile is enqueued, and the workspace mapping
   repository is never queried.
2. Happy path with zero live mappings in the workspace — the inbound poll is
   still enqueued (global sweep, not workspace-scoped) but zero outbound
   reconciles are enqueued; the returned summary reflects both counts.
3. Happy path with several live mappings — exactly ONE
   ``calendar.sync_task_outbound`` enqueue per mapping, each with that
   mapping's own task_id/workspace_id/organization_id/user_id (bounded to
   *this* workspace, never a cross-workspace scan) — asserted via
   ``CalendarEventSyncRepository.list_for_workspace`` being called with the
   caller's workspace_id and ``enqueue_task_sync`` being called once per
   mapping with the right arguments.
4. The workspace-mapping repository read is scoped to the caller's
   workspace_id (never omitted / never a different workspace).
"""

from __future__ import annotations

import uuid
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from app.core.config import Settings
from app.core.exceptions import AppError
from app.modules.calendar.schemas import CalendarAdminSyncResponse
from app.modules.calendar.service import CalendarService
from cryptography.fernet import Fernet

pytestmark = pytest.mark.asyncio

_SERVICE_MODULE = "app.modules.calendar.service"
_WORKER_MODULE = "app.workers.tasks.calendar_sync"


# ---------------------------------------------------------------------------
# Fixtures — mirrors tests/unit/modules/calendar/test_service_oauth.py
# ---------------------------------------------------------------------------


@pytest.fixture
def fernet_key() -> str:
    return Fernet.generate_key().decode()


@pytest.fixture
def enabled_settings(fernet_key: str) -> Settings:
    return Settings(
        JWT_SECRET="test-jwt-secret-32chars-minimum!!",
        TOKEN_ENCRYPTION_KEY=fernet_key,
        GOOGLE_OAUTH_CLIENT_ID="test-client-id",
        GOOGLE_OAUTH_CLIENT_SECRET="test-client-secret",
        GOOGLE_CALENDAR_REDIRECT_URI="http://localhost:8000/api/internal/calendar/google/callback",
        FRONTEND_URL="http://localhost:3000",
    )


@pytest.fixture
def disabled_settings(fernet_key: str) -> Settings:
    return Settings(
        JWT_SECRET="test-jwt-secret-32chars-minimum!!",
        TOKEN_ENCRYPTION_KEY=fernet_key,
        GOOGLE_OAUTH_CLIENT_ID="",
        GOOGLE_OAUTH_CLIENT_SECRET="",
        GOOGLE_CALENDAR_REDIRECT_URI="",
        FRONTEND_URL="http://localhost:3000",
    )


@pytest.fixture
def mock_session() -> AsyncMock:
    return AsyncMock()


@pytest.fixture
def mock_redis() -> AsyncMock:
    return AsyncMock()


def _make_service(session: AsyncMock, settings: Settings, redis: AsyncMock) -> CalendarService:
    return CalendarService(session, settings=settings, redis=redis)


def _make_mapping(
    *, workspace_id: uuid.UUID, organization_id: uuid.UUID
) -> MagicMock:
    """A MagicMock standing in for a live ``calendar_events_sync`` row."""
    mapping = MagicMock()
    mapping.task_id = uuid.uuid7()
    mapping.workspace_id = workspace_id
    mapping.organization_id = organization_id
    mapping.user_id = uuid.uuid7()
    return mapping


# ---------------------------------------------------------------------------
# 1. 422 when disabled
# ---------------------------------------------------------------------------


async def test_422_when_disabled_nothing_enqueued(
    mock_session: AsyncMock, mock_redis: AsyncMock, disabled_settings: Settings
) -> None:
    svc = _make_service(mock_session, disabled_settings, mock_redis)
    svc._event_sync.list_for_workspace = AsyncMock()

    with (
        patch(f"{_WORKER_MODULE}.poll_calendar_inbound") as mock_poll,
        patch(f"{_WORKER_MODULE}.enqueue_task_sync") as mock_enqueue_outbound,
        pytest.raises(AppError) as exc_info,
    ):
        await svc.admin_trigger(workspace_id=uuid.uuid7())

    assert exc_info.value.status_code == 422
    svc._event_sync.list_for_workspace.assert_not_awaited()
    mock_poll.delay.assert_not_called()
    mock_enqueue_outbound.assert_not_called()


# ---------------------------------------------------------------------------
# 2. Happy path, zero mappings — inbound still enqueued, zero outbound
# ---------------------------------------------------------------------------


async def test_happy_path_zero_mappings_still_enqueues_inbound(
    mock_session: AsyncMock, mock_redis: AsyncMock, enabled_settings: Settings
) -> None:
    svc = _make_service(mock_session, enabled_settings, mock_redis)
    workspace_id = uuid.uuid7()
    svc._event_sync.list_for_workspace = AsyncMock(return_value=[])

    with (
        patch(f"{_WORKER_MODULE}.poll_calendar_inbound") as mock_poll,
        patch(f"{_WORKER_MODULE}.enqueue_task_sync") as mock_enqueue_outbound,
    ):
        result = await svc.admin_trigger(workspace_id=workspace_id)

    assert result == CalendarAdminSyncResponse(
        inbound_poll_enqueued=True, outbound_reconcile_enqueued=0
    )
    mock_poll.delay.assert_called_once_with()
    mock_enqueue_outbound.assert_not_called()
    svc._event_sync.list_for_workspace.assert_awaited_once_with(workspace_id=workspace_id)


# ---------------------------------------------------------------------------
# 3-4. Happy path, several mappings — one outbound enqueue per mapping,
#      bounded to the caller's workspace
# ---------------------------------------------------------------------------


async def test_happy_path_enqueues_one_outbound_reconcile_per_mapping(
    mock_session: AsyncMock, mock_redis: AsyncMock, enabled_settings: Settings
) -> None:
    svc = _make_service(mock_session, enabled_settings, mock_redis)
    workspace_id = uuid.uuid7()
    organization_id = uuid.uuid7()
    mappings = [
        _make_mapping(workspace_id=workspace_id, organization_id=organization_id)
        for _ in range(3)
    ]
    svc._event_sync.list_for_workspace = AsyncMock(return_value=mappings)

    with (
        patch(f"{_WORKER_MODULE}.poll_calendar_inbound") as mock_poll,
        patch(f"{_WORKER_MODULE}.enqueue_task_sync") as mock_enqueue_outbound,
    ):
        result = await svc.admin_trigger(workspace_id=workspace_id)

    # Bounded to THIS workspace — the repository read itself is the bound.
    svc._event_sync.list_for_workspace.assert_awaited_once_with(workspace_id=workspace_id)

    # Global inbound sweep enqueued exactly once, no arguments.
    mock_poll.delay.assert_called_once_with()

    # Exactly one outbound reconcile per mapping, each with that mapping's
    # own ids — never a cross-workspace value, never batched into one call.
    assert mock_enqueue_outbound.call_count == 3
    seen_task_ids = set()
    for mapping, call in zip(mappings, mock_enqueue_outbound.call_args_list, strict=True):
        args, kwargs = call
        assert args == (mapping.task_id, mapping.workspace_id, mapping.organization_id)
        assert kwargs == {"assignee_user_id": mapping.user_id}
        assert args[1] == workspace_id  # bounded to the caller's workspace
        seen_task_ids.add(args[0])
    assert seen_task_ids == {m.task_id for m in mappings}

    assert result == CalendarAdminSyncResponse(
        inbound_poll_enqueued=True, outbound_reconcile_enqueued=3
    )
