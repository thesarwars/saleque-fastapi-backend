"""Notification repositories."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime

from sqlalchemy import func, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.notification.models import Notification, NotificationPreference


class NotificationRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def bulk_insert_dedup(self, rows: list[dict]) -> list[uuid.UUID]:
        """Insert rows, skipping duplicates on dedup_key.

        Returns the list of ids that were actually inserted (conflicts excluded).
        """
        if not rows:
            return []

        stmt = (
            pg_insert(Notification)
            .values(rows)
            .on_conflict_do_nothing(constraint="uq_notifications_dedup_key")
            .returning(Notification.id)
        )
        result = await self._session.execute(stmt)
        return [row[0] for row in result.fetchall()]

    async def get_by_ids(self, ids: list[uuid.UUID]) -> list[Notification]:
        """Fetch notifications by id list."""
        if not ids:
            return []
        result = await self._session.execute(
            select(Notification).where(Notification.id.in_(ids))
        )
        return list(result.scalars().all())

    async def unread_count(self, user_id: uuid.UUID) -> int:
        """Count rows where read_at IS NULL for the given user."""
        result = await self._session.execute(
            select(func.count()).select_from(Notification).where(
                Notification.user_id == user_id,
                Notification.read_at.is_(None),
            )
        )
        return result.scalar_one()

    async def recent(self, user_id: uuid.UUID, limit: int = 10) -> list[Notification]:
        """Return the most recent notifications for a user, newest first."""
        result = await self._session.execute(
            select(Notification)
            .where(Notification.user_id == user_id)
            .order_by(Notification.created_at.desc())
            .limit(limit)
        )
        return list(result.scalars().all())

    async def mark_read(
        self, notification_id: uuid.UUID, user_id: uuid.UUID
    ) -> Notification | None:
        """Set read_at = now() where id + user_id match and not yet read.

        Returns the updated row or None if not found / already read.
        """
        now = datetime.now(UTC)
        stmt = (
            update(Notification)
            .where(
                Notification.id == notification_id,
                Notification.user_id == user_id,
                Notification.read_at.is_(None),
            )
            .values(read_at=now)
            .returning(Notification)
        )
        result = await self._session.execute(stmt)
        row = result.scalar_one_or_none()
        return row


class NotificationPreferenceRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def get(
        self, user_id: uuid.UUID, event_kind: str
    ) -> NotificationPreference | None:
        """Return the preference row for this (user, event_kind), or None.

        None means the worker should apply lazy defaults
        (in_app=True, email=True, sms=False, push=False).
        """
        result = await self._session.execute(
            select(NotificationPreference).where(
                NotificationPreference.user_id == user_id,
                NotificationPreference.event_kind == event_kind,
            )
        )
        return result.scalar_one_or_none()
