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
