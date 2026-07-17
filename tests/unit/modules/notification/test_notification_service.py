"""Unit tests for NotificationService.

T4: create() dedup under repeated calls returns correct NEW-id set.
T4: per-recipient dedup_key grain.
"""

from __future__ import annotations

import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from app.modules.notification.service import NotificationService

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


@pytest.fixture
def mock_session() -> AsyncMock:
    s = AsyncMock()
    s.execute = AsyncMock()
    s.flush = AsyncMock()
    return s


def _make_notif_out(**kw):
    import datetime
    now = datetime.datetime.now(datetime.UTC)
    return SimpleNamespace(
        id=kw.get("id", uuid.uuid7()),
        event_kind=kw.get("event_kind", "task.assigned"),
        payload=kw.get("payload", {}),
        channels=kw.get("channels", ["in_app"]),
        deep_link=None,
        read_at=None,
        created_at=now,
        workspace_id=uuid.uuid7(),
        user_id=uuid.uuid7(),
        dedup_key=kw.get("dedup_key", "k"),
        dismissed_at=None,
    )


# ---------------------------------------------------------------------------
# T4: create() — per-recipient dedup_key grain
# ---------------------------------------------------------------------------


class TestNotificationServiceCreate:
    @pytest.mark.asyncio
    async def test_create_builds_per_recipient_dedup_key(self, mock_session) -> None:
        """Each recipient gets its own dedup_key = base_key:user_id."""
        ws_id = uuid.uuid7()
        user1 = uuid.uuid7()
        user2 = uuid.uuid7()
        base_key = "task.assigned:abc"

        # Track what rows were passed to bulk_insert_dedup
        captured_rows: list[dict] = []

        async def _fake_bulk_insert(rows):
            captured_rows.extend(rows)
            return [uuid.uuid7() for _ in rows]

        svc = NotificationService(mock_session)
        svc._repo = MagicMock()
        svc._repo.bulk_insert_dedup = AsyncMock(side_effect=_fake_bulk_insert)

        await svc.create(
            event_kind="task.assigned",
            payload={"task_id": str(uuid.uuid7()), "title": "T"},
            recipients=[user1, user2],
            channels=["in_app", "email"],
            dedup_key=base_key,
            workspace_id=ws_id,
        )

        assert len(captured_rows) == 2
        dedup_keys = {r["dedup_key"] for r in captured_rows}
        assert f"{base_key}:{user1}" in dedup_keys
        assert f"{base_key}:{user2}" in dedup_keys

    @pytest.mark.asyncio
    async def test_create_returns_only_new_ids(self, mock_session) -> None:
        """Conflicts (dedup) are excluded from the returned id list."""
        ws_id = uuid.uuid7()
        user_id = uuid.uuid7()
        new_id = uuid.uuid7()

        svc = NotificationService(mock_session)
        svc._repo = MagicMock()
        # Simulate one row inserted, one conflicted
        svc._repo.bulk_insert_dedup = AsyncMock(return_value=[new_id])

        ids = await svc.create(
            event_kind="task.assigned",
            payload={},
            recipients=[user_id, uuid.uuid7()],
            channels=["in_app"],
            dedup_key="k",
            workspace_id=ws_id,
        )
        assert ids == [new_id]

    @pytest.mark.asyncio
    async def test_create_dedup_on_repeated_call(self, mock_session) -> None:
        """Calling create twice with the same dedup_key:user_id returns empty on second call."""
        ws_id = uuid.uuid7()
        user_id = uuid.uuid7()

        svc = NotificationService(mock_session)
        svc._repo = MagicMock()

        # First call: inserts row, returns new id
        first_id = uuid.uuid7()
        svc._repo.bulk_insert_dedup = AsyncMock(return_value=[first_id])
        ids1 = await svc.create(
            event_kind="task.assigned",
            payload={},
            recipients=[user_id],
            channels=["in_app"],
            dedup_key="task.assigned:abc",
            workspace_id=ws_id,
        )
        assert ids1 == [first_id]

        # Second call with same dedup_key: conflict, no new row
        svc._repo.bulk_insert_dedup = AsyncMock(return_value=[])
        ids2 = await svc.create(
            event_kind="task.assigned",
            payload={},
            recipients=[user_id],
            channels=["in_app"],
            dedup_key="task.assigned:abc",
            workspace_id=ws_id,
        )
        assert ids2 == []

    @pytest.mark.asyncio
    async def test_unread_count_delegates_to_repo(self, mock_session) -> None:
        user_id = uuid.uuid7()
        svc = NotificationService(mock_session)
        svc._repo = MagicMock()
        svc._repo.unread_count = AsyncMock(return_value=3)

        out = await svc.unread_count(user_id)
        assert out.count == 3

    @pytest.mark.asyncio
    async def test_recent_feed_returns_items(self, mock_session) -> None:
        import datetime

        user_id = uuid.uuid7()
        now = datetime.datetime.now(datetime.UTC)
        notif = SimpleNamespace(
            id=uuid.uuid7(),
            event_kind="task.assigned",
            payload={},
            channels=["in_app"],
            deep_link=None,
            read_at=None,
            created_at=now,
        )

        svc = NotificationService(mock_session)
        svc._repo = MagicMock()
        svc._repo.recent = AsyncMock(return_value=[notif])

        feed = await svc.recent_feed(user_id, limit=5)
        assert len(feed.items) == 1
        assert feed.items[0].event_kind == "task.assigned"

    @pytest.mark.asyncio
    async def test_mark_read_raises_404_when_not_found(self, mock_session) -> None:
        from app.core.exceptions import AppError

        svc = NotificationService(mock_session)
        svc._repo = MagicMock()
        svc._repo.mark_read = AsyncMock(return_value=None)

        with pytest.raises(AppError) as ei:
            await svc.mark_read(uuid.uuid7(), uuid.uuid7())
        assert ei.value.status_code == 404

    @pytest.mark.asyncio
    async def test_mark_read_returns_out(self, mock_session) -> None:
        import datetime

        user_id = uuid.uuid7()
        now = datetime.datetime.now(datetime.UTC)
        row = SimpleNamespace(
            id=uuid.uuid7(),
            event_kind="task.assigned",
            payload={},
            channels=["in_app"],
            deep_link=None,
            read_at=now,
            created_at=now,
        )

        svc = NotificationService(mock_session)
        svc._repo = MagicMock()
        svc._repo.mark_read = AsyncMock(return_value=row)

        out = await svc.mark_read(row.id, user_id)
        assert out.read_at == now


# ---------------------------------------------------------------------------
# STORY-046: cursor encode / decode round-trip
# ---------------------------------------------------------------------------


class TestCursorHelpers:
    def test_encode_decode_round_trip(self) -> None:
        import datetime

        from app.modules.notification.service import _decode_cursor, _encode_cursor

        ts = datetime.datetime(2026, 6, 22, 12, 0, 0, tzinfo=datetime.UTC)
        row_id = uuid.uuid7()
        encoded = _encode_cursor(ts, row_id)
        assert isinstance(encoded, str)
        decoded_ts, decoded_id = _decode_cursor(encoded)
        assert decoded_ts == ts
        assert decoded_id == row_id

    def test_decode_invalid_cursor_raises_value_error(self) -> None:
        from app.modules.notification.service import _decode_cursor

        with pytest.raises(ValueError):
            _decode_cursor("not-valid-base64!!!")

    def test_encoded_cursor_is_url_safe(self) -> None:
        import datetime

        from app.modules.notification.service import _encode_cursor

        ts = datetime.datetime.now(datetime.UTC)
        encoded = _encode_cursor(ts, uuid.uuid7())
        # URL-safe base64 must not contain + or /
        assert "+" not in encoded
        assert "/" not in encoded


# ---------------------------------------------------------------------------
# STORY-046: NotificationService.feed — cursor pagination + filter
# ---------------------------------------------------------------------------


class TestNotificationServiceFeed:
    def _make_row(self, *, event_kind: str = "task.assigned", offset_seconds: int = 0):
        import datetime

        now = datetime.datetime.now(datetime.UTC)
        return SimpleNamespace(
            id=uuid.uuid7(),
            event_kind=event_kind,
            payload={},
            channels=["in_app"],
            deep_link=None,
            read_at=None,
            created_at=now - datetime.timedelta(seconds=offset_seconds),
        )

    @pytest.mark.asyncio
    async def test_feed_returns_page_out_with_items(self, mock_session) -> None:
        user_id = uuid.uuid7()
        row = self._make_row()

        svc = NotificationService(mock_session)
        svc._repo = MagicMock()
        svc._repo.feed = AsyncMock(return_value=[row])

        page = await svc.feed(user_id, filter_value="all", limit=20)
        assert len(page.items) == 1
        assert page.items[0].event_kind == "task.assigned"

    @pytest.mark.asyncio
    async def test_feed_next_cursor_null_when_fewer_than_limit(
        self, mock_session
    ) -> None:
        """next_cursor is None when rows returned < limit (last page)."""
        user_id = uuid.uuid7()
        rows = [self._make_row(offset_seconds=i) for i in range(3)]

        svc = NotificationService(mock_session)
        svc._repo = MagicMock()
        svc._repo.feed = AsyncMock(return_value=rows)

        page = await svc.feed(user_id, filter_value="all", limit=10)
        assert page.next_cursor is None

    @pytest.mark.asyncio
    async def test_feed_next_cursor_set_when_full_page(self, mock_session) -> None:
        """next_cursor is a non-None string when rows == limit."""
        user_id = uuid.uuid7()
        limit = 5
        rows = [self._make_row(offset_seconds=i) for i in range(limit)]

        svc = NotificationService(mock_session)
        svc._repo = MagicMock()
        svc._repo.feed = AsyncMock(return_value=rows)

        page = await svc.feed(user_id, filter_value="all", limit=limit)
        assert page.next_cursor is not None
        assert isinstance(page.next_cursor, str)

    @pytest.mark.asyncio
    async def test_feed_passes_event_kinds_for_assignments_filter(
        self, mock_session
    ) -> None:
        """filter='assignments' must pass event_kinds=['task.assigned'] to repo."""
        user_id = uuid.uuid7()

        svc = NotificationService(mock_session)
        svc._repo = MagicMock()
        svc._repo.feed = AsyncMock(return_value=[])

        await svc.feed(user_id, filter_value="assignments", limit=20)
        call_kwargs = svc._repo.feed.await_args.kwargs
        assert call_kwargs["event_kinds"] == ["task.assigned"]

    @pytest.mark.asyncio
    async def test_feed_passes_none_event_kinds_for_all_filter(
        self, mock_session
    ) -> None:
        """filter='all' must pass event_kinds=None to repo (no filter)."""
        user_id = uuid.uuid7()

        svc = NotificationService(mock_session)
        svc._repo = MagicMock()
        svc._repo.feed = AsyncMock(return_value=[])

        await svc.feed(user_id, filter_value="all", limit=20)
        call_kwargs = svc._repo.feed.await_args.kwargs
        assert call_kwargs["event_kinds"] is None

    @pytest.mark.asyncio
    async def test_feed_passes_system_event_kinds(self, mock_session) -> None:
        """filter='system' passes the system kinds to repo."""
        user_id = uuid.uuid7()

        svc = NotificationService(mock_session)
        svc._repo = MagicMock()
        svc._repo.feed = AsyncMock(return_value=[])

        await svc.feed(user_id, filter_value="system", limit=20)
        call_kwargs = svc._repo.feed.await_args.kwargs
        assert set(call_kwargs["event_kinds"]) == {
            "deal.stage_changed",
            "billing.payment_failed",
            "ai.credits_low",
            "calendar.disconnected",
            "csv.import_completed",
            "csv.import_failed",
            "mail.message_received",
            "mail.scheduled_send_failed",
        }

    @pytest.mark.asyncio
    async def test_feed_decodes_cursor_and_passes_to_repo(self, mock_session) -> None:
        """A valid cursor is decoded and forwarded as cursor_created_at + cursor_id."""
        import datetime

        from app.modules.notification.service import _encode_cursor

        user_id = uuid.uuid7()
        ts = datetime.datetime(2026, 6, 20, 10, 0, 0, tzinfo=datetime.UTC)
        row_id = uuid.uuid7()
        cursor = _encode_cursor(ts, row_id)

        svc = NotificationService(mock_session)
        svc._repo = MagicMock()
        svc._repo.feed = AsyncMock(return_value=[])

        await svc.feed(user_id, cursor=cursor, limit=20)
        call_kwargs = svc._repo.feed.await_args.kwargs
        assert call_kwargs["cursor_created_at"] == ts
        assert call_kwargs["cursor_id"] == row_id

    @pytest.mark.asyncio
    async def test_feed_invalid_cursor_raises_400(self, mock_session) -> None:
        from app.core.exceptions import AppError

        svc = NotificationService(mock_session)
        svc._repo = MagicMock()

        with pytest.raises(AppError) as ei:
            await svc.feed(uuid.uuid7(), cursor="bad-cursor!!!", limit=20)
        assert ei.value.status_code == 400
        assert ei.value.code == "E_INVALID_CURSOR"

    @pytest.mark.asyncio
    async def test_feed_empty_state(self, mock_session) -> None:
        """Empty DB returns items=[] and next_cursor=None."""
        user_id = uuid.uuid7()

        svc = NotificationService(mock_session)
        svc._repo = MagicMock()
        svc._repo.feed = AsyncMock(return_value=[])

        page = await svc.feed(user_id, filter_value="all", limit=20)
        assert page.items == []
        assert page.next_cursor is None


# ---------------------------------------------------------------------------
# STORY-046: NotificationService.mark_all_read
# ---------------------------------------------------------------------------


class TestNotificationServiceMarkAllRead:
    @pytest.mark.asyncio
    async def test_mark_all_read_returns_out_with_count(self, mock_session) -> None:
        user_id = uuid.uuid7()

        svc = NotificationService(mock_session)
        svc._repo = MagicMock()
        svc._repo.mark_all_read = AsyncMock(return_value=5)

        out = await svc.mark_all_read(user_id)
        assert out.updated == 5
        svc._repo.mark_all_read.assert_awaited_once_with(user_id)

    @pytest.mark.asyncio
    async def test_mark_all_read_zero_when_already_read(self, mock_session) -> None:
        user_id = uuid.uuid7()

        svc = NotificationService(mock_session)
        svc._repo = MagicMock()
        svc._repo.mark_all_read = AsyncMock(return_value=0)

        out = await svc.mark_all_read(user_id)
        assert out.updated == 0
