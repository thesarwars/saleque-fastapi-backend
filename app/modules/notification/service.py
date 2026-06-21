"""NotificationService — core business logic for EPIC-11."""

from __future__ import annotations

import uuid

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.exceptions import AppError
from app.modules.notification.repository import (
    NotificationPreferenceRepository,
    NotificationRepository,
)
from app.modules.notification.schemas import NotificationFeedOut, NotificationOut, UnreadCountOut


class NotificationService:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session
        self._repo = NotificationRepository(session)
        self._pref_repo = NotificationPreferenceRepository(session)

    async def create(
        self,
        *,
        event_kind: str,
        payload: dict,
        recipients: list[uuid.UUID],
        channels: list[str],
        dedup_key: str,
        workspace_id: uuid.UUID,
        deep_link: str | None = None,
    ) -> list[uuid.UUID]:
        """Create one notification row per recipient (dedup by dedup_key:user_id).

        Returns only the ids of newly-inserted rows (duplicates skipped via ON CONFLICT).
        MUST NOT enqueue the Celery task — callers call enqueue_fanout() after commit.
        """
        rows = []
        for user_id in recipients:
            dedup_key_full = f"{dedup_key}:{user_id}"
            rows.append(
                {
                    "workspace_id": workspace_id,
                    "user_id": user_id,
                    "event_kind": event_kind,
                    "payload": payload,
                    "channels": channels,
                    "deep_link": deep_link,
                    "dedup_key": dedup_key_full,
                }
            )
        return await self._repo.bulk_insert_dedup(rows)

    async def unread_count(self, user_id: uuid.UUID) -> UnreadCountOut:
        count = await self._repo.unread_count(user_id)
        return UnreadCountOut(count=count)

    async def recent_feed(
        self, user_id: uuid.UUID, limit: int = 10
    ) -> NotificationFeedOut:
        rows = await self._repo.recent(user_id, limit=limit)
        return NotificationFeedOut(
            items=[NotificationOut.model_validate(r) for r in rows]
        )

    async def mark_read(
        self, notification_id: uuid.UUID, user_id: uuid.UUID
    ) -> NotificationOut:
        row = await self._repo.mark_read(notification_id, user_id)
        if row is None:
            raise AppError("E_NOT_FOUND", "Notification not found", status_code=404)
        return NotificationOut.model_validate(row)


def enqueue_fanout(new_ids: list[uuid.UUID]) -> None:
    """Enqueue the fan-out Celery task for newly-inserted notification ids.

    This helper is module-level so it can be called POST-COMMIT by API handlers.
    It imports the Celery task lazily to avoid circular imports at module load time.
    """
    if not new_ids:
        return
    from app.workers.tasks.notifications import fanout  # noqa: PLC0415

    fanout.delay([str(i) for i in new_ids])
