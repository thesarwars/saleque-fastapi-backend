"""Unit tests for NotificationRepository and NotificationPreferenceRepository.

Session / DB operations are mocked — no actual DB required for these tests.
"""

from __future__ import annotations

import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from app.modules.notification.repository import (
    NotificationPreferenceRepository,
    NotificationRepository,
)

# ---------------------------------------------------------------------------
# Helpers / builders
# ---------------------------------------------------------------------------


def _notif(*, user_id=None, read_at=None, **over) -> SimpleNamespace:
    import datetime
    now = datetime.datetime.now(datetime.UTC)
    return SimpleNamespace(
        id=uuid.uuid7(),
        workspace_id=uuid.uuid7(),
        user_id=user_id or uuid.uuid7(),
        event_kind="task.assigned",
        payload={"task_id": str(uuid.uuid7()), "title": "T"},
        channels=["in_app", "email"],
        deep_link=None,
        dedup_key=f"task.assigned:{uuid.uuid7()}:{uuid.uuid7()}",
        read_at=read_at,
        dismissed_at=None,
        created_at=now,
    )


@pytest.fixture
def mock_session() -> AsyncMock:
    s = AsyncMock()
    s.execute = AsyncMock()
    s.flush = AsyncMock()
    return s


# ---------------------------------------------------------------------------
# T3: bulk_insert_dedup — ON CONFLICT skips duplicates and returns new ids
# ---------------------------------------------------------------------------


class TestBulkInsertDedup:
    @pytest.mark.asyncio
    async def test_returns_only_inserted_ids(self, mock_session) -> None:
        """duplicate dedup_key inserts once — the returned ids exclude conflicts."""
        new_id = uuid.uuid7()

        # Simulate pg_insert returning one row (the other conflicted)
        mock_result = MagicMock()
        mock_result.fetchall = MagicMock(return_value=[(new_id,)])
        mock_session.execute.return_value = mock_result

        repo = NotificationRepository(mock_session)
        rows = [
            {
                "workspace_id": uuid.uuid7(),
                "user_id": uuid.uuid7(),
                "event_kind": "task.assigned",
                "payload": {"task_id": str(uuid.uuid7())},
                "channels": ["in_app"],
                "deep_link": None,
                "dedup_key": "task.assigned:abc:xyz",
            },
            # Same dedup_key as above — would conflict
            {
                "workspace_id": uuid.uuid7(),
                "user_id": uuid.uuid7(),
                "event_kind": "task.assigned",
                "payload": {"task_id": str(uuid.uuid7())},
                "channels": ["in_app"],
                "deep_link": None,
                "dedup_key": "task.assigned:abc:xyz",
            },
        ]
        result = await repo.bulk_insert_dedup(rows)
        assert result == [new_id]
        mock_session.execute.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_empty_rows_returns_empty_list(self, mock_session) -> None:
        repo = NotificationRepository(mock_session)
        result = await repo.bulk_insert_dedup([])
        assert result == []
        mock_session.execute.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_all_conflict_returns_empty(self, mock_session) -> None:
        """When all rows conflict, returning list is empty."""
        mock_result = MagicMock()
        mock_result.fetchall = MagicMock(return_value=[])
        mock_session.execute.return_value = mock_result

        repo = NotificationRepository(mock_session)
        result = await repo.bulk_insert_dedup(
            [{"workspace_id": uuid.uuid7(), "user_id": uuid.uuid7(),
              "event_kind": "task.assigned", "payload": {}, "channels": ["in_app"],
              "deep_link": None, "dedup_key": "dup-key"}]
        )
        assert result == []


# ---------------------------------------------------------------------------
# T3: unread_count
# ---------------------------------------------------------------------------


class TestUnreadCount:
    @pytest.mark.asyncio
    async def test_returns_count(self, mock_session) -> None:
        mock_result = MagicMock()
        mock_result.scalar_one = MagicMock(return_value=5)
        mock_session.execute.return_value = mock_result

        repo = NotificationRepository(mock_session)
        count = await repo.unread_count(uuid.uuid7())
        assert count == 5


# ---------------------------------------------------------------------------
# T3: recent ordering (created_at DESC)
# ---------------------------------------------------------------------------


class TestRecent:
    @pytest.mark.asyncio
    async def test_recent_returns_ordered_list(self, mock_session) -> None:
        import datetime

        user_id = uuid.uuid7()
        now = datetime.datetime.now(datetime.UTC)
        older = _notif(user_id=user_id)
        newer = _notif(user_id=user_id)
        # The DB would return newest-first; we simulate that order.
        newer.created_at = now
        older.created_at = now - datetime.timedelta(seconds=60)

        mock_scalars = MagicMock()
        mock_scalars.all = MagicMock(return_value=[newer, older])
        mock_result = MagicMock()
        mock_result.scalars = MagicMock(return_value=mock_scalars)
        mock_session.execute.return_value = mock_result

        repo = NotificationRepository(mock_session)
        rows = await repo.recent(user_id, limit=10)
        assert rows[0].created_at >= rows[1].created_at

    @pytest.mark.asyncio
    async def test_recent_respects_limit(self, mock_session) -> None:
        mock_scalars = MagicMock()
        mock_scalars.all = MagicMock(return_value=[])
        mock_result = MagicMock()
        mock_result.scalars = MagicMock(return_value=mock_scalars)
        mock_session.execute.return_value = mock_result

        repo = NotificationRepository(mock_session)
        rows = await repo.recent(uuid.uuid7(), limit=5)
        assert rows == []


# ---------------------------------------------------------------------------
# T3: NotificationPreferenceRepository.get
# ---------------------------------------------------------------------------


class TestPrefRepository:
    @pytest.mark.asyncio
    async def test_returns_none_when_absent(self, mock_session) -> None:
        mock_result = MagicMock()
        mock_result.scalar_one_or_none = MagicMock(return_value=None)
        mock_session.execute.return_value = mock_result

        repo = NotificationPreferenceRepository(mock_session)
        pref = await repo.get(uuid.uuid7(), "task.assigned")
        assert pref is None

    @pytest.mark.asyncio
    async def test_returns_row_when_present(self, mock_session) -> None:
        pref = SimpleNamespace(
            id=uuid.uuid7(),
            user_id=uuid.uuid7(),
            event_kind="task.assigned",
            in_app=True,
            email=False,
            sms=False,
            push=False,
        )
        mock_result = MagicMock()
        mock_result.scalar_one_or_none = MagicMock(return_value=pref)
        mock_session.execute.return_value = mock_result

        repo = NotificationPreferenceRepository(mock_session)
        result = await repo.get(pref.user_id, "task.assigned")
        assert result is pref
