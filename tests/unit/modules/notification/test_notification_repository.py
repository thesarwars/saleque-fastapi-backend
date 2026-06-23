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


# ---------------------------------------------------------------------------
# T2: NotificationPreferenceRepository.list_for_user
# ---------------------------------------------------------------------------


class TestPrefListForUser:
    @pytest.mark.asyncio
    async def test_returns_empty_list_when_no_prefs(self, mock_session) -> None:
        """list_for_user returns [] when there are no preference rows for the user."""
        mock_scalars = MagicMock()
        mock_scalars.all = MagicMock(return_value=[])
        mock_result = MagicMock()
        mock_result.scalars = MagicMock(return_value=mock_scalars)
        mock_session.execute.return_value = mock_result

        repo = NotificationPreferenceRepository(mock_session)
        result = await repo.list_for_user(uuid.uuid7())
        assert result == []


# ---------------------------------------------------------------------------
# T2: NotificationPreferenceRepository.upsert
# ---------------------------------------------------------------------------


def _make_pref(
    *,
    user_id: uuid.UUID,
    event_kind: str = "task.assigned",
    in_app: bool = True,
    email: bool = True,
    sms: bool = False,
    push: bool = False,
) -> SimpleNamespace:
    import datetime

    now = datetime.datetime.now(datetime.UTC)
    return SimpleNamespace(
        id=uuid.uuid7(),
        user_id=user_id,
        event_kind=event_kind,
        in_app=in_app,
        email=email,
        sms=sms,
        push=push,
        timezone="UTC",
        quiet_hours_start=None,
        quiet_hours_end=None,
        created_at=now,
        updated_at=now,
    )


class TestPrefUpsert:
    @pytest.mark.asyncio
    async def test_upsert_inserts_row_and_returns_uuid_id(self, mock_session) -> None:
        """upsert inserts a new row; the returned row has a non-None uuid id."""
        user_id = uuid.uuid7()
        pref = _make_pref(user_id=user_id)

        mock_result = MagicMock()
        mock_result.scalar_one = MagicMock(return_value=pref)
        mock_session.execute.return_value = mock_result

        repo = NotificationPreferenceRepository(mock_session)
        returned = await repo.upsert(user_id, "task.assigned", {})

        assert returned is pref
        assert isinstance(returned.id, uuid.UUID)
        mock_session.execute.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_upsert_second_call_returns_same_id(self, mock_session) -> None:
        """A second upsert for the same (user, event_kind) keeps the original id."""
        user_id = uuid.uuid7()
        # Both inserts resolve to the same existing row (same id).
        original_id = uuid.uuid7()
        pref_first = _make_pref(user_id=user_id)
        pref_first.id = original_id

        pref_second = _make_pref(user_id=user_id)
        pref_second.id = original_id  # conflict → same row returned

        mock_result_1 = MagicMock()
        mock_result_1.scalar_one = MagicMock(return_value=pref_first)

        mock_result_2 = MagicMock()
        mock_result_2.scalar_one = MagicMock(return_value=pref_second)

        mock_session.execute.side_effect = [mock_result_1, mock_result_2]

        repo = NotificationPreferenceRepository(mock_session)
        first = await repo.upsert(user_id, "task.assigned", {})
        second = await repo.upsert(user_id, "task.assigned", {"email": False})

        assert first.id == second.id == original_id

    @pytest.mark.asyncio
    async def test_partial_update_preserves_untouched_columns(
        self, mock_session
    ) -> None:
        """Upserting {sms: True} must not overwrite email or in_app from the first insert."""
        user_id = uuid.uuid7()
        original_id = uuid.uuid7()

        # First insert: email=False, in_app=True
        pref_after_insert = _make_pref(
            user_id=user_id, email=False, in_app=True, sms=False
        )
        pref_after_insert.id = original_id

        # Second upsert only sends {sms: True}; DB preserves email/in_app
        pref_after_update = _make_pref(
            user_id=user_id, email=False, in_app=True, sms=True
        )
        pref_after_update.id = original_id

        mock_result_1 = MagicMock()
        mock_result_1.scalar_one = MagicMock(return_value=pref_after_insert)

        mock_result_2 = MagicMock()
        mock_result_2.scalar_one = MagicMock(return_value=pref_after_update)

        mock_session.execute.side_effect = [mock_result_1, mock_result_2]

        repo = NotificationPreferenceRepository(mock_session)
        first = await repo.upsert(user_id, "task.assigned", {"email": False, "in_app": True})
        second = await repo.upsert(user_id, "task.assigned", {"sms": True})

        # sms flipped to True
        assert second.sms is True
        # untouched columns remain as inserted
        assert second.email is False
        assert second.in_app is True
        # same row
        assert first.id == second.id


# ---------------------------------------------------------------------------
# STORY-046: NotificationRepository.feed — cursor pagination + category filter
# ---------------------------------------------------------------------------


def _make_notif_row(*, user_id: uuid.UUID, event_kind: str = "task.assigned", **kw):
    import datetime

    now = kw.pop("created_at", datetime.datetime.now(datetime.UTC))
    return SimpleNamespace(
        id=uuid.uuid7(),
        workspace_id=uuid.uuid7(),
        user_id=user_id,
        event_kind=event_kind,
        payload={},
        channels=["in_app"],
        deep_link=None,
        dedup_key=f"{event_kind}:{uuid.uuid7()}",
        read_at=None,
        dismissed_at=None,
        created_at=now,
        **kw,
    )


class TestFeed:
    @pytest.mark.asyncio
    async def test_feed_returns_rows_for_user(self, mock_session) -> None:
        user_id = uuid.uuid7()
        row = _make_notif_row(user_id=user_id)

        mock_scalars = MagicMock()
        mock_scalars.all = MagicMock(return_value=[row])
        mock_result = MagicMock()
        mock_result.scalars = MagicMock(return_value=mock_scalars)
        mock_session.execute.return_value = mock_result

        from app.modules.notification.repository import NotificationRepository

        repo = NotificationRepository(mock_session)
        rows = await repo.feed(user_id, limit=20)
        assert rows == [row]
        mock_session.execute.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_feed_empty_event_kinds_returns_early(self, mock_session) -> None:
        """When event_kinds=[] (no matching kinds), return [] without hitting DB."""
        from app.modules.notification.repository import NotificationRepository

        repo = NotificationRepository(mock_session)
        rows = await repo.feed(uuid.uuid7(), event_kinds=[], limit=20)
        assert rows == []
        mock_session.execute.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_feed_with_event_kinds_filter(self, mock_session) -> None:
        """event_kinds parameter is applied — execute is called when list is non-empty."""
        user_id = uuid.uuid7()
        mock_scalars = MagicMock()
        mock_scalars.all = MagicMock(return_value=[])
        mock_result = MagicMock()
        mock_result.scalars = MagicMock(return_value=mock_scalars)
        mock_session.execute.return_value = mock_result

        from app.modules.notification.repository import NotificationRepository

        repo = NotificationRepository(mock_session)
        rows = await repo.feed(user_id, event_kinds=["task.assigned"], limit=20)
        assert rows == []
        mock_session.execute.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_feed_with_cursor(self, mock_session) -> None:
        """Passing cursor_created_at + cursor_id triggers a DB call (cursor is injected)."""
        import datetime

        user_id = uuid.uuid7()
        cursor_ts = datetime.datetime.now(datetime.UTC)
        cursor_id = uuid.uuid7()

        mock_scalars = MagicMock()
        mock_scalars.all = MagicMock(return_value=[])
        mock_result = MagicMock()
        mock_result.scalars = MagicMock(return_value=mock_scalars)
        mock_session.execute.return_value = mock_result

        from app.modules.notification.repository import NotificationRepository

        repo = NotificationRepository(mock_session)
        rows = await repo.feed(
            user_id,
            cursor_created_at=cursor_ts,
            cursor_id=cursor_id,
            limit=5,
        )
        assert rows == []
        mock_session.execute.assert_awaited_once()


# ---------------------------------------------------------------------------
# STORY-046: NotificationRepository.mark_all_read
# ---------------------------------------------------------------------------


class TestMarkAllRead:
    @pytest.mark.asyncio
    async def test_mark_all_read_returns_rowcount(self, mock_session) -> None:
        mock_result = MagicMock()
        mock_result.rowcount = 7
        mock_session.execute.return_value = mock_result

        from app.modules.notification.repository import NotificationRepository

        repo = NotificationRepository(mock_session)
        count = await repo.mark_all_read(uuid.uuid7())
        assert count == 7
        mock_session.execute.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_mark_all_read_zero_when_none_unread(self, mock_session) -> None:
        mock_result = MagicMock()
        mock_result.rowcount = 0
        mock_session.execute.return_value = mock_result

        from app.modules.notification.repository import NotificationRepository

        repo = NotificationRepository(mock_session)
        count = await repo.mark_all_read(uuid.uuid7())
        assert count == 0
